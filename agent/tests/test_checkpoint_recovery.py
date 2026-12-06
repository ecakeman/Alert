import asyncio
import json
import os
import sys
import uuid
from pathlib import Path
from contextlib import AsyncExitStack
from importlib.metadata import version

import pytest
from langgraph.checkpoint.base import empty_checkpoint
from langgraph.checkpoint.mysql.asyncmy import AsyncMySaver

from alertflow_agent.artifacts import read_artifact
from alertflow_agent.db import connect
from alertflow_agent.runtime import AgentRuntime
from alertflow_agent.workflow import ScriptedModel, run_diagnosis


class TracingGateway:
    def __init__(self, db, events: Path, *, stop_at_search=False):
        self.db = db
        self.events = events
        self.stop_at_search = stop_at_search

    async def query_timeline(self, state, parsed):
        with self.events.open('a') as file:
            print(state['task_id'], state['execution_generation'], file=file)
        return []

    async def search_faults(self, state, query):
        if self.stop_at_search:
            os._exit(73)  # Simulate abrupt process loss with an open saver and a completed timeline node.
        return []

    async def register_artifact(self, state, kind, version, content_type, content_hash):
        pass


async def interrupted_execution(task, events):
    business = await connect()
    checkpoints = await connect()
    await run_diagnosis(ScriptedModel(), TracingGateway(business, events, stop_at_search=True), task,
                        AsyncMySaver(checkpoints))


@pytest.mark.parametrize('change', ['resume', 'next_generation', 'next_task'])
async def test_diagnosis_recovers_from_process_exit(db, tmp_path, change):
    episode_id = str(uuid.uuid4())
    task = {'task_id': str(uuid.uuid4()), 'episode_id': episode_id, 'task_type': 'DIAGNOSIS',
            'execution_generation': 1, 'thread_id': f'diagnosis:{episode_id}', 'service_name': 'orders',
            'input_version_from': 1, 'input_version_to': 1}
    events = tmp_path / 'timeline-requests.txt'
    checkpoints = await connect()
    try:
        saver = AsyncMySaver(checkpoints)
        await saver.setup()
        child = await asyncio.create_subprocess_exec(sys.executable, __file__, json.dumps(task), str(events),
                                                     stderr=asyncio.subprocess.PIPE)
        _, error = await child.communicate()
        assert child.returncode == 73, error.decode()
        records = [f"{task['task_id']} 1"]
        assert events.read_text().splitlines() == records
        if change == 'next_generation':
            task['execution_generation'] += 1
        elif change == 'next_task':
            task['task_id'] = str(uuid.uuid4())
        if change != 'resume':
            records.append(f"{task['task_id']} {task['execution_generation']}")

        result = await run_diagnosis(ScriptedModel(), TracingGateway(db, events), task, saver)
        report = await read_artifact(db, episode_id, 'DIAGNOSIS_REPORT')
        assert result['current_stage'] == 'done'
        assert report['updated_by_task_id'] == task['task_id']
        assert report['execution_generation'] == task['execution_generation']
        assert events.read_text().splitlines() == records
    finally:
        checkpoints.close()


async def test_parallel_thread_checkpoint_and_pending_writes_survive_pool_restart(db):
    assert version('langgraph') == '1.2.19'
    assert version('langgraph-checkpoint-mysql') == '3.0.0'
    dsn = os.environ['ALERTFLOW_DATABASE_URL']
    runtime = AgentRuntime(dsn, '127.0.0.1:1', max_concurrent=2)
    await runtime.start(serve_grpc=False, start_recovery=False)
    tasks = [str(uuid.uuid4()) for _ in range(2)]
    gate = asyncio.Barrier(2)

    async def write_checkpoint(task_id):
        config = {'configurable': {'thread_id': f'test:{task_id}', 'checkpoint_ns': 'diagnosis'}}
        checkpoint = empty_checkpoint()
        checkpoint['channel_values'] = {'report': {'task': task_id, 'score': 0.25}}
        checkpoint['channel_versions'] = {'report': '1'}
        saver = runtime.checkpointer
        first = await saver.aput(config, checkpoint, {'source': 'input', 'step': 0, 'parents': {}}, {'report': '1'})
        await asyncio.wait_for(gate.wait(), timeout=5)
        child = empty_checkpoint()
        child['channel_values'] = {'report': {'task': task_id, 'score': 1.75}}
        child['channel_versions'] = {'report': '2'}
        last = await saver.aput(first, child, {'source': 'loop', 'step': 1, 'parents': {}}, {'report': '2'})
        await saver.aput_writes(last, [('pending', {'task': task_id, 'data': b'\x00\xfe'})], task_id, 'diag/search')
        return first, last

    try:
        configs = await asyncio.gather(*(write_checkpoint(task_id) for task_id in tasks))
        # Hold every business connection. Probe times out, then works again with the same runtime.
        async with AsyncExitStack() as stack:
            for _ in range(runtime.pool.maxsize):
                await stack.enter_async_context(runtime.pool.acquire())
            async with asyncio.timeout(4):
                assert await runtime.readiness(True) == (False, 'database unavailable')
        assert await runtime.readiness(True) == (True, '')

        async def connection_ids(pool):
            ids = []
            async with AsyncExitStack() as stack:
                for _ in range(pool.maxsize):
                    conn = await stack.enter_async_context(pool.acquire())
                    async with conn.cursor() as cur:
                        await cur.execute('SELECT CONNECTION_ID()')
                        ids.append((await cur.fetchone())[0])
            assert pool.freesize == pool.size == pool.maxsize
            return ids

        ids = await connection_ids(runtime.pool) + await connection_ids(runtime.checkpoint_pool)
    finally:
        await runtime.shutdown(timeout=1)
    assert runtime.pool.size == runtime.checkpoint_pool.size == 0
    async with db.cursor() as cur:
        await cur.execute('SELECT COUNT(*) FROM information_schema.processlist WHERE id IN (%s,%s,%s,%s,%s,%s,%s,%s)', ids)
        assert await cur.fetchone() == (0,)

    restarted = AgentRuntime(dsn, '127.0.0.1:1', max_concurrent=2)
    await restarted.start(serve_grpc=False, start_recovery=False)
    try:
        for task_id, (first, last) in zip(tasks, configs, strict=True):
            item = await restarted.checkpointer.aget_tuple(last)
            assert item.checkpoint['channel_values']['report'] == {'task': task_id, 'score': 1.75}
            assert item.parent_config == first and item.pending_writes == [(task_id, 'pending', {'task': task_id, 'data': b'\x00\xfe'})]
            past = await restarted.checkpointer.aget_tuple(first)
            assert past.checkpoint['channel_values']['report']['score'] == 0.25
            async with db.cursor() as cur:
                await cur.execute('SELECT task_path FROM checkpoint_writes WHERE thread_id=%s', (f'test:{task_id}',))
                assert await cur.fetchone() == ('diag/search',)
    finally:
        await restarted.shutdown(timeout=1)


if __name__ == '__main__':
    asyncio.run(interrupted_execution(json.loads(sys.argv[1]), Path(sys.argv[2])))
