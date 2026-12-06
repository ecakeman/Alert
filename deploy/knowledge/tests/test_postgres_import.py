"""Opt-in verification using the migrate image and THREE disposable, isolated stores."""
import hashlib
import os
from datetime import datetime
from pathlib import Path

import pytest
from sqlalchemy import text

from app import a2a_receipts, chroma_store
from app.config import settings
from app.db import engine
from app.retrieval.store import vector_search
from tools import migrate_postgres, rebuild_vectors


@pytest.mark.skipif(os.getenv('KNOWLEDGE_TEST_IMPORT') != '1', reason='requires empty migration test databases')
def test_import_existing_vectors_and_rebuild(tmp_path, monkeypatch):
    import psycopg

    assert settings.embed_dim == 3
    assert os.environ['KNOWLEDGE_CHROMA_PREFIX'].startswith('kg-test-')
    upload = tmp_path / '71/1.md'
    upload.parent.mkdir()
    upload.write_bytes(b'# postgres sample\nconnection pool maintenance')
    checksum = hashlib.sha256(upload.read_bytes()).hexdigest()
    with psycopg.connect(os.environ['KNOWLEDGE_SOURCE_POSTGRES_URL']) as pg:
        pg.execute('CREATE EXTENSION IF NOT EXISTS vector')
        ddl = Path('/app/app/schema_knowledge.sql').read_text().replace('__EMBED_DIM__', '3')
        pg.execute(ddl)
        if pg.execute('SELECT 1 FROM knowledge_space LIMIT 1').fetchone():
            pytest.fail('use a fresh, empty source database for this test')
        pg.execute('CREATE TABLE system_config (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TIMESTAMPTZ DEFAULT now())')
        pg.execute("INSERT INTO system_config(key,value) VALUES('embed.model','synthetic-3')")
        pg.execute("INSERT INTO knowledge_space VALUES ('Ops','知识库')")
        pg.execute("INSERT INTO document VALUES(71,'Ops','手册',81,'2025-04-06 12:15:27.123456+08')")
        pg.execute("INSERT INTO document_version VALUES(81,71,1,%s,'71/1.md','READY')", (checksum,))
        pg.execute('''INSERT INTO doc_chunk(id,doc_id,document_version_id,parent_id,is_parent,content,embedding)
            VALUES (91,71,81,NULL,true,'parent',NULL),(92,71,81,91,false,'connection pool maintenance','[1,0,0]')''')
        pg.execute("INSERT INTO ingestion_job(id,document_version_id,status,attempts,fencing_token) VALUES(101,81,'READY',2,4)")
        pg.execute('''INSERT INTO knowledge_invocation(caller_id,invocation_id,request_hash,status,result_json,attempts,fencing_token)
            VALUES ('caller','cached',%s,'COMPLETED','{"excerpt":"中文"}',2,7)''', ('f' * 64,))
        pg.execute("INSERT INTO llm_call(id,node,model,status) VALUES(111,'embed','synthetic-3','ok')")

    with pytest.raises(ValueError, match='missing upload'):
        migrate_postgres.migrate(False, tmp_path / 'missing')
    counts = migrate_postgres.migrate(False, tmp_path)
    assert counts['child_vectors'] == 1 and counts['doc_chunk'] == 2 and counts['system_config'] == 1
    assert migrate_postgres.migrate(True, tmp_path) == counts
    assert chroma_store.collection().count() == 1
    hits = vector_search([1., 0., 0.], knowledge_space_ids=['Ops'])
    assert [(h.doc_id, h.chunk_id, h.parent_id, h.content) for h in hits] == [(71, 92, 91, 'connection pool maintenance')]
    assert vector_search([1., 0., 0.], knowledge_space_ids=['ops']) == []
    assert a2a_receipts.claim('caller', 'cached', 'f' * 64, 5)[-1] == {'excerpt': '中文'}
    with engine.connect() as conn:
        assert conn.execute(text('SELECT created_at FROM document WHERE id=71')).scalar_one() == datetime(2025, 4, 6, 4, 15, 27, 123456)
        assert conn.execute(text('SELECT chunks_prepared,attempts,fencing_token FROM ingestion_job WHERE id=101')).one() == (1, 2, 4)
    with pytest.raises(ValueError, match='not empty'):
        migrate_postgres.migrate(True, tmp_path)

    monkeypatch.setenv('KNOWLEDGE_CHROMA_PREFIX', os.environ['KNOWLEDGE_CHROMA_PREFIX'] + '-rebuilt')
    assert rebuild_vectors.rebuild(False)['current_children'] == 1
    assert vector_search([1., 0., 0.], knowledge_space_ids=['Ops']) == []
    monkeypatch.setattr(settings, 'embed_api_key', 'synthetic')
    monkeypatch.setattr(rebuild_vectors, 'embed_texts', lambda items: [[0., 1., 0.] for _ in items])
    assert rebuild_vectors.rebuild(True)['indexed'] == 1
    assert [(hit.chunk_id, hit.score) for hit in vector_search([0., 1., 0.], knowledge_space_ids=['Ops'])] == [(92, 1.0)]
