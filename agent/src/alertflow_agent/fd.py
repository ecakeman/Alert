"""Versioned MySQL fault documents and their rebuildable Chroma index."""

import hashlib
import json
import logging
import re
import uuid
from dataclasses import dataclass

from alertflow_agent.db import connect, read_json, transaction  # connect is also used by operational probes
from alertflow_agent.fault_vectors import FaultVectors, VectorSearchUnavailable, model_dimension
from alertflow_agent.schemas import FaultSearchIndex
from alertflow_agent.textutil import embed, rrf, search_text, segment, token_overlap

LEG_SIZE = 20
MAX_VECTOR_CANDIDATES = 4096
LOGGER = logging.getLogger(__name__)


def stable_fd_id(episode_id: str) -> str:
    return str(uuid.uuid5(uuid.UUID('6f0c1a4e-1b3a-4b8e-9c1a-0000000000fd'), episode_id))


def fault_content_hash(investigation: str, report: dict) -> str:
    payload = investigation + '\n' + json.dumps(report, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(payload.encode()).hexdigest()


def revision_id(fd_id: str, content_hash: str, index: dict, text: str, model: str) -> str:
    payload = json.dumps([fd_id, content_hash, index, text, model], sort_keys=True,
                         ensure_ascii=False, separators=(',', ':'))
    return hashlib.sha256(payload.encode()).hexdigest()


def lexical_text(text: str) -> str:
    """Index lexemes in a safe fixed width so InnoDB retains short codes and individual Han characters."""
    terms = re.findall(r'\w+', segment(text).casefold())
    return ' '.join('w' + hashlib.sha256(term.encode()).hexdigest()[:32] for term in terms)


def _search_input(index: FaultSearchIndex) -> str:
    text = search_text(index.summary, index.symptoms, index.observations, index.diagnosis)
    if index.hypotheses:
        text += '\n待验证线索（尚未确认）：\n' + '\n'.join(index.hypotheses) + '\n'
    if index.unknowns:
        text += '\n仍未确认：\n' + '\n'.join(index.unknowns) + '\n'
    return text


@dataclass(frozen=True)
class FaultIndexJob:
    fd_id: str
    index_revision: str
    content_hash: str
    service_id: str
    search_text: str
    model: str
    status: str


async def existing_job(conn, task_id: str, generation: int) -> FaultIndexJob | None:
    async with conn.cursor() as cur:
        await cur.execute('''
            SELECT d.fd_id,r.index_revision,r.content_hash,d.service_id,r.search_text,r.embedding_model,j.status
            FROM fault_index_jobs j JOIN fault_document_revisions r ON r.index_revision=j.index_revision
            JOIN fault_documents d ON d.fd_id=r.fd_id AND d.fd_id=j.fd_id
            WHERE j.task_id=%s AND j.execution_generation=%s
        ''', (task_id, generation))
        row = await cur.fetchone()
        return FaultIndexJob(*row) if row is not None else None


async def _stage(conn, episode_id: str, service_id: str, investigation: str, report: dict, index: FaultSearchIndex,
                 task_id: str, generation: int, dimension: int) -> FaultIndexJob:
    fd_id = stable_fd_id(episode_id)
    text = _search_input(index)
    payload = index.model_dump()
    model = f'deterministic-v1:{dimension}'
    digest = fault_content_hash(investigation, report)
    revision = revision_id(fd_id, digest, payload, text, model)
    async with transaction(conn), conn.cursor() as cur:
        # Serialise contenders for the same document. Never unset an already-published version here.
        await cur.execute('''
            INSERT INTO fault_documents (fd_id,episode_id,service_id,archived_at,created_at,updated_at)
            VALUES (%s,%s,%s,UTC_TIMESTAMP(6),UTC_TIMESTAMP(6),UTC_TIMESTAMP(6))
            ON DUPLICATE KEY UPDATE fd_id=fault_documents.fd_id
        ''', (fd_id, episode_id, service_id))
        await cur.execute('SELECT fd_id,service_id FROM fault_documents WHERE episode_id=%s FOR UPDATE', (episode_id,))
        identity = await cur.fetchone()
        if identity != (fd_id, service_id):
            raise ValueError('fault document identity conflict')
        job = await existing_job(conn, task_id, generation)
        if job is None:
            await cur.execute('''
                INSERT INTO fault_document_revisions (index_revision,fd_id,content_hash,investigation_content,
                    diagnosis_report,search_index,search_text,search_tokens,embedding_model,created_at)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,UTC_TIMESTAMP(6))
                ON DUPLICATE KEY UPDATE index_revision=fault_document_revisions.index_revision
            ''', (revision, fd_id, digest, investigation, json.dumps(report, ensure_ascii=False),
                  json.dumps(payload, ensure_ascii=False), text, lexical_text(text), model))
            await cur.execute('''
                INSERT INTO fault_index_jobs (task_id,execution_generation,fd_id,index_revision,status,updated_at)
                VALUES (%s,%s,%s,%s,'PENDING',UTC_TIMESTAMP(6))
            ''', (task_id, generation, fd_id, revision))
            return FaultIndexJob(fd_id, revision, digest, service_id, text, model, 'PENDING')
        if job.fd_id != fd_id:
            raise ValueError('archive task already belongs to another fault document')
        return job


async def index_job(conn, task_id: str, generation: int, job: FaultIndexJob, vectors: FaultVectors) -> FaultIndexJob:
    """Acknowledge indexing only after the external write. Repeating an uncertain write uses the same ID."""
    dimension = model_dimension(job.model)
    if dimension != vectors.dimension:
        vectors = FaultVectors(vectors.url, dimension=dimension)
    # A restored Chroma volume may predate the INDEXED ack. Replay the immutable vector before publishing.
    try:
        await vectors.upsert(job.index_revision, job.service_id, embed(job.search_text, dimension))
    except Exception as exc:
        LOGGER.warning('Chroma upsert failed (%s). MySQL index job task=%s generation=%d revision=%s status=%s. '
                       'Archive registration will wait for a confirmed upsert',
                       type(exc).__name__, task_id, generation, job.index_revision, job.status)
        raise
    if job.status == 'INDEXED':
        return job
    async with conn.cursor() as cur:
        await cur.execute('''
            UPDATE fault_index_jobs SET status='INDEXED',updated_at=UTC_TIMESTAMP(6)
            WHERE task_id=%s AND execution_generation=%s AND index_revision=%s AND status='PENDING'
        ''', (task_id, generation, job.index_revision))
    saved = await existing_job(conn, task_id, generation)
    if saved is None or saved.index_revision != job.index_revision or saved.status != 'INDEXED':
        raise RuntimeError('fault indexing acknowledgement no longer matches the job')
    LOGGER.info('Chroma upsert confirmed. MySQL index job task=%s generation=%d revision=%s advanced to INDEXED',
                task_id, generation, saved.index_revision)
    return saved


async def save_fault_document(conn, episode_id: str, service_id: str, investigation: str, report: dict,
                              index: FaultSearchIndex, *, task_id: str, generation: int,
                              vectors: FaultVectors | None = None) -> FaultIndexJob:
    vectors = vectors or FaultVectors()
    job = await _stage(conn, episode_id, service_id, investigation, report, index, task_id, generation, vectors.dimension)
    return await index_job(conn, task_id, generation, job, vectors)


_PUBLISHED = ''' FROM fault_documents d JOIN fault_document_revisions r
    ON d.fd_id=r.fd_id AND d.published_revision=r.index_revision WHERE d.index_status='READY' '''


async def _lexical(conn, service: str, same: bool, terms: str) -> list[str]:
    if not terms:
        return []
    comparison = '=' if same else '<>'
    match = 'MATCH(r.search_tokens) AGAINST (%s IN BOOLEAN MODE)'
    async with conn.cursor() as cur:
        await cur.execute(f'''SELECT r.index_revision { _PUBLISHED } AND d.service_id{comparison}%s
            AND {match} ORDER BY {match} DESC,r.index_revision LIMIT %s''', (service, terms, terms, LEG_SIZE))
        return [row[0] for row in await cur.fetchall()]


async def _vector_leg(conn, vectors, service: str, same: bool, vector: list[float]) -> list[str]:
    # Staged, revoked and retired revisions can all exist in Chroma. Fetch more if those entries crowd out live ones.
    limit = LEG_SIZE
    comparison = '=' if same else '<>'
    while True:
        candidates = await vectors.candidates(service, same, vector, limit)
        if not candidates:
            return []
        params = ','.join(['%s'] * len(candidates))
        async with conn.cursor() as cur:
            await cur.execute(f'''SELECT r.index_revision { _PUBLISHED } AND d.service_id{comparison}%s
                AND r.index_revision IN ({params})''', (service, *candidates))
            visible = {row[0] for row in await cur.fetchall()}
        ranked = [revision for revision in candidates if revision in visible]
        if len(ranked) >= LEG_SIZE or len(candidates) < limit or limit >= MAX_VECTOR_CANDIDATES:
            return ranked[:LEG_SIZE]
        limit = min(limit * 2, MAX_VECTOR_CANDIDATES)


async def search_faults(conn, service_id: str, query: str, top_k: int = 5, *, vectors: FaultVectors | None = None) -> list[dict]:
    vectors = vectors or FaultVectors()
    vector = embed(query, vectors.dimension)
    terms = ' '.join('+' + token for token in dict.fromkeys(lexical_text(query).split()))
    lexical_legs = [await _lexical(conn, service_id, same, terms) for same in (True, False)]
    try:
        vector_legs = [await _vector_leg(conn, vectors, service_id, same, vector) for same in (True, False)]
    except VectorSearchUnavailable as exc:
        vectors.report_search(str(exc), has_candidates=False)
        vector_legs = []
    else:
        reason = None
        if not any(vector_legs):
            async with conn.cursor() as cur:
                await cur.execute(f'''SELECT 1 {_PUBLISHED} AND r.embedding_model=%s LIMIT 1''',
                                  (f'deterministic-v1:{vectors.dimension}',))
                if await cur.fetchone():
                    reason = 'no published vector candidates despite READY MySQL revisions for this model. Check or rebuild the collection'
        vectors.report_search(reason, has_candidates=any(vector_legs))
    scores = rrf([*lexical_legs, *vector_legs])
    if not scores or top_k <= 0:
        return []
    ids = list(scores)
    placeholders = ','.join(['%s'] * len(ids))
    async with conn.cursor() as cur:
        await cur.execute(f'''SELECT r.index_revision,d.fd_id,d.service_id,r.search_index,r.search_text,
            r.investigation_content,r.diagnosis_report { _PUBLISHED } AND r.index_revision IN ({placeholders})''', ids)
        rows = await cur.fetchall()
    ranked = []
    for revision, doc, svc, raw_index, text, investigation, raw_report in rows:
        index = read_json(raw_index)
        item = {'fd_id': doc, 'service_id': svc, 'summary': index.get('summary', ''), 'matched_content': text,
                'investigation_content': investigation, 'diagnosis_report': read_json(raw_report), 'search_index': index}
        ranked.append((-token_overlap(query, text), -scores[revision], doc, item))
    ranked.sort(key=lambda hit: hit[:3])
    return [hit[3] for hit in ranked[:top_k]]
