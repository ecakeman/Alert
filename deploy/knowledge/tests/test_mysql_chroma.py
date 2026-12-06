"""Run against disposable services with the Knowledge image and its upstream code."""
import json
import logging
import os
import socket
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app import a2a_receipts, chroma_store, ingest_jobs, knowledge_chunks
from app.config import settings
from app.db import engine, init_knowledge_db
from app.main import app
from app.retrieval import bm25, store
from app.runtime import jobs


@pytest.fixture
def api(monkeypatch, tmp_path):
    from app.api import management

    monkeypatch.setattr(management, 'ROOT', tmp_path)
    monkeypatch.setenv('KNOWLEDGE_STORAGE_ROOT', str(tmp_path))
    monkeypatch.setenv('KNOWLEDGE_A2A_TOKEN', 'synthetic-knowledge-test')
    monkeypatch.setattr(jobs, 'start', lambda: None)
    init_knowledge_db()
    with TestClient(app, headers={'Authorization': 'Bearer synthetic-knowledge-test'}) as client:
        assert client.get('/health').json() == {'status': 'ok'}
        yield client


def upload(api, space, content, doc=None):
    data = {'title': '中文运维手册'}
    if doc is not None:
        data['document_id'] = str(doc)
    result = api.post(f'/spaces/{space}/documents', files={'file': ('ops.md', content.encode())}, data=data)
    assert result.status_code == 200, result.text
    return result.json()


def test_business_session_uses_read_committed_and_utc():
    with engine.connect() as conn:
        isolation, time_zone = conn.exec_driver_sql('SELECT @@SESSION.transaction_isolation, @@SESSION.time_zone').one()
    assert isolation == 'READ-COMMITTED'
    assert time_zone == '+00:00'


def test_health_detects_database_outage_and_recovers(api, monkeypatch):
    from sqlalchemy.exc import OperationalError
    from app import db

    def disconnected():
        raise OperationalError(None, None, ConnectionError('test database offline'))

    with monkeypatch.context() as outage:
        outage.setattr(db._readiness_engine, 'connect', disconnected)
        response = api.get('/health')
        assert response.status_code == 503
        assert response.json() == {'status': 'database_unavailable'}
    response = api.get('/health')
    assert response.status_code == 200 and response.json() == {'status': 'ok'}


def test_upload_keyword_retrieval_and_a2a_replay(api):
    space = uuid.uuid4().hex
    uploaded = upload(api, space, '# 连接池\ncheckout timeout and connection pool waiters')
    assert jobs.claim_once()
    assert api.get(f'/jobs/{uploaded["job_id"]}').json()['status'] == 'READY'
    assert api.get('/.well-known/agent-card.json').json()['skills'][0]['id'] == 'knowledge-retrieval'
    body = {'jsonrpc': '2.0', 'id': 'r1', 'method': 'message/send', 'params': {
        'invocationId': space, 'knowledgeSpaceIds': [space], 'query': 'checkout timeout', 'constraints': {'topK': 4}}}
    answer = api.post('/', json=body)
    assert answer.status_code == 200, answer.text
    result = answer.json()['result']['message']['parts'][0]['data']
    assert result['results'][0]['documentVersionId'] == str(uploaded['version_id'])
    assert 'checkout' in result['results'][0]['content']
    assert api.post('/', json=body).json()['result']['message']['parts'][0]['data'] == result
    body['params']['query'] = 'another request'
    assert api.post('/', json=body).status_code == 409


def test_expired_a2a_receipt_fences_old_writer(api):
    invocation = uuid.uuid4().hex
    claimed, token, owner, _ = a2a_receipts.claim('caller', invocation, '1' * 64, 15)
    assert claimed == 'RUN'
    assert a2a_receipts.claim('caller', invocation, '1' * 64, 15)[0] == 'IN_PROGRESS'
    with engine.begin() as conn:
        conn.execute(text('UPDATE knowledge_invocation SET lease_until=UTC_TIMESTAMP(6)-INTERVAL 1 SECOND WHERE invocation_id=:i'), {'i': invocation})
    claimed, next_token, new_owner, _ = a2a_receipts.claim('caller', invocation, '1' * 64, 15)
    assert claimed == 'RUN' and next_token == token + 1
    assert not a2a_receipts.finish('caller', invocation, token, owner, 'COMPLETED', {'old': True})
    assert a2a_receipts.finish('caller', invocation, next_token, new_owner, 'COMPLETED', {'new': True})


