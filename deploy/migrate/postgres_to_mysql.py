"""Offline copy of an AlertFlow v5 PostgreSQL snapshot into empty MySQL databases."""

import argparse
import asyncio
import hashlib
import json
import os
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime

import psycopg
from alertflow_agent.db import connect, transaction
from alertflow_agent.fault_vectors import FaultVectors
from alertflow_agent.fd import fault_content_hash, lexical_text, revision_id
from langgraph.checkpoint.mysql.asyncmy import AsyncMySaver
from psycopg import sql

# Parent tables precede their children. Milestones managed by Goose and the two
# saver implementations have different meanings and are initialized separately.
SYSTEM = (
    "services",
    "service_monitor_targets",
    "service_monitor_target_states",
    "service_source_states",
    "service_monitor_points",
    "episodes",
    "application_event_receipts",
    "episode_app_events",
    "agent_tasks",
    "episode_input_versions",
    "episode_artifact_refs",
    "episode_fault_document_refs",
    "outbox_events",
)
COGNITIVE = ("agent_task_receipts", "episode_artifacts")
CHECKPOINTS = ("checkpoint_blobs", "checkpoints", "checkpoint_writes")
SCHEMAS = {"system": "alertflow_system", "cognitive": "alertflow_cognitive"}
BATCH_SIZE = 200
IDENTITIES = {"service_monitor_points": "point_seq", "episode_app_events": "event_seq"}
MAX_BIGINT = 2**63 - 1


def identifier(name: str) -> str:
    return "`" + name.replace("`", "``") + "`"


def db_value(value):
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, datetime) and value.tzinfo is not None:
        return value.astimezone(UTC).replace(tzinfo=None)
    if isinstance(value, list):  # trigger_sources TEXT[] -> JSON array
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, memoryview):
        return value.tobytes()
    return value


def columns(pg, schema: str, table: str) -> list[tuple[str, str]]:
    return pg.execute(
        "SELECT column_name, udt_name FROM information_schema.columns "
        "WHERE table_schema=%s AND table_name=%s ORDER BY ordinal_position",
        (schema, table),
    ).fetchall()


def next_identity(pg, table: str, column: str) -> int:
    # Source writers are stopped. For a cached sequence last_value includes values reserved by their sessions.
    sequence = pg.execute(
        """
        SELECT n.nspname, c.relname, s.seqincrement, s.seqcycle, s.seqmax
        FROM pg_sequence s JOIN pg_class c ON c.oid=s.seqrelid JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE c.oid=pg_get_serial_sequence(%s,%s)::regclass
    """,
        (f"system.{table}", column),
    ).fetchone()
    if sequence is None or sequence[2:] != (1, False, MAX_BIGINT):
        raise ValueError(
            f"expected a non-cycling BIGINT identity with increment 1 on system.{table}.{column}"
        )
    schema, name = sequence[:2]
    last, called = pg.execute(
        sql.SQL("SELECT last_value,is_called FROM {}.{}").format(sql.Identifier(schema), sql.Identifier(name))
    ).fetchone()
    next_value = last + int(called)
    smallest, largest = pg.execute(
        sql.SQL("SELECT MIN({0}),MAX({0}) FROM system.{1}").format(
            sql.Identifier(column), sql.Identifier(table)
        )
    ).fetchone()
    if not 1 <= next_value <= MAX_BIGINT or (
        largest is not None and not 1 <= smallest <= largest < next_value
    ):
        raise ValueError(
            f"unsupported next identity {next_value} for system.{table}.{column} (row range {smallest}..{largest})"
        )
    return next_value


def source_batches(pg, schema: str, table: str, fields) -> Iterator[list[tuple]]:
    # Read JSON as database text. In particular episode_app_events.payload
    # participates byte-for-byte (after Go compaction) in existing input_hash.
    exprs = [
        sql.Identifier(name) + (sql.SQL("::text") if kind in {"json", "jsonb", "vector"} else sql.SQL(""))
        for name, kind in fields
    ]
    with pg.cursor(name="alertflow_copy") as stream:
        stream.execute(
            sql.SQL("SELECT {} FROM {}.{}").format(
                sql.SQL(",").join(exprs), sql.Identifier(schema), sql.Identifier(table)
            )
        )
        while rows := stream.fetchmany(BATCH_SIZE):
            yield rows


