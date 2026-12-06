import asyncio
import logging
import math
import os
from urllib.parse import urlsplit

import chromadb
import httpx
from chromadb.config import Settings
from chromadb.errors import ChromaError, NotFoundError

from alertflow_agent.textutil import embedding_dim

LOGGER = logging.getLogger(__name__)


class VectorSearchUnavailable(Exception):
    """A failed external vector read. MySQL keyword retrieval remains available."""


def _external_error(exc: Exception) -> str | None:
    # The 1.5.9 SDK wraps some connect/tenant errors in ValueError and non-Chroma 5xx in Exception.
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if isinstance(exc, httpx.HTTPStatusError):
            return f'HTTP {exc.response.status_code}'
        if isinstance(exc, (TimeoutError, httpx.RequestError, ChromaError)):
            return type(exc).__name__
        exc = exc.__cause__ or exc.__context__
    return None


def model_dimension(model: str) -> int:
    family, sep, size = model.partition(':')
    if family != 'deterministic-v1' or sep != ':' or not size.isdecimal() or int(size) < 1:
        raise ValueError(f'unsupported fault embedding model {model!r}')
    return int(size)


class FaultVectors:
    """Store only immutable revision IDs, service scope and caller-supplied embeddings."""

    def __init__(self, url: str | None = None, *, dimension: int | None = None):
        self.url = url or os.environ.get('CHROMA_URL', 'http://127.0.0.1:8000')
        self.dimension = dimension or embedding_dim()
        # The SDK does not set an HTTP deadline. Bound both cold connection setup and the request.
        self.timeout = float(os.environ.get('CHROMA_HTTP_TIMEOUT_SECONDS', '10'))
        if not math.isfinite(self.timeout) or self.timeout <= 0:
            raise ValueError('CHROMA_HTTP_TIMEOUT_SECONDS must be a positive finite number')
        self._collection = None
        self._client = None
        self._search_degraded = None
        self._lock = asyncio.Lock()

    async def collection(self):
        async with self._lock:
            if self._client is None:
                url = urlsplit(self.url)
                if url.scheme not in {'http', 'https'} or not url.hostname or url.path.strip('/'):
                    raise ValueError('CHROMA_URL must be an HTTP(S) service origin')
                secure = url.scheme == 'https'
                self._client = await chromadb.AsyncHttpClient(
                    host=url.hostname, port=url.port or (443 if secure else 80), ssl=secure,
                    settings=Settings(anonymized_telemetry=False),
                )
            if self._collection is None:
                name = f'alertflow-faults-deterministic-v1-{self.dimension}'
                self._collection = await self._client.get_or_create_collection(
                    name=name, embedding_function=None, configuration={'hnsw': {'space': 'cosine'}},
                )
                if self._collection.configuration['hnsw']['space'] != 'cosine':
                    self._collection = None
                    raise RuntimeError(f'{name} requires cosine distance')
            return self._collection

    async def _request(self, method, **kwargs):
        # Collection operations address the server by UUID. A restored volume can reuse the name with a new UUID.
        async with asyncio.timeout(self.timeout):
            col = await self.collection()
            try:
                return await getattr(col, method)(**kwargs)
            except NotFoundError:
                async with self._lock:
                    if self._collection is col:
                        self._collection = None
                LOGGER.warning('Chroma collection handle expired. Reopening %s by name for %s', col.name, method)
                col = await self.collection()
                return await getattr(col, method)(**kwargs)

    def report_search(self, reason: str | None, *, has_candidates: bool):
        if reason:
            if reason != self._search_degraded:
                LOGGER.warning('Chroma fault search degraded (%s). Continuing with MySQL keywords', reason)
            self._search_degraded = reason
        elif self._search_degraded and has_candidates:
            LOGGER.info('Chroma fault search recovered. This query returned MySQL-published vector candidates')
            self._search_degraded = None

    async def upsert(self, index_revision: str, service_id: str, embedding: list[float]):
        await self.upsert_batch([(index_revision, service_id, embedding)])

    async def upsert_batch(self, records: list[tuple[str, str, list[float]]]):
        if not records:
            return
        if any(len(vector) != self.dimension for _, _, vector in records):
            raise ValueError('embedding dimension differs from the target collection')
        await self._request('upsert', ids=[revision for revision, _, _ in records],
                            embeddings=[vector for _, _, vector in records],
                            metadatas=[{'service_id': service} for _, service, _ in records])

    async def candidates(self, service_id: str, same_service: bool, vector: list[float], limit: int) -> list[str]:
        try:
            result = await self._request('query', query_embeddings=[vector], n_results=limit,
                                         where={'service_id': {'$eq' if same_service else '$ne': service_id}},
                                         include=[])
        except Exception as exc:
            if reason := _external_error(exc):
                raise VectorSearchUnavailable(reason) from exc
            raise
        return result['ids'][0]