def test_vector_replay_scope_and_reverse_publication(api, monkeypatch):
    from app.api.management import ROOT

    space = uuid.uuid4().hex
    monkeypatch.setenv('KNOWLEDGE_CHROMA_PREFIX', f'kg-test-{space}')
    monkeypatch.setattr(settings, 'embed_api_key', 'synthetic')
    monkeypatch.setattr(settings, 'embed_dim', 3)
    def vectors(texts, *, model):
        return [[1., 0., 0.] if 'oldpool' in value else [0.8, 0.2, 0.] for value in texts]
    monkeypatch.setattr(knowledge_chunks, 'embed_texts', vectors)
    v1 = upload(api, space, '# old\noldpool oldpool')
    v2 = upload(api, space, '# new\nnewpool newpool', v1['document_id'])
    doc = v1['document_id']
    with engine.begin() as conn:
        first = ingest_jobs.claim(conn, 'old', 5)
        second = ingest_jobs.claim(conn, 'initial', 5)
    assert (first[0], second[0]) == (v1['job_id'], v2['job_id'])

    def ingest(v, owner, token):
        path = ROOT / str(doc) / f'{v["version"]}.md'
        knowledge_chunks.run_knowledge_ingest(doc, str(path), path.name, 'Manual', document_version_id=v['version_id'],
                                              job_id=v['job_id'], lease_owner=owner, fencing_token=token)

    ingest(v1, 'old', 1)
    ingest(v2, 'initial', 1)
    assert store.vector_search([1., 0., 0.], knowledge_space_ids=[space]) == []
    count = chroma_store.collection().count()
    with engine.begin() as conn:
        conn.execute(text('UPDATE ingestion_job SET lease_until=UTC_TIMESTAMP(6)-INTERVAL 1 SECOND WHERE id=:i'), {'i': second[0]})
        retried = ingest_jobs.claim(conn, 'new', 5)
    assert retried[2] == 2
    monkeypatch.setattr(knowledge_chunks, 'embed_texts', lambda _, **kwargs: pytest.fail('prepared vectors were recomputed'))
    ingest(v2, 'new', 2)
    assert chroma_store.collection().count() == count
    with engine.begin() as conn:
        assert not ingest_jobs.publish(conn, second[0], second[1], doc, 'initial', 1)
        assert ingest_jobs.publish(conn, retried[0], retried[1], doc, 'new', 2)
        assert ingest_jobs.publish(conn, first[0], first[1], doc, 'old', 1)
    hits = store.vector_search([1., 0., 0.], top_k=1, knowledge_space_ids=[space])
    assert len(hits) == 1 and hits[0].document_version_id == v2['version_id']
    assert 'newpool' in hits[0].content and hits[0].parent_id is not None
    assert store.vector_search([1., 0., 0.], knowledge_space_ids=['other-' + space]) == []
    assert bm25.search('oldpool', knowledge_space_ids=[space]) == []