async def copy_table(pg, cur, schema: str, table: str, fields) -> int:
    names = [name for name, _ in fields]
    checkpoint = table in CHECKPOINTS
    output = [*names, "checkpoint_ns_hash"] if checkpoint else names
    dest = f"{identifier(SCHEMAS[schema])}.{identifier(table)}"
    insert = (
        f"INSERT INTO {dest} ({','.join(map(identifier, output))}) VALUES ({','.join(['%s'] * len(output))})"
    )
    copied = 0
    for batch in source_batches(pg, schema, table, fields):
        rows = [tuple(map(db_value, row)) for row in batch]
        if checkpoint:
            ns = names.index("checkpoint_ns")
            # The pinned MySQL saver uses UNHEX(MD5(checkpoint_ns)) in its PK.
            rows = [(*row, hashlib.md5(row[ns].encode(), usedforsecurity=False).digest()) for row in rows]
        await cur.executemany(insert, rows)
        copied += len(rows)
    await cur.execute(f"SELECT COUNT(*) FROM {dest}")
    if (await cur.fetchone())[0] != copied:
        raise ValueError(f"row count mismatch in {dest}")
    return copied


async def copy_fault(cur, vectors: FaultVectors, row: dict):
    doc = row["fd_id"]
    report = json.loads(row["diagnosis_report"])
    index = json.loads(row["search_index"])
    digest = fault_content_hash(row["investigation_content"], report)
    if row["embedding_model"] != "deterministic-v1":
        raise ValueError(f"unsupported embedding model on {doc}")
    model = f"deterministic-v1:{vectors.dimension}"
    rev = revision_id(doc, digest, index, row["search_text"], model)
    ready = row["index_status"] == "READY"
    await cur.execute(
        """
        INSERT INTO fault_documents (fd_id,episode_id,service_id,archived_at,index_status,created_at,updated_at)
        VALUES (%s,%s,%s,%s,%s,%s,%s)
    """,
        (
            doc,
            row["episode_id"],
            row["service_id"],
            row["archived_at"],
            "BUILDING" if ready else row["index_status"],
            row["created_at"],
            row["updated_at"],
        ),
    )
    await cur.execute(
        """
        INSERT INTO fault_document_revisions (index_revision,fd_id,content_hash,investigation_content,
            diagnosis_report,search_index,search_text,search_tokens,embedding_model,created_at)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
    """,
        (
            rev,
            doc,
            digest,
            row["investigation_content"],
            row["diagnosis_report"],
            row["search_index"],
            row["search_text"],
            lexical_text(row["search_text"]),
            model,
            row["created_at"],
        ),
    )
    if not ready:
        return

    # A worker may have crashed between writing the source document and registering it with Go.
    await cur.execute(
        """
        UPDATE alertflow_system.episode_fault_document_refs r
        JOIN alertflow_system.agent_tasks t ON t.task_id=r.task_id AND t.episode_id=r.episode_id
             AND t.task_type='ARCHIVE' AND t.execution_generation=r.execution_generation
        JOIN alertflow_system.episodes e ON e.episode_id=r.episode_id AND e.service_id=%s
        SET r.index_revision=%s WHERE r.episode_id=%s AND r.fd_id=%s AND r.content_hash=%s
    """,
        (row["service_id"], rev, row["episode_id"], doc, digest),
    )
    if not cur.rowcount:
        return
    embedding = json.loads(row["embedding"]) if row["embedding"] else []
    if len(embedding) != vectors.dimension:
        raise ValueError(f"missing or incompatible embedding on registered READY document {doc}")
    await vectors.upsert(rev, row["service_id"], embedding)
    await cur.execute(
        """
        INSERT INTO fault_index_jobs (task_id,execution_generation,fd_id,index_revision,status,updated_at)
        SELECT task_id,execution_generation,fd_id,index_revision,'INDEXED',registered_at
        FROM alertflow_system.episode_fault_document_refs WHERE index_revision=%s
    """,
        (rev,),
    )
    await cur.execute(
        "UPDATE fault_documents SET published_revision=%s,index_status='READY' WHERE fd_id=%s", (rev, doc)
    )


