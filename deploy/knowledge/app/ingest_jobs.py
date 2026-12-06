"""InnoDB job ownership and publication for the upstream ingestion worker."""
from sqlalchemy import text


def discard_embeddings(conn, version_id):
    conn.execute(text('''DELETE o FROM knowledge_embedding_outbox o JOIN doc_chunk c ON c.id=o.chunk_id
                         WHERE c.document_version_id=:version'''), {'version': version_id})


def fail_expired(conn, max_attempts):
    rows = conn.execute(text('''SELECT id, document_version_id FROM ingestion_job
        WHERE attempts>=:maximum AND (status='PENDING' OR
              (status='PROCESSING' AND (lease_until IS NULL OR lease_until<UTC_TIMESTAMP(6))))
        ORDER BY id LIMIT 128 FOR UPDATE SKIP LOCKED'''), {'maximum': max_attempts}).all()
    if rows:
        conn.execute(text('''UPDATE ingestion_job SET status='FAILED', lease_until=NULL,
            last_error=COALESCE(last_error,'attempt limit reached') WHERE id=:id'''),
            [{'id': row.id} for row in rows])
    return [row.document_version_id for row in rows]


def claim(conn, owner, max_attempts):
    row = conn.execute(text('''SELECT id, document_version_id, fencing_token, attempts FROM ingestion_job
        WHERE attempts<:maximum AND (status='PENDING' OR
              (status='PROCESSING' AND (lease_until IS NULL OR lease_until<UTC_TIMESTAMP(6))))
          AND (next_retry_at IS NULL OR next_retry_at<=UTC_TIMESTAMP(6))
        ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED'''), {'maximum': max_attempts}).first()
    if row is None:
        return None
    conn.execute(text('''UPDATE ingestion_job SET status='PROCESSING', attempts=attempts+1,
        lease_owner=:owner, fencing_token=fencing_token+1, lease_until=UTC_TIMESTAMP(6)+INTERVAL 2 MINUTE
        WHERE id=:id'''), {'owner': owner, 'id': row.id})
    return row.id, row.document_version_id, row.fencing_token + 1, row.attempts + 1


def publish(conn, job_id, version_id, doc_id, owner, token):
    args = {'job': job_id, 'version': version_id, 'doc': doc_id, 'owner': owner, 'token': token}
    head = conn.execute(text('SELECT current_version_id FROM document WHERE id=:doc FOR UPDATE'), args).one()
    changed = conn.execute(text('''UPDATE ingestion_job SET status='READY', lease_until=NULL, last_error=NULL
        WHERE id=:job AND document_version_id=:version AND chunks_prepared AND status='PROCESSING'
          AND lease_owner=:owner AND fencing_token=:token AND lease_until>UTC_TIMESTAMP(6)'''), args).rowcount
    if not changed:
        return False
    version = conn.execute(text('SELECT version FROM document_version WHERE id=:version AND document_id=:doc'), args).scalar_one()
    conn.execute(text("UPDATE document_version SET status='READY' WHERE id=:version"), args)
    current = None if head.current_version_id is None else conn.execute(
        text('SELECT version FROM document_version WHERE id=:id'), {'id': head.current_version_id}).scalar_one()
    if current is None or version > current:
        conn.execute(text('UPDATE document SET current_version_id=:version WHERE id=:doc'), args)
        conn.execute(text('UPDATE knowledge_index_state SET epoch=epoch+1 WHERE id=1'))
    discard_embeddings(conn, version_id)
    return True
