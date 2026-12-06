"""Persist immutable chunks with their pending embedding writes before Chroma I/O."""
import struct
from pathlib import Path

from sqlalchemy import text

from app import chroma_store
from app.config import settings
from app.db import engine
from app.embedding_model import current_model
from app.ingestion.chunker import build_chunks
from app.ingestion.convert import to_markdown
from app.ingestion.embedder import embed_texts


class LostLease(RuntimeError):
    pass


def _prepared(conn, job_id, version_id, owner, token, *, lock=False):
    stmt = '''SELECT chunks_prepared FROM ingestion_job WHERE id=:job AND document_version_id=:version
              AND status='PROCESSING' AND lease_owner=:owner AND fencing_token=:token AND lease_until>UTC_TIMESTAMP(6)'''
    if lock:
        stmt += ' FOR UPDATE'
    value = conn.execute(text(stmt), {'job': job_id, 'version': version_id, 'owner': owner, 'token': token}).scalar_one_or_none()
    if value is None:
        raise LostLease(f'job {job_id} lost its lease')
    return bool(value)


def _prepare(doc_id, version_id, chunks, vectors, index, job_id, owner, token):
    child_count = sum(not chunk.is_parent for chunk in chunks)
    if vectors is not None and (len(vectors) != child_count or any(len(v) != settings.embed_dim for v in vectors)):
        raise ValueError('embedding response has unexpected count or dimension')
    vector_iter = iter(vectors or [])
    with engine.begin() as conn:
        if _prepared(conn, job_id, version_id, owner, token, lock=True):
            return
        # A previous PG installation may have unpublished, partial chunks for this job.
        conn.execute(text('DELETE FROM doc_chunk WHERE document_version_id=:id'), {'id': version_id})
        parent_ids = {}
        for ordinal, chunk in enumerate(chunks):
            row = conn.execute(text('''INSERT INTO doc_chunk
                (doc_id, document_version_id, ordinal_index, parent_id, is_parent, content, section_path,
                 page, token_count, embedding_collection)
                VALUES (:doc,:version,:ordinal,:parent,:is_parent,:content,:path,:page,:tokens,:idx)'''),
                {'doc': doc_id, 'version': version_id, 'ordinal': ordinal, 'parent': parent_ids.get(chunk.parent_index),
                 'is_parent': chunk.is_parent, 'content': chunk.content, 'path': chunk.section_path,
                 'page': chunk.page, 'tokens': chunk.token_count, 'idx': None if chunk.is_parent else index})
            if chunk.is_parent:
                parent_ids[ordinal] = row.lastrowid
            elif vectors is not None:
                vector = next(vector_iter)
                conn.execute(text('INSERT INTO knowledge_embedding_outbox(chunk_id,payload) VALUES (:id,:vec)'),
                             {'id': row.lastrowid, 'vec': struct.pack(f'<{len(vector)}f', *vector)})
        conn.execute(text('UPDATE ingestion_job SET chunks_prepared=TRUE WHERE id=:id'), {'id': job_id})


def run_knowledge_ingest(doc_id: int, file_path: str, file_name: str, title: str, *,
                         document_version_id: int, job_id: int, lease_owner: str, fencing_token: int) -> None:
    with engine.connect() as conn:
        prepared = _prepared(conn, job_id, document_version_id, lease_owner, fencing_token)
    if not prepared:
        chunks = build_chunks(to_markdown(file_path), title or Path(file_name).stem)
        vectors = index = None
        if chroma_store.embeddings_enabled():
            model = current_model()
            index = chroma_store.collection_name(model)
            vectors = embed_texts([c.content for c in chunks if not c.is_parent], model=model)
        _prepare(doc_id, document_version_id, chunks, vectors, index, job_id, lease_owner, fencing_token)

    after = 0
    while True:
        with engine.connect() as conn:
            _prepared(conn, job_id, document_version_id, lease_owner, fencing_token)
            rows = conn.execute(text('''SELECT c.id, o.payload, d.space_id, c.embedding_collection
                FROM doc_chunk c JOIN knowledge_embedding_outbox o ON o.chunk_id=c.id
                JOIN document d ON d.id=c.doc_id WHERE c.document_version_id=:v AND c.id>:after
                ORDER BY c.id LIMIT 128'''), {'v': document_version_id, 'after': after}).fetchall()
        if not rows:
            return
        children = [(r.id, list(struct.unpack(f'<{len(r.payload)//4}f', r.payload))) for r in rows]
        chroma_store.write_children(doc_id, document_version_id, rows[0].space_id, children, index=rows[0].embedding_collection)
        after = rows[-1].id
