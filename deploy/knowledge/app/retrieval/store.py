"""Resolve cosine candidates against the current, authorized MySQL document versions."""
from __future__ import annotations

import os
from dataclasses import dataclass

from sqlalchemy import bindparam, text

from app import chroma_store
from app.config import settings
from app.db import engine
from app.embedding_model import ACTIVE_MODEL_SQL, current_model


@dataclass
class Hit:
    chunk_id: int
    doc_id: int
    parent_id: int | None
    content: str
    section_path: str | None
    page: int | None
    score: float
    leg: str
    document_version_id: int | None = None
    title: str | None = None
    knowledge_space_id: str | None = None


def visible_children(ids: list[int], spaces: list[str] | None, doc_ids: list[int] | None = None,
                     *, model: str | None = None) -> dict:
    if not ids or spaces == []:
        return {}
    query = '''SELECT c.id, c.doc_id, c.parent_id, c.content, c.section_path, c.page,
                      c.document_version_id, d.title, d.space_id
               FROM doc_chunk c JOIN document d ON d.id=c.doc_id
               JOIN document_version v ON v.id=c.document_version_id AND v.document_id=d.id
               WHERE c.is_parent=FALSE AND d.current_version_id=v.id AND v.status='READY' AND c.id IN :ids'''
    args = {'ids': ids}
    if spaces is not None:
        query += ' AND d.space_id IN :spaces'
        args['spaces'] = spaces
    if doc_ids:
        query += ' AND d.id IN :docs'
        args['docs'] = doc_ids
    if model is not None:
        query += f' AND c.embedding_collection=:idx AND {ACTIVE_MODEL_SQL}=:model'
    statement = text(query)
    statement = statement.bindparams(*(bindparam(key, expanding=True) for key in args))
    if model is not None:
        args.update(idx=chroma_store.collection_name(model), model=model, default_model=settings.embed_model)
    with engine.connect() as conn:
        return {row[0]: row for row in conn.execute(statement, args)}


def vector_search(query_vec: list[float], *, top_k: int | None = None,
                  doc_ids: list[int] | None = None, knowledge_space_ids: list[str] | None = None,
                  model: str | None = None) -> list[Hit]:
    if knowledge_space_ids == []:
        return []
    limit = top_k or settings.top_k_per_leg
    filters = []
    if knowledge_space_ids:
        filters.append({'space': {'$in': knowledge_space_ids}})
    if doc_ids:
        filters.append({'doc': {'$in': doc_ids}})
    where = {'$and': filters} if len(filters) > 1 else next(iter(filters), None)
    model = model or current_model()
    target = chroma_store.collection(chroma_store.collection_name(model))
    scan_limit = max(limit, int(os.environ.get('KNOWLEDGE_VECTOR_SCAN_LIMIT', 2048)))
    count = min(target.count(), scan_limit)
    size = min(limit, count)
    while size:
        result = target.query(query_embeddings=[query_vec], where=where, n_results=size, include=['distances'])
        ranked = [(key, distance) for key, distance in zip(result['ids'][0], result['distances'][0], strict=True)]
        ids = [tuple(map(int, key.split(':'))) for key, _ in ranked]
        visible = {}
        for start in range(0, len(ids), 500):
            visible.update(visible_children([chunk for _, chunk in ids[start:start + 500]], knowledge_space_ids,
                                            doc_ids, model=model))
        hits = []
        for (version, chunk), (_, distance) in zip(ids, ranked, strict=True):
            row = visible.get(chunk)
            if row and row[6] == version:
                hits.append(Hit(*row[:6], round(1 - float(distance), 4), 'vector', *row[6:]))
        if len(hits) >= limit or len(ranked) < size or size == count:
            return hits[:limit]
        size = min(size * 2, count)
    return []


def fetch_parents(parent_ids: list[int]) -> dict[int, Hit]:
    if not parent_ids:
        return {}
    query = text('''SELECT id, doc_id, NULL, content, section_path, page FROM doc_chunk
                    WHERE is_parent=TRUE AND id IN :ids''').bindparams(bindparam('ids', expanding=True))
    with engine.connect() as conn:
        return {row[0]: Hit(*row, 0., 'parent') for row in conn.execute(query, {'ids': parent_ids})}
