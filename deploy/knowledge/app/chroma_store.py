"""The Knowledge collection contains only immutable, versioned child embeddings."""
import atexit
import hashlib
import math
import os
import threading
from functools import lru_cache
from urllib.parse import urlsplit
from uuid import UUID

import httpx

from app.config import settings
from app.embedding_model import current_model
from app.runtime_config import cfg


_COLLECTIONS = '/api/v2/tenants/default_tenant/databases/default_database/collections'
_HTTP = httpx.Client()
atexit.register(_HTTP.close)


class _Collection:
    def __init__(self, base: str, name: str, timeout: httpx.Timeout):
        self.base = base
        self.name = name
        self.timeout = timeout
        self._lock = threading.Lock()
        self._url = self._resolve()

    def _resolve(self) -> str:
        response = _HTTP.post(self.base, timeout=self.timeout, json={
            'name': self.name, 'get_or_create': True, 'configuration': {'hnsw': {'space': 'cosine'}},
        })
        response.raise_for_status()
        target = response.json()
        if target['configuration_json']['hnsw']['space'] != 'cosine':
            raise ValueError(f'{self.name} requires cosine distance')
        return f"{self.base}/{UUID(target['id'])}"

    def _request(self, method: str, operation: str, **kwargs) -> httpx.Response:
        url = self._url
        response = _HTTP.request(method, f'{url}/{operation}', timeout=self.timeout, **kwargs)
        if response.status_code == 404:
            # A same-name restore gets a new UUID. Refresh the original model-specific name once.
            resolved = self._resolve()
            with self._lock:
                if self._url == url:
                    self._url = resolved
                url = self._url
            response = _HTTP.request(method, f'{url}/{operation}', timeout=self.timeout, **kwargs)
        response.raise_for_status()
        return response

    def count(self) -> int:
        return self._request('GET', 'count', params={'read_level': 'index_and_wal'}).json()

    def query(self, *, query_embeddings, where, n_results, include) -> dict:
        return self._request('POST', 'query', json={
            'query_embeddings': query_embeddings, 'where': where, 'n_results': n_results, 'include': include,
        }).json()

    def upsert(self, *, ids, embeddings, metadatas) -> None:
        self._request('POST', 'upsert', json={
            'ids': ids, 'embeddings': embeddings, 'metadatas': metadatas,
        })


@lru_cache(maxsize=4)
def _collection(url: str, name: str, seconds: float) -> _Collection:
    endpoint = urlsplit(url)
    if (endpoint.scheme not in ('http', 'https') or not endpoint.hostname or endpoint.path not in ('', '/')
            or endpoint.username is not None or endpoint.query or endpoint.fragment):
        raise ValueError('CHROMA_URL must be an http(s) server origin')
    if not math.isfinite(seconds) or seconds <= 0:
        raise ValueError('CHROMA_HTTP_TIMEOUT_SECONDS must be finite and positive')
    timeout = httpx.Timeout(seconds, connect=min(3.0, seconds))
    return _Collection(url.rstrip('/') + _COLLECTIONS, name, timeout)


def collection_name(model: str | None = None) -> str:
    model = model or current_model()
    fingerprint = hashlib.sha256(model.encode()).hexdigest()[:16]
    namespace = os.environ.get('KNOWLEDGE_CHROMA_PREFIX', 'alertflow-knowledge')
    return f'{namespace}-{settings.embed_dim}-{fingerprint}'


def embeddings_enabled() -> bool:
    return bool(cfg('embed.api_key') or cfg('llm.api_key') or settings.effective_embed_api_key)


def collection(name: str | None = None) -> _Collection:
    url = os.environ.get('CHROMA_URL', 'http://chroma:8000')
    seconds = float(os.environ.get('CHROMA_HTTP_TIMEOUT_SECONDS', '10'))
    return _collection(url, name or collection_name(), seconds)


def write_children(doc_id: int, version_id: int, space: str, children, *, index: str) -> None:
    """One vector per SQL chunk id. Replay writes the same id and payload."""
    if not children:
        return
    target = collection(index)
    for start in range(0, len(children), 128):
        batch = children[start:start + 128]
        target.upsert(ids=[f'{version_id}:{chunk_id}' for chunk_id, _ in batch],
                      embeddings=[vector for _, vector in batch],
                      metadatas=[{'doc': doc_id, 'version': version_id, 'space': space, 'chunk': chunk_id}
                                 for chunk_id, _ in batch])
