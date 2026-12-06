"""Copy a quiesced Knowledge PostgreSQL snapshot into empty MySQL tables.

Run with the migrate image. Configure the original EMBED_MODEL and EMBED_DIM.
The source is read-only. Source vectors are copied directly into Chroma.
"""
import argparse
import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

from sqlalchemy import text

from app import chroma_store
from app.config import settings
from app.db import engine, init_knowledge_db


TABLES = {
    'knowledge_space': 'id name',
    'document': 'id space_id title current_version_id created_at',
    'document_version': 'id document_id version checksum storage_path status',
    'doc_chunk': 'id doc_id document_version_id parent_id is_parent content section_path page token_count created_at',
    'ingestion_job': 'id document_version_id status attempts lease_owner lease_until fencing_token last_error next_retry_at',
    'knowledge_invocation': 'caller_id invocation_id request_hash status result_json safe_message lease_owner lease_until attempts fencing_token',
    'llm_call': 'id ts session_id message_id node model prompt_id prompt_pack input_tokens output_tokens latency_ms status error_snippet',
}

AUTO_ID_TABLES = ('document', 'document_version', 'doc_chunk', 'ingestion_job', 'llm_call')
MAX_BIGINT = 2**63 - 1


def source_identities(pg):
    """Read each owned sequence without advancing it. Source writers must be stopped."""
    from psycopg import sql

    plan = {}
    for table in AUTO_ID_TABLES:
        seq = pg.execute('''SELECT n.nspname, c.relname, s.seqincrement, s.seqmin, s.seqmax, s.seqcycle,
                s.seqtypid='bigint'::regtype AND a.atttypid='bigint'::regtype AS bigint_id,
                EXISTS (SELECT 1 FROM pg_index i WHERE i.indrelid=a.attrelid AND i.indisprimary AND i.indisvalid
                        AND i.indnkeyatts=1 AND i.indkey[0]=a.attnum) AS id_primary_key,
                a.attidentity IN ('a','d') OR pg_get_expr(d.adbin,d.adrelid) =
                    format('nextval(%%L::regclass)', c.oid::regclass::text) AS default_matches
            FROM pg_sequence s JOIN pg_class c ON c.oid=s.seqrelid JOIN pg_namespace n ON n.oid=c.relnamespace
            JOIN pg_attribute a ON a.attrelid=%s::regclass AND a.attname='id' AND NOT a.attisdropped
            LEFT JOIN pg_attrdef d ON d.adrelid=a.attrelid AND d.adnum=a.attnum
            WHERE c.oid=pg_get_serial_sequence(%s,'id')::regclass''', (f'public.{table}', f'public.{table}')).fetchone()
        if (seq is None or not seq['id_primary_key'] or not seq['bigint_id'] or not seq['default_matches'] or seq['seqincrement'] != 1
                or seq['seqmin'] != 1 or seq['seqmax'] != MAX_BIGINT or seq['seqcycle']):
            raise ValueError(f'unsupported identity for public.{table}.id (requires a non-cycling BIGINT sequence on the primary key)')
        sequence = sql.Identifier(seq['nspname'], seq['relname'])
        state = pg.execute(sql.SQL('SELECT last_value, is_called FROM {}').format(sequence)).fetchone()
        bounds = pg.execute(sql.SQL('SELECT MIN(id) AS lo, MAX(id) AS hi FROM {}')
                            .format(sql.Identifier('public', table))).fetchone()
        if bounds['lo'] is not None and bounds['lo'] < 1:
            raise ValueError(f'unsupported nonpositive source ID in public.{table}')
        # For CACHE > 1, last_value also covers numbers allocated to the quiesced sessions.
        pg_next = state['last_value'] + int(state['is_called'])
        target_next = max(pg_next, (bounds['hi'] or 0) + 1)
        if not 1 <= target_next <= MAX_BIGINT:
            raise ValueError(f'exhausted BIGINT identity in public.{table}')
        plan[table] = {'pg_next': pg_next, 'max_id': bounds['hi'], 'mysql_next': target_next}
    return plan