def test_terminal_vector_delivery_keeps_last_ready_and_clears_outbox(api, monkeypatch):
    space = uuid.uuid4().hex
    first = upload(api, space, '# manual\nversion-one')
    assert jobs.claim_once()
    monkeypatch.setattr(settings, 'embed_api_key', 'synthetic')
    monkeypatch.setattr(settings, 'embed_dim', 3)
    monkeypatch.setattr(settings, 'knowledge_ingest_max_attempts', 1)
    monkeypatch.setattr(knowledge_chunks, 'embed_texts', lambda items, *, model: [[1., 0., 0.] for _ in items])

    def unavailable(*args, **kwargs):
        raise ConnectionError('simulated unreachable Chroma')

    monkeypatch.setattr(chroma_store, 'write_children', unavailable)
    second = upload(api, space, '# new manual\nversion-two', first['document_id'])
    assert jobs.claim_once()
    assert api.get(f'/jobs/{second["job_id"]}').json()['status'] == 'FAILED'
    with engine.connect() as conn:
        current = conn.execute(text('SELECT current_version_id FROM document WHERE id=:id'),
                               {'id': first['document_id']}).scalar_one()
        assert current == first['version_id']
        pending = conn.execute(text('''SELECT count(*) FROM knowledge_embedding_outbox o JOIN doc_chunk c
            ON c.id=o.chunk_id WHERE c.document_version_id=:version'''), {'version': second['version_id']}).scalar_one()
        assert pending == 0


@pytest.fixture
def embedding_http(monkeypatch):
    calls = []

    class EmbedHTTP(BaseHTTPRequestHandler):
        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            calls.append((self.path, payload['model'], payload.get('dimensions')))
            entries = [{'object': 'embedding', 'index': i,
                        'embedding': [0., 1., 0.] if 'violet' in value else [1., 0., 0.]}
                       for i, value in enumerate(payload['input'])]
            response = json.dumps({'object': 'list', 'data': entries, 'model': payload['model'],
                                   'usage': {'prompt_tokens': 1, 'total_tokens': 1}}).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(response)))
            self.end_headers()
            self.wfile.write(response)

    with ThreadingHTTPServer(('127.0.0.1', 0), EmbedHTTP) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            monkeypatch.setenv('KNOWLEDGE_CHROMA_PREFIX', f'kg-test-http-{uuid.uuid4().hex}')
            monkeypatch.setattr(settings, 'embed_base_url', f'http://127.0.0.1:{server.server_port}/v1')
            monkeypatch.setattr(settings, 'embed_api_key', 'synthetic-local-http')
            monkeypatch.setattr(settings, 'embed_model', 'synthetic-http')
            monkeypatch.setattr(settings, 'embed_dim', 3)
            yield calls
        finally:
            server.shutdown()
            thread.join(timeout=5)


def search_request(api, space, query):
    body = {'jsonrpc': '2.0', 'id': 'probe', 'method': 'message/send', 'params': {
        'invocationId': uuid.uuid4().hex, 'knowledgeSpaceIds': [space], 'query': query, 'constraints': {'topK': 1}}}
    return api.post('/', json=body)


def result_versions(response):
    assert response.status_code == 200, response.text
    return [row['documentVersionId'] for row in response.json()['result']['message']['parts'][0]['data']['results']]


def test_vector_retrieval_via_embedding_http_client(api, monkeypatch, embedding_http):
    space = uuid.uuid4().hex
    monkeypatch.setattr(settings, 'enable_hybrid', False)
    relevant = upload(api, space, '# a\nneedle')
    upload(api, space, '# b\nviolet')
    assert jobs.claim_once() and jobs.claim_once()
    assert result_versions(search_request(api, space, 'unrelated')) == [str(relevant['version_id'])]
    assert len(embedding_http) >= 3 and set(embedding_http) == {('/v1/embeddings', 'synthetic-http', 3)}


