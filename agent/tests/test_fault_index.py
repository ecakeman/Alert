import asyncio
import logging
import os
import sys
import uuid
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

import chromadb
import httpx
import pytest

from alertflow_agent.fault_vectors import FaultVectors
from alertflow_agent.fd import _lexical, _vector_leg, existing_job, lexical_text, save_fault_document, search_faults
from alertflow_agent.receipts import accept_task, mark_finished, mark_running
from alertflow_agent.runtime import AgentRuntime
from alertflow_agent.schemas import FaultSearchIndex
from alertflow_agent.textutil import embed


def identifier():
    return str(uuid.uuid4())


@asynccontextmanager
async def chroma_proxy():
    """Forward to the real Chroma HTTP server with controllable outage and lost-ACK boundaries."""
    mode = {'available': False, 'upserts': 0, 'lose_ack': None}
    async with httpx.AsyncClient(base_url=os.environ['CHROMA_URL'], trust_env=False) as upstream:
        async def respond(reader, writer):
            try:
                head = (await reader.readuntil(b'\r\n\r\n')).decode('latin1').split('\r\n')
                method, path, _ = head[0].split(' ')
                headers = dict((k.lower(), v.strip()) for k, v in (line.split(':', 1) for line in head[1:] if line))
                body = await reader.readexactly(int(headers.get('content-length', 0)))
                status, payload = 503, b'Chroma temporarily unavailable'
                if mode['available']:
                    resp = await upstream.request(method, path, content=body, headers={'content-type': 'application/json'})
                    status, payload = resp.status_code, resp.content
                    if path.endswith('/upsert'):
                        mode['upserts'] += 1
                        if mode['upserts'] == mode['lose_ack']:
                            return  # The real Chroma committed but the caller did not receive the response.
                writer.write(f'HTTP/1.1 {status} Response\r\nContent-Length: {len(payload)}\r\nConnection: close\r\n\r\n'.encode() + payload)
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        async with await asyncio.start_server(respond, '127.0.0.1', 0) as server:
            yield f'http://127.0.0.1:{server.sockets[0].getsockname()[1]}', mode


async def admin_client():
    url = urlsplit(os.environ['CHROMA_URL'])
    return await chromadb.AsyncHttpClient(host=url.hostname, port=url.port or (443 if url.scheme == 'https' else 80),
                                         ssl=url.scheme == 'https')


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


async def test_cold_start_and_reconnect_in_same_runtime(db, monkeypatch, caplog):
    service, episode, task = (identifier() for _ in range(3))
    live = await stage(db, identifier(), service, identifier(), 'connection pool exhausted')
    await publish_fixture(db, live)
    caplog.set_level(logging.INFO, logger='alertflow_agent')
    async with chroma_proxy() as (url, mode):
        monkeypatch.setenv('CHROMA_URL', url)
        runtime = AgentRuntime(os.environ['ALERTFLOW_DATABASE_URL'], '127.0.0.1:1', max_concurrent=1)
        await runtime.start(serve_grpc=False, start_recovery=False)
        try:
            assert await runtime.readiness(True) == (True, '')
            hits = await search_faults(db, service, 'pool exhausted', vectors=runtime.vectors)
            assert [hit['fd_id'] for hit in hits] == [live.fd_id]
            assert 'HTTP 503' in caplog.text and 'MySQL keywords' in caplog.text
            assert not await search_faults(db, service, 'querywithnolexicalmatches', vectors=runtime.vectors)
            with pytest.raises(Exception, match='Chroma temporarily unavailable'):
                await stage(db, episode, service, task, 'pending archive', vectors=runtime.vectors)
            pending = await existing_job(db, task, 1)
            assert pending.status == 'PENDING' and pending.index_revision in caplog.text
            mode['available'] = True
            hits = await search_faults(db, service, 'querywithnolexicalmatches', vectors=runtime.vectors)
            assert [hit['fd_id'] for hit in hits] == [live.fd_id] and 'search recovered' in caplog.text
            retry = await stage(db, episode, service, task, 'different content', vectors=runtime.vectors)
            assert retry.status == 'INDEXED' and retry.index_revision == pending.index_revision
            # The initialized client also handles an outage after it has already cached the collection.
            mode['available'] = False
            assert [h['fd_id'] for h in await search_faults(db, service, 'pool', vectors=runtime.vectors)] == [live.fd_id]
            mode['available'] = True
            assert [h['fd_id'] for h in await search_faults(db, service, 'unrelated', vectors=runtime.vectors)] == [live.fd_id]
        finally:
            await runtime.shutdown(timeout=1)


