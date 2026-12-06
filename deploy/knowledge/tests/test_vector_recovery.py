"""Exercise offline rebuild and SQL visibility using an isolated Knowledge MySQL + Chroma."""
import os
import uuid

import pytest
from sqlalchemy import text

from app import chroma_store
from app.config import settings
from app.db import engine, init_knowledge_db
from app.retrieval import bm25, store
from tools import rebuild_vectors


@pytest.mark.skipif(os.getenv('KNOWLEDGE_TEST_REBUILD') != '1', reason='requires an empty Knowledge restore test database')
def test_interrupted_rebuild_unpublish_and_delete(monkeypatch):
    init_knowledge_db()
    space = uuid.uuid4().hex
    old_prefix = f'kg-test-restore-{space}'
    monkeypatch.setenv('KNOWLEDGE_CHROMA_PREFIX', old_prefix)
    monkeypatch.setattr(settings, 'embed_dim', 3)
    monkeypatch.setattr(settings, 'embed_api_key', 'synthetic')
    monkeypatch.setattr(rebuild_vectors, 'embed_texts', lambda rows, *, model: [[1., 0., 0.] for _ in rows])

    documents, chunks = [], []
    with engine.begin() as conn:
        if conn.execute(text('SELECT 1 FROM document LIMIT 1')).first():
            pytest.fail('use an empty, dedicated Knowledge MySQL database')
        conn.execute(text('INSERT INTO knowledge_space(id,name) VALUES(:s,:s)'), {'s': space})
        for token in ('blueword', 'greenword'):
            doc = conn.execute(text('INSERT INTO document(space_id,title) VALUES(:s,:t)'), {'s': space, 't': token}).lastrowid
            version = conn.execute(text('''INSERT INTO document_version(document_id, version, checksum, storage_path, status)
                VALUES(:d,1,:checksum,:path,'READY')'''), {'d': doc, 'checksum': 'a' * 64, 'path': f'{doc}/1.md'}).lastrowid
            chunk = conn.execute(text('''INSERT INTO doc_chunk(doc_id,document_version_id,ordinal_index,is_parent,content)
                VALUES(:d,:v,0,FALSE,:t)'''), {'d': doc, 'v': version, 't': token}).lastrowid
            conn.execute(text('UPDATE document SET current_version_id=:v WHERE id=:d'), {'d': doc, 'v': version})
            documents.append(doc)
            chunks.append(chunk)
        conn.execute(text('UPDATE knowledge_index_state SET epoch=epoch+1 WHERE id=1'))

    def vector_hits():
        return {hit.chunk_id for hit in store.vector_search([1., 0., 0.], top_k=2, knowledge_space_ids=[space])}

    def sql_collections():
        with engine.connect() as conn:
            return set(conn.execute(text('SELECT embedding_collection FROM doc_chunk')).scalars())

    old_index = chroma_store.collection_name()
    assert rebuild_vectors.rebuild(True, 1)['indexed'] == 2
    assert vector_hits() == set(chunks)
    assert [hit.chunk_id for hit in bm25.search('blueword', knowledge_space_ids=[space])] == [chunks[0]]

    monkeypatch.setenv('KNOWLEDGE_CHROMA_PREFIX', old_prefix + '-new')
    send = chroma_store.write_children

    def interrupt_second(doc, *args, **kwargs):
        if doc == documents[1]:
            raise ConnectionError('simulated failure after first batch')
        send(doc, *args, **kwargs)

    with monkeypatch.context() as fault:
        fault.setattr(chroma_store, 'write_children', interrupt_second)
        with pytest.raises(ConnectionError, match='first batch'):
            rebuild_vectors.rebuild(True, 1)
    assert chroma_store.collection().count() == 1
    assert sql_collections() == {old_index}
    assert vector_hits() == set()
    with monkeypatch.context() as old:
        old.setenv('KNOWLEDGE_CHROMA_PREFIX', old_prefix)
        assert vector_hits() == set(chunks)

    def changed_publication(doc, *args, **kwargs):
        send(doc, *args, **kwargs)
        if doc == documents[1]:
            with engine.begin() as conn:
                conn.execute(text('UPDATE knowledge_index_state SET epoch=epoch+1 WHERE id=1'))

    with monkeypatch.context() as fault:
        fault.setattr(chroma_store, 'write_children', changed_publication)
        with pytest.raises(RuntimeError, match='current corpus changed'):
            rebuild_vectors.rebuild(True, 1)
    assert sql_collections() == {old_index}
    assert rebuild_vectors.rebuild(True, 1)['indexed'] == 2
    assert vector_hits() == set(chunks)
    assert sql_collections() == {chroma_store.collection_name()}

    # Keep lexical cache and Chroma candidates stale to exercise SQL checks at read time.
    bm25.rebuild()
    with engine.begin() as conn:
        conn.execute(text('UPDATE document SET current_version_id=NULL WHERE id=:id'), {'id': documents[0]})
        conn.execute(text('DELETE FROM doc_chunk WHERE doc_id=:id'), {'id': documents[1]})
        conn.execute(text('DELETE FROM document_version WHERE document_id=:id'), {'id': documents[1]})
        conn.execute(text('DELETE FROM document WHERE id=:id'), {'id': documents[1]})
    assert chroma_store.collection().count() == 2
    assert vector_hits() == set()
    for term in ('blueword', 'greenword'):
        assert bm25.search(term, knowledge_space_ids=[space]) == []
    assert rebuild_vectors.rebuild(False)['current_children'] == 0
