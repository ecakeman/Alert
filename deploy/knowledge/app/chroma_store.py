"""The Knowledge collection contains only immutable, versioned child embeddings."""
import atexit
import hashlib
import math
import os
from dataclasses import dataclass
from functools import lru_cache
from urllib.parse import urlsplit
from uuid import UUID

import httpx

from app.config import settings
from app.runtime_config import cfg


_COLLECTIONS = '/api/v2/tenants/default_tenant/databases/default_database/collections'
_HTTP = httpx.Client()
atexit.register(_HTTP.close)


@dataclass(frozen=True)
class _Collection:
    url: str
    timeout: httpx.Timeout

    def count(self) -> int:
        response = _HTTP.get(f'{self.url}/count', params={'read_level': 'index_and_wal'}, timeout=self.timeout)
        response.raise_for_status()
        return response.json()

    def query(self, *, query_embeddings, where, n_results, include) -> dict:
        response = _HTTP.post(f'{self.url}/query', timeout=self.timeout, json={
            'query_embeddings': query_embeddings, 'where': where, 'n_results': n_results, 'include': include,
        })
        response.raise_for_status()
        return response.json()

    def upsert(self, *, ids, embeddings, metadatas) -> None:
        response = _HTTP.post(f'{self.url}/upsert', timeout=self.timeout, json={
            'ids': ids, 'embeddings': embeddings, 'metadatas': metadatas,
        })
        response.raise_for_status()


@lru_cache(maxsize=4)
def _collection(url: str, name: str, seconds: float) -> _Collection:
    endpoint = urlsplit(url)
    if (endpoint.scheme not in ('http', 'https') or not endpoint.hostname or endpoint.path not in ('', '/')
            or endpoint.username is not None or endpoint.query or endpoint.fragment):
        raise ValueError('CHROMA_URL must be an http(s) server origin')
    if not math.isfinite(seconds) or seconds <= 0:
        raise ValueError('CHROMA_HTTP_TIMEOUT_SECONDS must be finite and positive')
    timeout = httpx.Timeout(seconds, connect=min(3.0, seconds))
    base = url.rstrip('/') + _COLLECTIONS
    response = _HTTP.post(base, timeout=timeout, json={
        'name': name, 'get_or_create': True, 'configuration': {'hnsw': {'space': 'cosine'}},
    })
    response.raise_for_status()
    target = response.json()
    if target['configuration_json']['hnsw']['space'] != 'cosine':
        raise ValueError(f'{name} requires cosine distance')
    return _Collection(f"{base}/{UUID(target['id'])}", timeout)


def collection_name(model: str | None = None) -> str:
    model = model or cfg('embed.model', settings.embed_model)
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
