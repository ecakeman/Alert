import asyncio
import os
import sys
import uuid

import pytest

from alertflow_agent.fault_vectors import FaultVectors
from alertflow_agent.fd import _lexical, _vector_leg, existing_job, lexical_text, save_fault_document, search_faults
from alertflow_agent.receipts import accept_task, mark_finished, mark_running
from alertflow_agent.schemas import FaultSearchIndex
from alertflow_agent.textutil import embed


def identifier():
    return str(uuid.uuid4())


async def stage(db, episode, service, task, text, generation=1, vectors=None):
    return await save_fault_document(db, episode, service, text, {'summary': text},
                                     FaultSearchIndex(summary=text, symptoms=[text]), task_id=task,
                                     generation=generation, vectors=vectors)


async def publish_fixture(db, job):
    # This represents the Go-owned publication decision. The Go suite exercises receipt and generation checks.
    async with db.cursor() as cur:
        await cur.execute("UPDATE fault_documents SET index_status='READY',published_revision=%s WHERE fd_id=%s",
                          (job.index_revision, job.fd_id))


async def test_archive_replay_after_unacknowledged_chroma_write(db):
    class LostAcknowledgement(FaultVectors):
        async def upsert(self, revision, service, embedding):
            await super().upsert(revision, service, embedding)
            raise TimeoutError('lost reply')

    episode, service, task = (identifier() for _ in range(3))
    with pytest.raises(TimeoutError):
        await stage(db, episode, service, task, 'pool exhausted', vectors=LostAcknowledgement())
    pending = await existing_job(db, task, 1)
    assert pending.status == 'PENDING'
    assert not await search_faults(db, service, 'pool exhausted')
    retried = await stage(db, episode, service, task, 'changed model output')
    assert retried.status == 'INDEXED'
    assert retried.index_revision == pending.index_revision and retried.content_hash == pending.content_hash
    # The SQL ack survived a Chroma restore. Replaying with a different runtime default uses the stored model.
    collection = await FaultVectors().collection()
    await collection.delete(ids=[retried.index_revision])
    await stage(db, episode, service, task, 'changed again', vectors=FaultVectors(dimension=1024))
    assert (await collection.get(ids=[retried.index_revision]))['ids'] == [retried.index_revision]
    async with db.cursor() as cur:
        await cur.execute('SELECT COUNT(*) FROM fault_document_revisions WHERE fd_id=%s', (retried.fd_id,))
        assert (await cur.fetchone())[0] == 1
    newer = await stage(db, episode, service, task, 'disk full', generation=2)
    await publish_fixture(db, newer)
    await stage(db, episode, service, task, 'old generation returning')
    result = await search_faults(db, service, 'pool exhausted')
    assert [row['summary'] for row in result] == ['disk full']


async def test_rebuild_command_restores_only_published_revisions(db):
    episode, service, task = (identifier() for _ in range(3))
    old = await stage(db, episode, service, task, 'retired')
    new = await stage(db, episode, service, task, '连接池故障', generation=2)
    await publish_fixture(db, new)
    vectors = FaultVectors()
    collection = await vectors.collection()
    await collection.delete(ids=[old.index_revision, new.index_revision])
    assert not (await collection.get(ids=[old.index_revision, new.index_revision]))['ids']
    # New process and a separate MySQL connection, using the same entry point as the recovery runbook.
    cmd = await asyncio.create_subprocess_exec(sys.executable, '-m', 'alertflow_agent.rebuild_fault_index',
                                               '--batch-size', '1', stdout=asyncio.subprocess.PIPE,
                                               stderr=asyncio.subprocess.PIPE, env=os.environ.copy())
    out, err = await cmd.communicate()
    assert cmd.returncode == 0, err.decode()
    assert b'Rebuilt 1 published' in out
    assert (await collection.get(ids=[old.index_revision, new.index_revision]))['ids'] == [new.index_revision]
    assert await _vector_leg(db, vectors, service, True, embed('连接池故障')) == [new.index_revision]


async def test_lexical_and_vector_candidates_keep_scopes_and_visibility(db):
    service, other = identifier(), identifier()
    fixtures = [('pool exhausted', service), ('disk saturation', service), ('pool timeout', other),
                ('pool exhausted', other), ('连接池超时', service)]
    jobs = [await stage(db, identifier(), svc, identifier(), text) for text, svc in fixtures]
    for pos in (0, 1, 2, 4):
        await publish_fixture(db, jobs[pos])
    english = ' '.join('+' + term for term in lexical_text('pool exhausted').split())
    assert await _lexical(db, service, True, english) == [jobs[0].index_revision]
    assert await _lexical(db, service, False, english) == []
    assert await _lexical(db, service, True, '+' + lexical_text('池')) == [jobs[4].index_revision]
    ranking = [row['fd_id'] for row in await search_faults(db, service, 'pool exhausted')]
    assert ranking[:2] == [jobs[0].fd_id, jobs[2].fd_id]
    assert jobs[3].fd_id not in ranking


async def test_unresponsive_chroma_preserves_keyword_search_and_pending_archive(db, monkeypatch):
    service = identifier()
    live = await stage(db, identifier(), service, identifier(), '连接池超时')
    await publish_fixture(db, live)
    monkeypatch.setenv('CHROMA_HTTP_TIMEOUT_SECONDS', '0.2')

    # Accept the HTTP connection and never send a reply. Cancellation closes the client socket.
    async def unresponsive(reader, writer):
        try:
            await reader.read()
        finally:
            writer.close()
            await writer.wait_closed()

    async with await asyncio.start_server(unresponsive, '127.0.0.1', 0) as server:
        port = server.sockets[0].getsockname()[1]
        vectors = FaultVectors(f'http://127.0.0.1:{port}')
        async with asyncio.timeout(5):
            hits = await search_faults(db, service, '连接池', vectors=vectors)
            assert [hit['fd_id'] for hit in hits] == [live.fd_id]
            task = identifier()
            with pytest.raises(TimeoutError):
                await stage(db, identifier(), service, task, 'disk full', vectors=vectors)
            assert (await existing_job(db, task, 1)).status == 'PENDING'


async def test_stale_worker_cannot_finish_a_new_generation(db):
    task = {'task_id': identifier(), 'episode_id': identifier(), 'task_type': 'DIAGNOSIS', 'execution_generation': 1}
    assert (await accept_task(db, task))['accepted']
    assert await mark_running(db, task['task_id'], 1)
    assert (await accept_task(db, {**task, 'execution_generation': 2}))['accepted']
    await mark_finished(db, task['task_id'], 1, 'FAILED', {'error': 'stale'}, 'SENT')
    assert not await mark_running(db, task['task_id'], 1)
    async with db.cursor() as cur:
        await cur.execute('SELECT execution_generation,status,result_json FROM agent_task_receipts WHERE task_id=%s',
                          (task['task_id'],))
        assert await cur.fetchone() == (2, 'ACCEPTED', None)
