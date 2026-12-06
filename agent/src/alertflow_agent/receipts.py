import hashlib
import json

from alertflow_agent.db import read_json, transaction


def thread_id_of(task: dict) -> str:
    kind = "diagnosis" if task["task_type"] == "DIAGNOSIS" else "archive"
    return f"{kind}:{task['episode_id']}"


async def accept_task(conn, task: dict) -> dict:
    thread = thread_id_of(task)
    incoming = task["execution_generation"]
    async with transaction(conn), conn.cursor() as cur:
        # asyncmy's default affected-row mode returns 0 for a duplicate no-op and 1 for an insert.
        await cur.execute("""
            INSERT INTO agent_task_receipts
              (task_id,episode_id,task_type,execution_generation,thread_id,status,input_version_from,
               input_version_to,final_input_version,accepted_at,callback_state,updated_at)
            VALUES (%s,%s,%s,%s,%s,'ACCEPTED',%s,%s,%s,UTC_TIMESTAMP(6),'NOT_SENT',UTC_TIMESTAMP(6))
            ON DUPLICATE KEY UPDATE task_id=agent_task_receipts.task_id
        """, (task['task_id'], task['episode_id'], task['task_type'], incoming, thread,
              task.get('input_version_from'), task.get('input_version_to'), task.get('final_input_version')))
        if cur.rowcount == 1:
            return {"accepted": True, "duplicate": False, "status": "ACCEPTED", "thread_id": thread}
        await cur.execute("SELECT execution_generation,status,thread_id FROM agent_task_receipts WHERE task_id=%s FOR UPDATE",
                          (task['task_id'],))
        generation, status, existing_thread = await cur.fetchone()
        if existing_thread != thread or incoming < generation:
            message = "stale generation" if incoming < generation else "task identity conflict"
            return {"accepted": False, "duplicate": True, "status": status, "thread_id": existing_thread, "message": message}
        if incoming == generation:
            return {"accepted": True, "duplicate": True, "status": status, "thread_id": existing_thread}
        await cur.execute("""
            UPDATE agent_task_receipts SET execution_generation=%s,status='ACCEPTED',callback_state='NOT_SENT',
                updated_at=UTC_TIMESTAMP(6),started_at=NULL,completed_at=NULL,result_json=NULL,
                input_version_from=%s,input_version_to=%s,final_input_version=%s WHERE task_id=%s
        """, (incoming, task.get('input_version_from'), task.get('input_version_to'),
              task.get('final_input_version'), task['task_id']))
    return {"accepted": True, "duplicate": False, "status": "ACCEPTED", "thread_id": thread}


async def mark_running(conn, task_id: str, generation: int) -> bool:
    async with conn.cursor() as cur:
        await cur.execute("""
            UPDATE agent_task_receipts SET status='RUNNING',started_at=COALESCE(started_at,UTC_TIMESTAMP(6)),
              updated_at=UTC_TIMESTAMP(6) WHERE task_id=%s AND execution_generation=%s AND status IN ('ACCEPTED','RUNNING')
        """, (task_id, generation))
        return cur.rowcount == 1


async def pending_completion(conn, task_id: str, generation: int) -> dict | None:
    async with conn.cursor() as cur:
        await cur.execute("""
            SELECT result_json FROM agent_task_receipts WHERE task_id=%s AND execution_generation=%s
                AND status='RUNNING' AND callback_state='SENT'
        """, (task_id, generation))
        row = await cur.fetchone()
        return read_json(row[0]) if row else None


async def prepare_completion(conn, task_id: str, generation: int, result: dict) -> bool:
    # The RUNNING receipt stays recoverable until Go acknowledges this exact outcome.
    async with conn.cursor() as cur:
        await cur.execute("""
            UPDATE agent_task_receipts SET result_json=%s,callback_state='SENT',updated_at=UTC_TIMESTAMP(6)
            WHERE task_id=%s AND execution_generation=%s AND status='RUNNING' AND callback_state='NOT_SENT'
        """, (json.dumps(result, ensure_ascii=False), task_id, generation))
        return cur.rowcount == 1


async def mark_finished(conn, task_id: str, generation: int, status: str, result: dict, callback_state: str):
    async with conn.cursor() as cur:
        await cur.execute("""
            UPDATE agent_task_receipts SET status=%s,completed_at=UTC_TIMESTAMP(6),result_json=%s,
                callback_state=%s,updated_at=UTC_TIMESTAMP(6) WHERE task_id=%s AND execution_generation=%s
        """, (status, json.dumps(result, ensure_ascii=False), callback_state, task_id, generation))


async def unfinished(conn) -> list[dict]:
    async with conn.cursor() as cur:
        await cur.execute("""
            SELECT task_id, episode_id, task_type, execution_generation, thread_id, input_version_from,
                input_version_to, final_input_version, status FROM agent_task_receipts
            WHERE status IN ('ACCEPTED','RUNNING') ORDER BY accepted_at,task_id
        """)
        cols = [column[0] for column in cur.description]
        return [dict(zip(cols,row,strict=True)) for row in await cur.fetchall()]


async def advisory_lock(conn, thread_id: str) -> str:
    # GET_LOCK belongs to this physical connection and survives COMMIT.
    key = hashlib.sha256(f"alertflow:{thread_id}".encode()).hexdigest()
    async with conn.cursor() as cur:
        await cur.execute("SELECT GET_LOCK(%s,-1)", (key,))
        if (await cur.fetchone())[0] != 1:
            raise RuntimeError("could not acquire Agent thread lock")
    return key


async def advisory_unlock(conn, key: str):
    async with conn.cursor() as cur:
        await cur.execute("SELECT RELEASE_LOCK(%s)", (key,))
        await cur.fetchone()
