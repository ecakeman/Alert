"""Integration regression for a disposable PostgreSQL v5, MySQL 8.4 and Chroma.

Set ALERTFLOW_IMPORT_TEST_POSTGRES_URL, ALERTFLOW_IMPORT_TEST_MYSQL_URL and
ALERTFLOW_IMPORT_TEST_CHROMA_URL to prepared empty stores. From the repository root run
`uv run --frozen --project agent --with 'psycopg[binary]' python -m pytest deploy/migrate -q`.
"""

import asyncio
import json
import os
import sys
import uuid
from pathlib import Path

import pytest
from alertflow_agent.db import connect
from alertflow_agent.fault_vectors import FaultVectors
from alertflow_agent.fd import fault_content_hash

PAYLOAD = '{"ratio": 0.123456789012345678901234567890123456789}'


def seed(pg, service, archived, open_episode, task, archived_doc, open_doc):
    pg.execute(
        """
        INSERT INTO system.services(service_id,service_key,name,monitor_aggregation_mode,authority_producer_id,created_at,updated_at)
        VALUES (%s,'migration-test','orders','ANY_REQUIRED','producer',now(),now())
    """,
        (service,),
    )
    for episode, status in ((archived, "ARCHIVED"), (open_episode, "RESOLVED")):
        pg.execute(
            """
            INSERT INTO system.episodes(episode_id,service_id,status,started_by,started_at,created_at,updated_at)
            VALUES (%s,%s,%s,'APP',now(),now(),now())
        """,
            (episode, service, status),
        )
    pg.execute(
        """
        INSERT INTO system.agent_tasks(task_id,episode_id,task_type,status,execution_generation,max_attempts,created_at,updated_at)
        VALUES (%s,%s,'ARCHIVE','SUCCEEDED',2,3,now(),now())
    """,
        (task, archived),
    )
    for generation, digest in [(1, "1" * 64), (2, "2" * 64)]:
        pg.execute(
            """
            INSERT INTO system.episode_fault_document_refs(episode_id,fd_id,task_id,execution_generation,content_hash,registered_at)
            VALUES (%s,%s,%s,%s,%s,now())
        """,
            (archived, archived_doc, task, generation, digest),
        )
    pg.execute(
        """
        INSERT INTO cognitive.fault_documents(fd_id,episode_id,service_id,archived_at,investigation_content,diagnosis_report,
            search_index,search_text,embedding,embedding_model,index_status,created_at,updated_at)
        VALUES (%s,%s,%s,now(),'pool exhausted','{"summary":"pool"}','{"summary":"pool"}',
            'pool exhausted',%s,'deterministic-v1','READY',now(),now())
    """,
        (open_doc, open_episode, service, json.dumps([1] + [0] * 383)),
    )
    # Retain a low row but delete the allocated high event. The monitor sequence has never returned its new start.
    pg.execute("SELECT setval(pg_get_serial_sequence('system.service_monitor_points','point_seq'),91,false)")
    pg.execute("SELECT setval(pg_get_serial_sequence('system.episode_app_events','event_seq'),20,false)")
    pg.execute(
        """
        INSERT INTO system.episode_app_events(event_record_id,episode_id,service_id,producer_id,event_id,event_kind,
            event_time,received_at,schema_version,payload)
        SELECT gen_random_uuid(),%s,%s,'producer',i::text,'DIAGNOSTIC_INFO',now(),now(),1,%s::jsonb
        FROM generate_series(1,2) i
    """,
        (archived, service, PAYLOAD),
    )
    pg.execute("DELETE FROM system.episode_app_events WHERE event_seq=21")


async def import_cli(env, error=None):
    script = Path(__file__).with_name("postgres_to_mysql.py")
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        script,
        "--apply",
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, err = await proc.communicate()
    if error is None:
        assert proc.returncode == 0, err.decode()
        return json.loads(out)
    assert proc.returncode != 0 and error in err.decode(), err.decode()


async def clear_test_rows(pg, cur, service, task, doc, staged):
    tables = (
        ("system", "episode_fault_document_refs", "task_id", task),
        ("system", "agent_tasks", "task_id", task),
        ("system", "episode_app_events", "service_id", service),
        ("cognitive", "fault_documents", "service_id", service),
        ("system", "episodes", "service_id", service),
        ("system", "services", "service_id", service),
    )
    await cur.execute("DELETE FROM fault_index_jobs WHERE task_id=%s", (task,))
    await cur.execute("DELETE FROM fault_document_revisions WHERE fd_id IN (%s,%s)", (doc, staged))
    for schema, table, key, value in tables:
        pg.execute(f"DELETE FROM {schema}.{table} WHERE {key}=%s", (value,))
        await cur.execute(f"DELETE FROM alertflow_{schema}.{table} WHERE {key}=%s", (value,))


