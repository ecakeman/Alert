"""Opt-in verification using the migrate image and THREE disposable, isolated stores."""
import hashlib
import json
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import pytest
from sqlalchemy import text

from app import a2a_receipts, chroma_store
from app.config import settings
from app.db import engine
from app.retrieval.store import vector_search
from tools import rebuild_vectors


@pytest.mark.skipif(os.getenv('KNOWLEDGE_TEST_IMPORT') != '1', reason='requires empty migration test databases')
def test_import_existing_vectors_and_rebuild(tmp_path, monkeypatch):
    import psycopg
    from psycopg.rows import dict_row
    from tools import migrate_postgres

    assert settings.embed_dim == 3
    assert os.environ['KNOWLEDGE_CHROMA_PREFIX'].startswith('kg-test-')
    upload = tmp_path / '71/1.md'
    upload.parent.mkdir()
    upload.write_bytes(b'# postgres sample\nconnection pool maintenance')
    checksum = hashlib.sha256(upload.read_bytes()).hexdigest()
    with psycopg.connect(os.environ['KNOWLEDGE_SOURCE_POSTGRES_URL']) as pg:
        pg.execute('CREATE EXTENSION IF NOT EXISTS vector')
        ddl = Path('/app/tools/source_schema.sql').read_text().replace('__EMBED_DIM__', '3')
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
        pg.execute("SELECT setval('public.document_id_seq',1400,false)")
        deleted = pg.execute("INSERT INTO document(space_id,title) VALUES('Ops','discarded') RETURNING id").fetchone()[0]
        assert deleted == 1400
        pg.execute('DELETE FROM document WHERE id=%s', (deleted,))
        pg.execute('ALTER SEQUENCE public.document_version_id_seq RENAME TO "Version ""Seq"')
        pg.execute('ALTER SEQUENCE public."Version ""Seq" RESTART WITH 2000')
        pg.execute("SELECT setval('public.doc_chunk_id_seq',12,true)")
        pg.execute("SELECT setval('public.ingestion_job_id_seq',3200,false)")
        pg.execute('SAVEPOINT burned')
        assert pg.execute("INSERT INTO ingestion_job(document_version_id,status) VALUES(999,'PENDING') RETURNING id").fetchone()[0] == 3200
        pg.execute('ROLLBACK TO burned')
        pg.execute('ALTER SEQUENCE public.llm_call_id_seq RESTART WITH 4100')

    # Run unsupported-source checks before target initialization; roll back each temporary definition.
    with psycopg.connect(os.environ['KNOWLEDGE_SOURCE_POSTGRES_URL'], row_factory=dict_row) as pg:
        for definition in ('ALTER SEQUENCE public.document_id_seq INCREMENT BY 2',
                           'ALTER SEQUENCE public.document_id_seq CYCLE',
                           'ALTER TABLE public.document DROP CONSTRAINT document_pkey',
                           'ALTER TABLE public.document ALTER COLUMN id DROP DEFAULT',
                           'ALTER TABLE public.document ALTER COLUMN id SET DEFAULT 77',
                           "INSERT INTO public.document(id,space_id,title) VALUES(0,'Ops','invalid')",
                           'ALTER SEQUENCE public.document_id_seq RESTART WITH 9223372036854775807'):
            pg.execute('SAVEPOINT unsupported')
            pg.execute(definition)
            if 'RESTART' in definition:
                pg.execute("SELECT nextval('public.document_id_seq')")
            with pytest.raises(ValueError, match='public.document'):
                migrate_postgres.source_identities(pg)
            pg.execute('ROLLBACK TO unsupported')

    with pytest.raises(ValueError, match='missing upload'):
        migrate_postgres.migrate(False, tmp_path / 'missing')
    counts = migrate_postgres.migrate(False, tmp_path)
    expected_counts = {'knowledge_space': 1, 'document': 1, 'document_version': 1, 'doc_chunk': 2,
                       'ingestion_job': 1, 'knowledge_invocation': 1, 'llm_call': 0, 'system_config': 1}
    assert {table: counts[table] for table in expected_counts} == expected_counts
    assert counts['child_vectors'] == 1
    expected_ids = {'document': (1401, 71, 1401), 'document_version': (2000, 81, 2000),
                    'doc_chunk': (13, 92, 93), 'ingestion_job': (3201, 101, 3201), 'llm_call': (4100, None, 4100)}
    for table, (pg_next, maximum, mysql_next) in expected_ids.items():
        assert counts['identities'][table] == {'pg_next': pg_next, 'max_id': maximum, 'mysql_next': mysql_next}

    copy_table = migrate_postgres.copy_table

    def fail_after_rows(pg, target, table, columns, index):
        if table == 'llm_call':
            raise RuntimeError('simulated interrupted copy')
        return copy_table(pg, target, table, columns, index)

    with monkeypatch.context() as interrupted:
        interrupted.setenv('KNOWLEDGE_CHROMA_PREFIX', os.environ['KNOWLEDGE_CHROMA_PREFIX'] + '-aborted')
        interrupted.setattr(migrate_postgres, 'copy_table', fail_after_rows)
        with pytest.raises(RuntimeError, match='simulated interrupted copy'):
            migrate_postgres.migrate(True, tmp_path)
    with engine.connect() as conn:
        for table in expected_counts:
            assert conn.execute(text(f'SELECT COUNT(*) FROM `{table}`')).scalar_one() == 0

    command = [sys.executable, '-m', 'tools.migrate_postgres', '--files-root', str(tmp_path), '--apply']
    imported = json.loads(subprocess.check_output(command, text=True))
    assert imported == counts
    assert chroma_store.collection().count() == 1
    hits = vector_search([1., 0., 0.], knowledge_space_ids=['Ops'])
    assert [(h.doc_id, h.chunk_id, h.parent_id, h.content) for h in hits] == [(71, 92, 91, 'connection pool maintenance')]
    assert vector_search([1., 0., 0.], knowledge_space_ids=['ops']) == []
    assert a2a_receipts.claim('caller', 'cached', 'f' * 64, 5)[-1] == {'excerpt': '中文'}
    with engine.connect() as conn:
        for table, expected in expected_counts.items():
            assert conn.execute(text(f'SELECT COUNT(*) FROM `{table}`')).scalar_one() == expected
        assert conn.execute(text('SELECT created_at FROM document WHERE id=71')).scalar_one() == datetime(2025, 4, 6, 4, 15, 27, 123456)
        assert conn.execute(text('SELECT chunks_prepared,attempts,fencing_token FROM ingestion_job WHERE id=101')).one() == (1, 2, 4)
    with pytest.raises(ValueError, match='not empty'):
        migrate_postgres.migrate(True, tmp_path)

    monkeypatch.setenv('KNOWLEDGE_CHROMA_PREFIX', os.environ['KNOWLEDGE_CHROMA_PREFIX'] + '-rebuilt')
    assert rebuild_vectors.rebuild(False)['current_children'] == 1
    assert vector_search([1., 0., 0.], knowledge_space_ids=['Ops']) == []
    monkeypatch.setattr(settings, 'embed_api_key', 'synthetic')
    monkeypatch.setattr(rebuild_vectors, 'embed_texts', lambda items, *, model: [[0., 1., 0.] for _ in items])
    assert rebuild_vectors.rebuild(True)['indexed'] == 1
    assert [(hit.chunk_id, hit.score) for hit in vector_search([0., 1., 0.], knowledge_space_ids=['Ops'])] == [(92, 1.0)]

    with psycopg.connect(os.environ['KNOWLEDGE_SOURCE_POSTGRES_URL']) as pg:
        for table, (pg_next, _, _) in expected_ids.items():
            assert pg.execute("SELECT nextval(pg_get_serial_sequence(%s,'id'))", (f'public.{table}',)).fetchone()[0] == pg_next
    with engine.begin() as conn:
        doc = conn.execute(text("INSERT INTO document(space_id,title) VALUES('Ops','first allocated')")).lastrowid
        version = conn.execute(text("""INSERT INTO document_version(document_id,version,checksum,storage_path,status)
            VALUES(:doc,1,:checksum,'probe','PENDING')"""), {'doc': doc, 'checksum': checksum}).lastrowid
        chunk = conn.execute(text('''INSERT INTO doc_chunk(doc_id,document_version_id,ordinal_index,is_parent,content)
            VALUES(:doc,:version,0,FALSE,'probe')'''), {'doc': doc, 'version': version}).lastrowid
        job = conn.execute(text("INSERT INTO ingestion_job(document_version_id,status) VALUES(:v,'PENDING')"), {'v': version}).lastrowid
        call = conn.execute(text("INSERT INTO llm_call(node,model,status) VALUES('embed','synthetic','ok')")).lastrowid
        assert (doc, version, chunk, job, call) == (1401, 2000, 93, 3201, 4100)


