import os

import pytest

from alertflow_agent.runtime import AgentRuntime


async def _check_session(conn):
    async with conn.cursor() as cur:
        await cur.execute('SELECT CONNECTION_ID(), @@SESSION.transaction_isolation, @@SESSION.time_zone')
        connection_id, isolation, time_zone = await cur.fetchone()
    assert (isolation, time_zone) == ('READ-COMMITTED', '+00:00')
    return connection_id


async def test_standalone_connection_session(db):
    await _check_session(db)


@pytest.mark.parametrize('pool_name', ['pool', 'checkpoint_pool'])
async def test_new_runtime_pool_sessions(clean, pool_name):
    runtime = AgentRuntime(os.environ['ALERTFLOW_DATABASE_URL'], '127.0.0.1:1', max_concurrent=1)
    await runtime.start(serve_grpc=False, start_recovery=False)
    try:
        pool = getattr(runtime, pool_name)
        # Holding the first connection forces the pool to open another physical session.
        async with pool.acquire() as first, pool.acquire() as second:
            first_id = await _check_session(first)
            second_id = await _check_session(second)
            assert first_id != second_id
    finally:
        await runtime.shutdown(timeout=1)