def prepare_target(conn, identities):
    for table in (*TABLES, 'system_config', 'knowledge_embedding_outbox'):
        if conn.execute(text(f'SELECT 1 FROM `{table}` LIMIT 1')).first():
            raise ValueError(f'destination {table} is not empty')
    increments = conn.execute(text('''SELECT @@session.auto_increment_increment, @@session.auto_increment_offset,
                                             @@global.auto_increment_increment, @@global.auto_increment_offset''')).one()
    if tuple(increments) != (1, 1, 1, 1):
        raise ValueError('MySQL AUTO_INCREMENT increment and offset must both be 1')
    for table in AUTO_ID_TABLES:
        column = conn.execute(text('''SELECT column_type, extra, column_key FROM information_schema.columns
            WHERE table_schema=DATABASE() AND table_name=:table AND column_name='id' '''), {'table': table}).one_or_none()
        if column is None or tuple(column) != ('bigint', 'auto_increment', 'PRI'):
            raise ValueError(f'destination {table}.id requires a signed BIGINT AUTO_INCREMENT primary key')
    # MySQL ALTER TABLE commits implicitly. Finish all DDL on empty tables before the business transaction.
    for table in AUTO_ID_TABLES:
        conn.execute(text(f'ALTER TABLE `{table}` AUTO_INCREMENT=:next'), {'next': identities[table]['mysql_next']})


def copy_table(pg, target, table, columns, index):
    fields = columns.split()
    select = ','.join(f'"{field}"' for field in fields)
    dest = list(fields)
    if table == 'doc_chunk':
        select += ',embedding::text AS old_vector, row_number() OVER (PARTITION BY document_version_id ORDER BY id)-1 AS ordinal_index'
        dest.extend(['ordinal_index', 'embedding_collection'])
    insert = text(f'INSERT INTO `{table}` ({",".join(f"`{key}`" for key in dest)}) '
                  f'VALUES ({",".join(":"+key for key in dest)})')
    counts = 0
    with pg.cursor(name='knowledge_copy', row_factory=pg.row_factory) as cur:
        if table == 'doc_chunk':
            select += ',(SELECT d.space_id FROM public.document d WHERE d.id=doc_chunk.doc_id) AS space_id'
        cur.execute(f'SELECT {select} FROM public."{table}"')
        while rows := cur.fetchmany(128):
            batches = {}
            for row in rows:
                for key, value in row.items():
                    if isinstance(value, datetime) and value.tzinfo is not None:
                        row[key] = value.astimezone(timezone.utc).replace(tzinfo=None)
                if table == 'knowledge_invocation' and row['result_json'] is not None:
                    row['result_json'] = json.dumps(row['result_json'], ensure_ascii=False)
                if table == 'doc_chunk':
                    space = row.pop('space_id')
                    raw = row.pop('old_vector')
                    row['embedding_collection'] = None
                    if raw is not None and not row['is_parent']:
                        vector = json.loads(raw)
                        if len(vector) != settings.embed_dim:
                            raise ValueError(f'chunk {row["id"]} dimension differs from EMBED_DIM')
                        row['embedding_collection'] = index
                        batches.setdefault((row['doc_id'], row['document_version_id'], space), []).append((row['id'], vector))
            target.execute(insert, rows)
            for (doc, version, space), children in batches.items():
                chroma_store.write_children(doc, version, space, children, index=index)
            counts += len(rows)
    return counts