def test_a2a_hybrid_chroma_outage_and_recovery(api, monkeypatch, embedding_http, stalled_chroma, caplog):
    space = uuid.uuid4().hex
    keyword = 'pump' + uuid.uuid4().hex
    document = upload(api, space, f'# pressure\n{keyword}')
    assert jobs.claim_once()
    expected = [str(document['version_id'])]
    assert api.get(f'/jobs/{document["job_id"]}').json()['status'] == 'READY'
    assert result_versions(search_request(api, space, 'unrelated')) == expected  # Vector-only hit.
    caplog.set_level(logging.INFO, logger='app.retrieval.service')

    # Bound but not listening: a real, reserved loopback port returns connection refused.
    with socket.socket() as reserved, monkeypatch.context() as outage:
        reserved.bind(('127.0.0.1', 0))
        outage.setenv('CHROMA_URL', f'http://127.0.0.1:{reserved.getsockname()[1]}')
        assert result_versions(search_request(api, space, keyword)) == expected
        assert result_versions(search_request(api, space, 'unrelated')) == []
        assert 'ConnectError, using BM25' in caplog.text
        outage.setattr(settings, 'enable_hybrid', False)
        assert search_request(api, space, keyword).status_code == 502

    with monkeypatch.context() as outage:
        outage.setenv('CHROMA_URL', stalled_chroma[0])
        outage.setenv('CHROMA_HTTP_TIMEOUT_SECONDS', '0.15')
        assert result_versions(search_request(api, space, keyword)) == expected
        assert 'ReadTimeout, using BM25' in caplog.text

    # A responding collection without visible candidates does not mark the process recovered.
    assert result_versions(search_request(api, 'other-' + space, keyword)) == []
    assert 'search recovered' not in caplog.text
    assert result_versions(search_request(api, space, 'unrelated')) == expected
    assert 'search recovered with MySQL-published vector candidates' in caplog.text


@pytest.mark.parametrize(('status', 'expected_status'), [(503, 200), (401, 502)])
def test_a2a_hybrid_chroma_http_status(api, embedding_http, monkeypatch, status, expected_status):
    class UnavailableHTTP(BaseHTTPRequestHandler):
        def do_POST(self):
            self.send_error(status)

    space = uuid.uuid4().hex
    keyword = 'gaugetag' + space
    document = upload(api, space, '# gauge\n' + keyword)
    assert jobs.claim_once()
    with ThreadingHTTPServer(('127.0.0.1', 0), UnavailableHTTP) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            monkeypatch.setenv('CHROMA_URL', f'http://127.0.0.1:{server.server_port}')
            response = search_request(api, space, keyword)
            assert response.status_code == expected_status
            if expected_status == 200:
                assert result_versions(response) == [str(document['version_id'])]
        finally:
            server.shutdown()
            thread.join(timeout=5)


def test_bm25_exact_match_with_zero_idf(monkeypatch):
    entries = [bm25._Entry(1, 1, None, 'needle', None, None), bm25._Entry(2, 2, None, 'other', None, None)]
    monkeypatch.setattr(bm25, '_CORPUS', entries)
    monkeypatch.setattr(bm25, '_BM25', bm25.BM25Okapi([['needle'], ['other']]))
    assert [hit.chunk_id for hit in bm25.search('needle')] == [1]
    assert bm25.search('absent') == []


@pytest.fixture
def stalled_chroma():
    """Fake server that accepts the given operation then withholds its response."""
    release = threading.Event()
    paths = []
    collection_id = str(uuid.uuid4())

    class StalledHTTP(BaseHTTPRequestHandler):
        def handle_request(self):
            path = urlsplit(self.path).path.rsplit('/', 1)[-1]
            paths.append(path)
            data = self.rfile.read(int(self.headers.get('Content-Length', 0)))
            if path == 'collections' and json.loads(data)['name'] != 'stall-create':
                body = json.dumps({'id': collection_id, 'configuration_json': {'hnsw': {'space': 'cosine'}}}).encode()
                self.send_response(200)
                self.end_headers()
                self.wfile.write(body)
            else:
                release.wait(timeout=3)

        do_GET = do_POST = handle_request

    with ThreadingHTTPServer(('127.0.0.1', 0), StalledHTTP) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            yield f'http://127.0.0.1:{server.server_port}', paths
        finally:
            release.set()
            server.shutdown()
            thread.join(timeout=3)


