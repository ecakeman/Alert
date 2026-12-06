import asyncio
import math
import os
from urllib.parse import urlsplit

import chromadb
import httpx
from chromadb.config import Settings
from chromadb.errors import InternalError, RateLimitError

from alertflow_agent.textutil import embedding_dim

class VectorSearchUnavailable(Exception):
    """Transient Chroma read failure that still permits MySQL lexical retrieval."""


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
        self._lock = asyncio.Lock()

    async def collection(self):
        async with self._lock:
            if self._collection is None:
                url = urlsplit(self.url)
                if url.scheme not in {'http', 'https'} or not url.hostname or url.path.strip('/'):
                    raise ValueError('CHROMA_URL must be an HTTP(S) service origin')
                secure = url.scheme == 'https'
                client = await chromadb.AsyncHttpClient(
                    host=url.hostname, port=url.port or (443 if secure else 80), ssl=secure,
                    settings=Settings(anonymized_telemetry=False),
                )
                name = f'alertflow-faults-deterministic-v1-{self.dimension}'
                self._collection = await client.get_or_create_collection(
                    name=name, embedding_function=None, configuration={'hnsw': {'space': 'cosine'}},
                )
                if self._collection.configuration['hnsw']['space'] != 'cosine':
                    self._collection = None
                    raise RuntimeError(f'{name} requires cosine distance')
            return self._collection

    async def upsert(self, index_revision: str, service_id: str, embedding: list[float]):
        await self.upsert_batch([(index_revision, service_id, embedding)])

    async def upsert_batch(self, records: list[tuple[str, str, list[float]]]):
        if not records:
            return
        if any(len(vector) != self.dimension for _, _, vector in records):
            raise ValueError('embedding dimension differs from the target collection')
        async with asyncio.timeout(self.timeout):
            col = await self.collection()
            await col.upsert(ids=[revision for revision, _, _ in records],
                             embeddings=[vector for _, _, vector in records],
                             metadatas=[{'service_id': service} for _, service, _ in records])

    async def candidates(self, service_id: str, same_service: bool, vector: list[float], limit: int) -> list[str]:
        try:
            async with asyncio.timeout(self.timeout):
                col = await self.collection()
                result = await col.query(query_embeddings=[vector], n_results=limit,
                                         where={'service_id': {'$eq' if same_service else '$ne': service_id}}, include=[])
        except (httpx.TransportError, TimeoutError, InternalError, RateLimitError) as exc:
            raise VectorSearchUnavailable(type(exc).__name__) from exc
        except ValueError as exc:
            # The SDK wraps transport errors during tenant lookup as ValueError.
            if isinstance(exc.__context__, httpx.TransportError):
                raise VectorSearchUnavailable(type(exc.__context__).__name__) from exc
            raise
        return result['ids'][0]