def inspect_snapshot(pg, tables, files_root):
    counts = {table: pg.execute(f'SELECT count(*) AS n FROM public."{table}"').fetchone()['n'] for table in tables}
    checks = {
        'invalid current document version': '''SELECT 1 FROM public.document d LEFT JOIN public.document_version v
            ON v.id=d.current_version_id AND v.document_id=d.id WHERE d.current_version_id IS NOT NULL
            AND (v.id IS NULL OR v.status<>'READY') LIMIT 1''',
        'orphan or unversioned chunk (use the standalone Knowledge database)': '''SELECT 1 FROM public.doc_chunk c
            LEFT JOIN public.document_version v ON v.id=c.document_version_id AND v.document_id=c.doc_id
            WHERE v.id IS NULL LIMIT 1''',
        'invalid chunk parent': '''SELECT 1 FROM public.doc_chunk c LEFT JOIN public.doc_chunk p
            ON p.id=c.parent_id AND p.is_parent AND p.document_version_id=c.document_version_id AND p.doc_id=c.doc_id
            WHERE c.parent_id IS NOT NULL AND p.id IS NULL LIMIT 1''',
        'invalid knowledge space': '''SELECT 1 FROM public.document d LEFT JOIN public.knowledge_space s
            ON s.id=d.space_id WHERE s.id IS NULL LIMIT 1''',
        'knowledge space ID exceeds 255 characters': 'SELECT 1 FROM public.knowledge_space WHERE length(id)>255 LIMIT 1',
        'receipt key exceeds destination limit': '''SELECT 1 FROM public.knowledge_invocation
            WHERE length(caller_id)>128 OR length(invocation_id)>512 LIMIT 1''',
    }
    for description, query in checks.items():
        if pg.execute(query).fetchone():
            raise ValueError(f'source snapshot: {description}')
    vectors = pg.execute('''SELECT count(*) AS n, min(vector_dims(embedding)) AS minimum,
                            max(vector_dims(embedding)) AS maximum FROM public.doc_chunk
                            WHERE NOT is_parent AND embedding IS NOT NULL''').fetchone()
    counts['child_vectors'] = vectors['n']
    if vectors['n'] and (vectors['minimum'] != settings.embed_dim or vectors['maximum'] != settings.embed_dim):
        raise ValueError('source vector dimension differs from EMBED_DIM')
    root = Path(files_root).resolve() if files_root is not None else None
    with pg.cursor(name='knowledge_files') as cur:
        cur.execute('SELECT id, storage_path, checksum FROM public.document_version')
        for row in cur:
            path = PurePosixPath(row['storage_path'])
            if not path.parts or path.is_absolute() or '..' in path.parts or '\\' in row['storage_path']:
                raise ValueError(f'invalid upload path for version {row["id"]}')
            if root is not None:
                source = (root / path).resolve()
                if not source.is_relative_to(root) or not source.is_file():
                    raise ValueError(f'missing upload for version {row["id"]}')
                with source.open('rb') as handle:
                    if hashlib.file_digest(handle, 'sha256').hexdigest() != row['checksum']:
                        raise ValueError(f'upload checksum differs for version {row["id"]}')
    return counts


def migrate(apply: bool, files_root=None):
    import psycopg
    from psycopg.rows import dict_row

    with psycopg.connect(os.environ['KNOWLEDGE_SOURCE_POSTGRES_URL'], row_factory=dict_row) as pg:
        pg.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
        tables = dict(TABLES)
        model = settings.embed_model
        if pg.execute("SELECT to_regclass('public.system_config') AS name").fetchone()['name']:
            tables['system_config'] = 'key value updated_at'
            override = pg.execute("SELECT value FROM public.system_config WHERE key='embed.model'").fetchone()
            if override and override['value']:
                model = override['value']
        counts = inspect_snapshot(pg, tables, files_root)
        identities = source_identities(pg)
        counts['identities'] = identities
        if not apply:
            return counts
        init_knowledge_db()
        index = chroma_store.collection_name(model=model)
        with engine.begin() as conn:
            prepare_target(conn, identities)
        with engine.begin() as conn:
            if counts['child_vectors'] and chroma_store.collection(index).count():
                raise ValueError('destination Chroma collection is not empty; select a fresh KNOWLEDGE_CHROMA_PREFIX')
            for table, columns in tables.items():
                if copy_table(pg, conn, table, columns, index) != counts[table]:
                    raise RuntimeError(f'row count mismatch in {table}')
            if counts['child_vectors'] and chroma_store.collection(index).count() != counts['child_vectors']:
                raise RuntimeError('destination Chroma vector count differs from source')
            conn.execute(text("UPDATE ingestion_job SET chunks_prepared=TRUE WHERE status='READY'"))
            conn.execute(text('UPDATE knowledge_index_state SET epoch=epoch+1 WHERE id=1'))
    return counts


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true', help='write into an empty MySQL database and dedicated Chroma collection')
    parser.add_argument('--files-root', type=Path, help='verify every referenced upload against its stored SHA-256')
    args = parser.parse_args()
    print(json.dumps(migrate(args.apply, args.files_root), ensure_ascii=False))