async def test_withdrawn_and_deleted_documents_are_hidden_even_with_vectors(db):
    service = identifier()
    withdrawn, deleted = [await stage(db, identifier(), service, identifier(), 'pool exhausted') for _ in range(2)]
    for job in (withdrawn, deleted):
        await publish_fixture(db, job)
    assert len(await search_faults(db, service, 'pool exhausted')) == 2
    async with db.cursor() as cur:
        await cur.execute("UPDATE fault_documents SET index_status='FAILED' WHERE fd_id=%s", (withdrawn.fd_id,))
        await cur.execute('DELETE FROM fault_index_jobs WHERE fd_id=%s', (deleted.fd_id,))
        await cur.execute('DELETE FROM fault_document_revisions WHERE fd_id=%s', (deleted.fd_id,))
        await cur.execute('DELETE FROM fault_documents WHERE fd_id=%s', (deleted.fd_id,))
    collection = await FaultVectors().collection()
    ids = {withdrawn.index_revision, deleted.index_revision}
    assert set((await collection.get(ids=list(ids), include=[]))['ids']) == ids
    assert await search_faults(db, service, 'pool exhausted') == []


async def test_collection_loss_on_cached_reader_writer_and_interrupted_rebuild(db, caplog):
    service = identifier()
    # Reserve an isolated fault-model collection for this destructive integration test.
    writer = FaultVectors(dimension=391)
    reader = FaultVectors(dimension=391)
    jobs = [await stage(db, identifier(), service, identifier(), f'pool timeout {i}', vectors=writer) for i in range(3)]
    jobs.sort(key=lambda job: job.fd_id)
    for job in jobs:
        await publish_fixture(db, job)
    caplog.set_level(logging.INFO, logger='alertflow_agent')
    assert len(await search_faults(db, service, 'pool timeout', vectors=reader)) == len(jobs)
    admin = await admin_client()
    old = await reader.collection()
    await admin.delete_collection(old.name)
    hits = await search_faults(db, service, 'pool timeout', vectors=reader)
    assert {hit['fd_id'] for hit in hits} == {job.fd_id for job in jobs}
    assert 'no published vector candidates' in caplog.text and 'search recovered' not in caplog.text
    fresh = await reader.collection()
    assert fresh.id != old.id and await fresh.count() == 0
    # The other client's first write still addresses the deleted UUID; rediscovery and retry use the stable ID.
    staged = await stage(db, identifier(), service, identifier(), 'unpublished data', vectors=writer)
    assert (await fresh.get(ids=[staged.index_revision], include=[]))['ids'] == [staged.index_revision]

    async def cli(chroma_url, *args):
        proc = await asyncio.create_subprocess_exec(sys.executable, '-m', 'alertflow_agent.rebuild_fault_index',
                                                   '--batch-size', '1', *args, stdout=asyncio.subprocess.PIPE,
                                                   stderr=asyncio.subprocess.PIPE, env={**os.environ, 'CHROMA_URL': chroma_url})
        out, err = await proc.communicate()
        return proc.returncode, out.decode(), err.decode()

    async with chroma_proxy() as (url, mode):
        mode.update(available=True, lose_ack=2)
        code, _, logs = await cli(url)
        assert code != 0 and f'--after-fd {jobs[0].fd_id}' in logs and f'--after-fd {jobs[1].fd_id}' not in logs
        ids = [job.index_revision for job in jobs]
        assert set((await fresh.get(ids=ids, include=[]))['ids']) == set(ids[:2])
        mode['lose_ack'] = None
        code, out, err = await cli(url, '--after-fd', jobs[0].fd_id)
        assert code == 0 and 'Rebuilt 2 published' in out, err
        code, out, err = await cli(url)
        assert code == 0 and 'Rebuilt 3 published' in out, err
    assert set((await fresh.get(ids=ids, include=[]))['ids']) == set(ids) and await fresh.count() == len(jobs) + 1
    hits = await search_faults(db, service, 'querywithnolexicalmatches', vectors=reader)
    assert {hit['fd_id'] for hit in hits} == {job.fd_id for job in jobs} and 'search recovered' in caplog.text