@pytest.mark.skipif(os.getenv('KNOWLEDGE_TEST_IDENTITIES') != '1', reason='requires a fresh pair of migration test databases')
def test_consecutive_ids_interior_gap_and_default_empty_sequence():
    import psycopg

    with psycopg.connect(os.environ['KNOWLEDGE_SOURCE_POSTGRES_URL']) as pg:
        pg.execute('CREATE EXTENSION IF NOT EXISTS vector')
        pg.execute(Path('/app/tools/source_schema.sql').read_text().replace('__EMBED_DIM__', '3'))
        if pg.execute('SELECT 1 FROM knowledge_space LIMIT 1').fetchone():
            pytest.fail('use a fresh, empty source database for this test')
        pg.execute("INSERT INTO knowledge_space VALUES ('ops','Ops')")
        for n in (1, 2, 3):
            assert pg.execute("INSERT INTO document(space_id,title) VALUES('ops',%s) RETURNING id", (str(n),)).fetchone()[0] == n
        for n in (1, 2, 3, 4):
            assert pg.execute('''INSERT INTO document_version(document_id,version,checksum,storage_path,status)
                VALUES(1,%s,%s,%s,'READY') RETURNING id''', (n, 'a' * 64, f'1/{n}.txt')).fetchone()[0] == n
        pg.execute('DELETE FROM document_version WHERE id=2')
        pg.execute('UPDATE document SET current_version_id=4 WHERE id=1')
        assert pg.execute('SELECT last_value,is_called FROM public.llm_call_id_seq').fetchone() == (1, False)

    command = [sys.executable, '-m', 'tools.migrate_postgres', '--apply']
    summary = json.loads(subprocess.check_output(command, text=True))
    assert {table: summary[table] for table in ('document', 'document_version', 'llm_call')} == {
        'document': 3, 'document_version': 3, 'llm_call': 0}
    expected = {'document': (3, 4), 'document_version': (4, 5), 'doc_chunk': (None, 1),
                'ingestion_job': (None, 1), 'llm_call': (None, 1)}
    with psycopg.connect(os.environ['KNOWLEDGE_SOURCE_POSTGRES_URL']) as pg:
        for table, (maximum, next_id) in expected.items():
            assert summary['identities'][table] == {'pg_next': next_id, 'max_id': maximum, 'mysql_next': next_id}
            actual = pg.execute("SELECT nextval(pg_get_serial_sequence(%s,'id'))", (f'public.{table}',)).fetchone()[0]
            assert actual == next_id

    with engine.begin() as conn:
        assert conn.execute(text('SELECT id FROM document ORDER BY id')).scalars().all() == [1, 2, 3]
        assert conn.execute(text('SELECT id FROM document_version ORDER BY id')).scalars().all() == [1, 3, 4]
        assert conn.execute(text('SELECT current_version_id FROM document WHERE id=1')).scalar_one() == 4
        doc = conn.execute(text("INSERT INTO document(space_id,title) VALUES('ops','next')")).lastrowid
        version = conn.execute(text('''INSERT INTO document_version(document_id,version,checksum,storage_path,status)
            VALUES(:d,1,:checksum,'probe','PENDING')'''), {'d': doc, 'checksum': 'b' * 64}).lastrowid
        chunk = conn.execute(text('''INSERT INTO doc_chunk(doc_id,document_version_id,ordinal_index,is_parent,content)
            VALUES(:d,:v,0,FALSE,'first')'''), {'d': doc, 'v': version}).lastrowid
        job = conn.execute(text("INSERT INTO ingestion_job(document_version_id,status) VALUES(:v,'PENDING')"), {'v': version}).lastrowid
        call = conn.execute(text("INSERT INTO llm_call(node,model,status) VALUES('embed','probe','ok')")).lastrowid
        assert (doc, version, chunk, job, call) == (4, 5, 1, 1, 1)
