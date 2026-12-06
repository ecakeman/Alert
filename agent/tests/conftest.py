import os

import pytest

from alertflow_agent.db import connect


@pytest.fixture
async def db(monkeypatch):
    # These are disposable integration-test services, independent of the runtime's production DSN.
    test_url = os.environ.get('ALERTFLOW_TEST_DATABASE_URL', 'mysql://alertflow:alertflow@127.0.0.1:53306/alertflow_cognitive')
    monkeypatch.setenv('ALERTFLOW_DATABASE_URL', test_url)
    monkeypatch.setenv('CHROMA_URL', os.environ.get('ALERTFLOW_TEST_CHROMA_URL', 'http://127.0.0.1:58000'))
    conn = await connect(test_url)
    try:
        async with conn.cursor() as cur:
            for table in ('fault_index_jobs', 'fault_document_revisions', 'fault_documents', 'episode_artifacts', 'agent_task_receipts'):
                await cur.execute(f'DELETE FROM {table}')
        yield conn
    finally:
        conn.close()


@pytest.fixture
async def clean(db):
    yield