async def copy_faults(pg, cur, vectors: FaultVectors) -> int:
    fields = columns(pg, "cognitive", "fault_documents")
    names = [name for name, _ in fields]
    count = 0
    for batch in source_batches(pg, "cognitive", "fault_documents", fields):
        for values in batch:
            await copy_fault(cur, vectors, dict(zip(names, map(db_value, values), strict=True)))
        count += len(batch)
    # Drive this from episodes. A missing document or a FAILED/BUILDING one never enters the publication path.
    await cur.execute("""
        SELECT e.episode_id FROM alertflow_system.episodes e
        LEFT JOIN fault_documents d ON d.episode_id=e.episode_id AND d.service_id=e.service_id
              AND d.index_status='READY' AND d.published_revision IS NOT NULL
        WHERE e.status='ARCHIVED' AND d.fd_id IS NULL LIMIT 1
    """)
    if missing := await cur.fetchone():
        raise ValueError(
            f"archived episode {missing[0]} has no READY fault document with a matching archive receipt"
        )
    return count


async def migrate(pg, conn):
    await AsyncMySaver(conn).setup()
    async with conn.cursor() as cur:
        plan = [("system", name) for name in SYSTEM] + [("cognitive", name) for name in COGNITIVE]
        saver_exists = pg.execute("SELECT to_regclass('cognitive.checkpoints') IS NOT NULL").fetchone()[0]
        if saver_exists:
            plan.extend(("cognitive", name) for name in CHECKPOINTS)
        # A committed migration cannot be accidentally run again over live data.
        extra = ("fault_documents", "fault_document_revisions", "fault_index_jobs", *CHECKPOINTS)
        target_tables = dict.fromkeys([*plan, *(("cognitive", name) for name in extra)])
        for schema, table in target_tables:
            await cur.execute(f"SELECT 1 FROM {identifier(SCHEMAS[schema])}.{identifier(table)} LIMIT 1")
            if await cur.fetchone():
                raise ValueError(f"target table must be empty: {SCHEMAS[schema]}.{table}")
        next_values = {table: next_identity(pg, table, column) for table, column in IDENTITIES.items()}
        await cur.execute("SELECT @@auto_increment_increment, @@auto_increment_offset")
        if await cur.fetchone() != (1, 1):
            raise ValueError("MySQL AUTO_INCREMENT increment and offset must both be 1")
        # ALTER TABLE implicitly commits, so set identity starts on empty targets before the atomic data copy.
        for table, value in next_values.items():
            await cur.execute(f"ALTER TABLE alertflow_system.{identifier(table)} AUTO_INCREMENT=%s", (value,))
    async with transaction(conn), conn.cursor() as cur:
        copied = {}
        for schema, table in plan:
            fields = columns(pg, schema, table)
            if not fields:
                raise ValueError(f"missing PostgreSQL table {schema}.{table}")
            copied[f"{schema}.{table}"] = await copy_table(pg, cur, schema, table, fields)
        copied["cognitive.fault_documents"] = await copy_faults(pg, cur, FaultVectors())
        return copied


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--apply",
        action="store_true",
        required=True,
        help="copy from a stopped v5 installation into a prepared empty MySQL target",
    )
    parser.parse_args()
    with psycopg.connect(os.environ["ALERTFLOW_SOURCE_POSTGRES_URL"]) as pg:
        pg.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        pg.execute("SET LOCAL TIME ZONE 'UTC'")
        if pg.execute(
            "SELECT is_applied FROM public.goose_db_version WHERE version_id=5 ORDER BY id DESC LIMIT 1"
        ).fetchone() != (True,):
            raise ValueError("apply migrations through 00005 on the source first")
        conn = await connect()
        try:
            async with conn.cursor() as cur:
                await cur.execute("SELECT DATABASE()")
                if (await cur.fetchone())[0] != "alertflow_cognitive":
                    raise ValueError("ALERTFLOW_DATABASE_URL must select alertflow_cognitive")
            copied = await migrate(pg, conn)
        finally:
            await conn.ensure_closed()
    print(json.dumps(copied, indent=2, sort_keys=True))


if __name__ == "__main__":
    asyncio.run(main())