def test_chroma_create_count_query_and_upsert_have_read_timeouts(monkeypatch, stalled_chroma):
    origin, paths = stalled_chroma
    monkeypatch.setenv('CHROMA_URL', origin)
    monkeypatch.setenv('CHROMA_HTTP_TIMEOUT_SECONDS', '0.15')
    with pytest.raises(httpx.ReadTimeout):
        chroma_store.collection('stall-create')
    index = chroma_store.collection('stall-operations')
    with pytest.raises(httpx.ReadTimeout):
        index.count()
    with pytest.raises(httpx.ReadTimeout):
        index.query(query_embeddings=[[1., 0., 0.]], where=None, n_results=1, include=['distances'])
    with pytest.raises(httpx.ReadTimeout):
        index.upsert(ids=['1:2'], embeddings=[[1., 0., 0.]], metadatas=[{'space': 'test'}])
    assert paths == ['collections', 'collections', 'count', 'query', 'upsert']
    for invalid in ('0', '-1', 'nan', 'inf'):
        monkeypatch.setenv('CHROMA_HTTP_TIMEOUT_SECONDS', invalid)
        with pytest.raises(ValueError, match='finite and positive'):
            chroma_store.collection('stall-operations')


def test_stalled_chroma_releases_lease_and_retry_publishes(api, monkeypatch, stalled_chroma):
    import chromadb

    space = uuid.uuid4().hex
    origin, paths = stalled_chroma
    monkeypatch.setenv('KNOWLEDGE_CHROMA_PREFIX', f'kg-test-retry-{space}')
    monkeypatch.setattr(settings, 'embed_dim', 3)
    monkeypatch.setattr(settings, 'embed_api_key', 'synthetic')
    monkeypatch.setattr(knowledge_chunks, 'embed_texts', lambda items, *, model: [[1., 0., 0.] for _ in items])
    upload_result = upload(api, space, '# timeout recovery\nPreserve chunk IDs')
    job_id = upload_result['job_id']
    with monkeypatch.context() as stalled:
        stalled.setenv('CHROMA_URL', origin)
        stalled.setenv('CHROMA_HTTP_TIMEOUT_SECONDS', '0.15')
        start = time.monotonic()
        assert jobs.claim_once()
        assert time.monotonic() - start < 2
    assert paths[-1] == 'upsert'
    with engine.begin() as conn:
        job = conn.execute(text('SELECT status, lease_until, attempts FROM ingestion_job WHERE id=:id'), {'id': job_id}).one()
        assert job == ('PENDING', None, 1)
        conn.execute(text('UPDATE ingestion_job SET next_retry_at=NULL WHERE id=:id'), {'id': job_id})
    monkeypatch.setattr(knowledge_chunks, 'embed_texts', lambda items, **kwargs: pytest.fail('retry recomputed embeddings'))
    assert jobs.claim_once()
    assert api.get(f'/jobs/{job_id}').json()['status'] == 'READY'
    assert chroma_store.collection().count() == 1
    hits = store.vector_search([1., 0., 0.], top_k=1, knowledge_space_ids=[space])
    assert [hit.document_version_id for hit in hits] == [upload_result['version_id']]
    origin = urlsplit(os.environ['CHROMA_URL'])
    sdk = chromadb.HttpClient(host=origin.hostname, port=origin.port or (443 if origin.scheme == 'https' else 80),
                              ssl=origin.scheme == 'https')
    written = sdk.get_collection(name=chroma_store.collection_name(), embedding_function=None).get(include=['metadatas'])
    chunk_id = hits[0].chunk_id
    assert written['ids'] == [f'{upload_result["version_id"]}:{chunk_id}']
    assert written['metadatas'] == [{'doc': upload_result['document_id'], 'version': upload_result['version_id'],
                                     'chunk': chunk_id, 'space': space}]
    other_name = f'kg-test-l2-{space}'
    sdk.create_collection(name=other_name, embedding_function=None, configuration={'hnsw': {'space': 'l2'}})
    with pytest.raises(ValueError, match='requires cosine distance'):
        chroma_store.collection(other_name)


