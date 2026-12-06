"""Run against disposable services with the Knowledge image and its upstream code."""
import json
import os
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
    def vectors(texts):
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
    monkeypatch.setattr(knowledge_chunks, 'embed_texts', lambda _: pytest.fail('prepared vectors were recomputed'))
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
    monkeypatch.setattr(knowledge_chunks, 'embed_texts', lambda items: [[1., 0., 0.] for _ in items])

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


def test_vector_retrieval_via_embedding_http_client(api, monkeypatch):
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

    space = uuid.uuid4().hex
    with ThreadingHTTPServer(('127.0.0.1', 0), EmbedHTTP) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            monkeypatch.setenv('KNOWLEDGE_CHROMA_PREFIX', f'kg-test-http-{space}')
            monkeypatch.setattr(settings, 'embed_base_url', f'http://127.0.0.1:{server.server_port}/v1')
            monkeypatch.setattr(settings, 'embed_api_key', 'synthetic-local-http')
            monkeypatch.setattr(settings, 'embed_model', 'synthetic-http')
            monkeypatch.setattr(settings, 'embed_dim', 3)
            monkeypatch.setattr(settings, 'enable_hybrid', False)
            relevant = upload(api, space, '# a\nneedle')
            upload(api, space, '# b\nviolet')
            assert jobs.claim_once() and jobs.claim_once()
            body = {'jsonrpc': '2.0', 'id': 'probe', 'method': 'message/send', 'params': {
                'invocationId': space, 'knowledgeSpaceIds': [space], 'query': 'unrelated', 'constraints': {'topK': 1}}}
            response = api.post('/', json=body)
            assert response.status_code == 200, response.text
            results = response.json()['result']['message']['parts'][0]['data']['results']
            assert [row['documentVersionId'] for row in results] == [str(relevant['version_id'])]
            assert len(calls) >= 3 and set(calls) == {('/v1/embeddings', 'synthetic-http', 3)}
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
    monkeypatch.setattr(knowledge_chunks, 'embed_texts', lambda items: [[1., 0., 0.] for _ in items])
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
    monkeypatch.setattr(knowledge_chunks, 'embed_texts', lambda items: pytest.fail('retry recomputed embeddings'))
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
