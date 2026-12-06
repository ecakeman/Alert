import asyncio
import json
import os
import sys
import uuid
from pathlib import Path

import pytest
from langgraph.checkpoint.mysql.asyncmy import AsyncMySaver

from alertflow_agent.artifacts import read_artifact
from alertflow_agent.db import connect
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


if __name__ == '__main__':
    asyncio.run(interrupted_execution(json.loads(sys.argv[1]), Path(sys.argv[2])))