@pytest.mark.asyncio
async def test_archive_publication_rollback_and_next_identities():
    pg_url, mysql_url, chroma_url = (
        os.getenv(f"ALERTFLOW_IMPORT_TEST_{name}_URL") for name in ("POSTGRES", "MYSQL", "CHROMA")
    )
    if not all((pg_url, mysql_url, chroma_url)):
        pytest.skip("requires explicitly configured disposable PostgreSQL v5, MySQL 8.4 and Chroma")
    import psycopg

    env = {
        **os.environ,
        "ALERTFLOW_SOURCE_POSTGRES_URL": pg_url,
        "ALERTFLOW_DATABASE_URL": mysql_url,
        "CHROMA_URL": chroma_url,
        "ALERTFLOW_EMBEDDING_DIM": "384",
    }
    service, archived, opened, task, doc, staged = [str(uuid.uuid4()) for _ in range(6)]
    mysql = await connect(mysql_url)
    seeded = False
    published = None
    try:
        with psycopg.connect(pg_url, autocommit=True) as pg:
            assert pg.execute("SELECT COUNT(*) FROM system.services").fetchone() == (0,)
            async with mysql.cursor() as cur:
                await cur.execute("SELECT COUNT(*) FROM alertflow_system.services")
                assert await cur.fetchone() == (0,)
            with pg.transaction():
                seed(pg, service, archived, opened, task, doc, staged)
            seeded = True
            no_receipt = "no READY fault document with a matching archive receipt"

            async def expect_rollback():
                await import_cli(env, no_receipt)
                async with mysql.cursor() as cur:
                    for table in (
                        "alertflow_system.services",
                        "fault_document_revisions",
                        "fault_index_jobs",
                    ):
                        await cur.execute(f"SELECT COUNT(*) FROM {table}")
                        assert await cur.fetchone() == (0,)

            await expect_rollback()  # The receipt points to a missing document.
            pg.execute(
                """
                INSERT INTO cognitive.fault_documents
                SELECT %s,%s,service_id,archived_at,investigation_content,diagnosis_report,search_index,search_text,
                       search_vector,embedding,embedding_model,'FAILED',index_error,created_at,updated_at
                FROM cognitive.fault_documents WHERE fd_id=%s
            """,
                (doc, archived, staged),
            )
            await expect_rollback()  # Present but FAILED.
            pg.execute("UPDATE cognitive.fault_documents SET index_status='READY' WHERE fd_id=%s", (doc,))
            digest = fault_content_hash("pool exhausted", {"summary": "pool"})
            pg.execute(
                "UPDATE system.episode_fault_document_refs SET content_hash=%s WHERE execution_generation=1",
                (digest,),
            )
            await expect_rollback()  # Only an obsolete generation matches the hash.
            pg.execute(
                "UPDATE system.episode_fault_document_refs SET content_hash=%s WHERE execution_generation=2",
                (digest,),
            )
            copied = await import_cli(env)
            assert copied["cognitive.fault_documents"] == 2
            async with mysql.cursor() as cur:
                await cur.execute(
                    "SELECT status,task_id,execution_generation,fd_id,index_revision FROM fault_index_jobs"
                )
                jobs = await cur.fetchall()
                assert len(jobs) == 1 and jobs[0][:4] == ("INDEXED", task, 2, doc)
                published = jobs[0][4]
                await cur.execute("SELECT fd_id,index_status,published_revision FROM fault_documents")
                assert set(await cur.fetchall()) == {(doc, "READY", published), (staged, "BUILDING", None)}
                await cur.execute(
                    "SELECT execution_generation,index_revision FROM alertflow_system.episode_fault_document_refs"
                )
                assert set(await cur.fetchall()) == {(1, None), (2, published)}
                await cur.execute(
                    "SELECT index_revision FROM fault_document_revisions WHERE fd_id=%s", (staged,)
                )
                unpublished = (await cur.fetchone())[0]
                await cur.execute("SELECT event_seq,payload FROM alertflow_system.episode_app_events")
                assert await cur.fetchone() == (20, PAYLOAD)
                await cur.execute("SET SESSION information_schema_stats_expiry=0")
                await cur.execute(
                    "SELECT table_name,auto_increment FROM information_schema.tables WHERE table_schema='alertflow_system' AND auto_increment IS NOT NULL"
                )
                assert dict(await cur.fetchall()) == {"service_monitor_points": 91, "episode_app_events": 22}
                await cur.execute(
                    """
                    INSERT INTO alertflow_system.episode_app_events (event_record_id,episode_id,service_id,producer_id,event_id,
                        event_kind,event_time,received_at,schema_version,payload)
                    VALUES (UUID(),%s,%s,'producer','after-import','DIAGNOSTIC_INFO',UTC_TIMESTAMP(),UTC_TIMESTAMP(),1,'{}')
                """,
                    (archived, service),
                )
                assert cur.lastrowid == 22
            col = await FaultVectors(chroma_url, dimension=384).collection()
            assert (await col.get(ids=[published, unpublished], include=[]))["ids"] == [published]
            await import_cli(env, "target table must be empty")
    finally:
        try:
            if seeded:
                with psycopg.connect(pg_url) as cleanup:
                    async with mysql.cursor() as cur:
                        await clear_test_rows(cleanup, cur, service, task, doc, staged)
            if published:
                col = await FaultVectors(chroma_url, dimension=384).collection()
                await col.delete(ids=[published])
        finally:
            mysql.close()