def test_existing_handle_recovers_after_same_name_collection_restore(api, monkeypatch):
    import chromadb

    space = uuid.uuid4().hex
    origin = urlsplit(os.environ['CHROMA_URL'])
    sdk = chromadb.HttpClient(host=origin.hostname, port=origin.port or (443 if origin.scheme == 'https' else 80),
                              ssl=origin.scheme == 'https')
    model = 'synthetic-db-model-' + space
    monkeypatch.setenv('KNOWLEDGE_CHROMA_PREFIX', f'kg-test-restore-{space}')
    monkeypatch.setattr(settings, 'embed_dim', 3)
    monkeypatch.setattr(settings, 'embed_api_key', 'synthetic')
    monkeypatch.setattr(knowledge_chunks, 'embed_texts', lambda rows, *, model: [[1., 0., 0.] for _ in rows])
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO system_config (`key`,`value`) VALUES ('embed.model',:model)"), {'model': model})
    try:
        index = chroma_store.collection_name()
        assert index == chroma_store.collection_name(model) and index != chroma_store.collection_name(settings.embed_model)
        uploaded = upload(api, space, '# first\nrecover from durable SQL')
        assert jobs.claim_once()
        hits = store.vector_search([1., 0., 0.], knowledge_space_ids=[space])
        assert len(hits) == 1
        key = f'{uploaded["version_id"]}:{hits[0].chunk_id}'
        payload = {'ids': [key], 'embeddings': [[1., 0., 0.]], 'metadatas': [{'space': space}]}
        handle = chroma_store.collection(index)
        assert handle.count() == 1

        def recreate(space_metric='cosine'):
            old_id = sdk.get_collection(index, embedding_function=None).id
            sdk.delete_collection(index)
            replacement = sdk.create_collection(index, configuration={'hnsw': {'space': space_metric}}, embedding_function=None)
            assert replacement.id != old_id
            return replacement

        recreate().upsert(**payload)
        assert handle.count() == 1
        recreate().upsert(**payload)
        result = handle.query(query_embeddings=[[1., 0., 0.]], where={'space': space}, n_results=1, include=['distances'])
        assert result['ids'] == [[key]]
        replacement = recreate()
        handle.upsert(**payload)
        assert replacement.get()['ids'] == [key]
        assert [hit.chunk_id for hit in store.vector_search([1., 0., 0.], knowledge_space_ids=[space])] == [hits[0].chunk_id]

        # Even matching vector IDs cannot grant visibility under another embedding model.
        with engine.begin() as conn:
            conn.execute(text("UPDATE system_config SET `value`=:model WHERE `key`='embed.model'"), {'model': model + '-next'})
        assert chroma_store.collection_name() == chroma_store.collection_name(model + '-next')
        chroma_store.collection().upsert(**payload)
        assert store.vector_search([1., 0., 0.], knowledge_space_ids=[space]) == []
        # An in-flight query whose embedding used the previous model also fails SQL validation.
        assert store.vector_search([1., 0., 0.], knowledge_space_ids=[space], model=model) == []
        with engine.begin() as conn:
            conn.execute(text("UPDATE system_config SET `value`=:model WHERE `key`='embed.model'"), {'model': model})
            conn.execute(text('UPDATE document SET current_version_id=NULL WHERE id=:id'), {'id': uploaded['document_id']})
        assert store.vector_search([1., 0., 0.], knowledge_space_ids=[space]) == []
        recreate('l2')
        with pytest.raises(ValueError, match='requires cosine distance'):
            handle.count()
    finally:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM system_config WHERE `key`='embed.model' AND `value` IN (:first,:second)"),
                         {'first': model, 'second': model + '-next'})


@pytest.mark.parametrize(('status', 'attempts'), [(404, 2), (503, 1)])
def test_existing_handle_limits_retries(monkeypatch, status, attempts):
    operation_calls = []
    resolved = []

    def respond(request):
        if request.url.path.endswith('/collections'):
            resolved.append(str(uuid.uuid4()))
            return httpx.Response(200, json={'id': resolved[-1], 'configuration_json': {'hnsw': {'space': 'cosine'}}})
        operation_calls.append(request.url.path)
        return httpx.Response(status)

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        monkeypatch.setattr(chroma_store, '_HTTP', client)
        handle = chroma_store.collection('kg-test-limits-' + uuid.uuid4().hex)
        with pytest.raises(httpx.HTTPStatusError) as failure:
            handle.count()
        assert failure.value.response.status_code == status
        assert len(operation_calls) == len(resolved) == attempts
