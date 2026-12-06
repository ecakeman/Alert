"""Serialize concurrent A2A deliveries on the MySQL receipt key."""
import json
import uuid

from sqlalchemy import text

from app.db import engine


def claim(caller, invocation_id, digest, lease_seconds):
    owner = str(uuid.uuid4())
    args = {'caller': caller, 'id': invocation_id, 'hash': digest, 'owner': owner, 'lease': lease_seconds}
    with engine.begin() as conn:
        conn.execute(text('''INSERT INTO knowledge_invocation
            (caller_id,invocation_id,request_hash,status,lease_owner,lease_until,attempts,fencing_token)
            VALUES (:caller,:id,:hash,'RUNNING',:owner,TIMESTAMPADD(SECOND,:lease,UTC_TIMESTAMP(6)),1,1)
            ON DUPLICATE KEY UPDATE invocation_id=knowledge_invocation.invocation_id'''), args)
        row = conn.execute(text('''SELECT request_hash,status,result_json,lease_until>UTC_TIMESTAMP(6) AS valid,
                lease_owner,fencing_token FROM knowledge_invocation WHERE caller_id=:caller AND invocation_id=:id
                FOR UPDATE'''), args).one()
        if row.request_hash != digest:
            return 'CONFLICT', None, None, None
        if row.status == 'COMPLETED' and row.result_json is not None:
            return 'COMPLETED', None, None, json.loads(row.result_json)
        if row.lease_owner == owner:
            return 'RUN', row.fencing_token, owner, None
        if row.status == 'RUNNING' and row.valid:
            return 'IN_PROGRESS', None, None, None
        conn.execute(text('''UPDATE knowledge_invocation SET status='RUNNING',lease_owner=:owner,
            lease_until=TIMESTAMPADD(SECOND,:lease,UTC_TIMESTAMP(6)),attempts=attempts+1,fencing_token=fencing_token+1,
            result_json=NULL,safe_message=NULL WHERE caller_id=:caller AND invocation_id=:id'''), args)
        return 'RUN', row.fencing_token + 1, owner, None


def finish(caller, invocation_id, token, owner, status, result=None, message=None):
    args = {'caller': caller, 'id': invocation_id, 'token': token, 'owner': owner, 'status': status,
            'result': None if result is None else json.dumps(result, ensure_ascii=False),
            'message': message[:300] if message else None}
    with engine.begin() as conn:
        return conn.execute(text('''UPDATE knowledge_invocation SET status=:status, result_json=:result,
            safe_message=:message, lease_until=NULL WHERE caller_id=:caller AND invocation_id=:id
            AND status='RUNNING' AND fencing_token=:token AND lease_owner=:owner AND lease_until>UTC_TIMESTAMP(6)'''),
            args).rowcount == 1
