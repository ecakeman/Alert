import json
from types import SimpleNamespace

import httpx
import pytest

from alertflow_agent.http_app import create_app
from alertflow_agent.invocation import KnowledgeClient, invocation_id_for
from alertflow_agent.mcp_client import McpClient
from alertflow_agent.mcp_gateway import McpGateway
from alertflow_agent.runtime import SystemClient


async def test_go_mcp_catalog_call_and_caller_scopes():
    seen = []
    tool = {"name": "list_pods", "description": "pods",
            "inputSchema": {"type": "object", "properties": {"_context": {}, "target_id": {}},
                            "required": ["_context", "target_id"]}}
    call_result = {"content": [{"type": "text", "text": "orders-1"}], "isError": False}

    def go(request):
        assert request.url == httpx.URL("http://go/internal/mcp/kubernetes")
        assert request.headers["authorization"] == "Bearer upstream"
        rpc = json.loads(request.content)
        seen.append(rpc)
        if rpc["method"] == "notifications/initialized":
            return httpx.Response(202)
        result = {"initialize": {"protocolVersion": "2025-11-25"}, "tools/list": {"tools": [tool]},
                  "tools/call": call_result}[rpc["method"]]
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": rpc["id"], "result": result})

    async with httpx.AsyncClient(transport=httpx.MockTransport(go)) as http:
        client = McpClient("http://go/internal/mcp/kubernetes", "upstream", http)
        gateway = McpGateway(client, "main", "knowledge")
        app = create_app(SimpleNamespace(mcp_gateway=gateway))
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://agent") as agent:
            async def rpc(token, method, params=None):
                return await agent.post("/mcp", headers={"authorization": f"Bearer {token}"},
                                        json={"jsonrpc": "2.0", "id": 3, "method": method, "params": params or {}})

            assert (await rpc("upstream", "tools/list")).status_code == 401
            assert (await rpc("knowledge", "tools/list")).json()["result"] == {"tools": []}
            denied = await rpc("knowledge", "tools/call", {"name": "kubernetes.list_pods"})
            assert denied.json()["error"]["code"] == -32001 and not seen
            raw = (await rpc("main", "tools/list")).json()["result"]["tools"]
            assert raw == [{**tool, "name": "kubernetes.list_pods"}]

            state = {"episode_id": "episode", "task_id": "task", "execution_generation": 2,
                     "input_version_to": 7, "mcp_tools": await client.list_tools()}
            assert "_context" not in state["mcp_tools"][0]["inputSchema"]["properties"]
            system = SystemClient(None, None)
            system.mcp = client
            observation = await system.call_mcp(state, {"name": "kubernetes.list_pods",
                "arguments": {"target_id": "orders", "_context": {"task_id": "foreign"}}})
            assert observation == {"name": "kubernetes.list_pods", "text": "orders-1", "error": False}
            params = {"name": "list_pods", "arguments": {"target_id": "orders", "_context": {
                "task_id": "task", "episode_id": "episode", "execution_generation": 2, "input_version": 7}}}
            assert seen[-1]["params"] == params
            external = await rpc("main", "tools/call", {**params, "name": "kubernetes.list_pods"})
            assert external.json()["result"] == call_result and seen[-1]["params"] == params


@pytest.mark.parametrize(("main", "knowledge", "presented"), [("", "", ""), ("same", "same", "same")])
async def test_unconfigured_or_ambiguous_gateway_credentials_fail_closed(main, knowledge, presented):
    app = create_app(SimpleNamespace(mcp_gateway=McpGateway(None, main, knowledge)))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://agent") as client:
        resp = await client.post("/mcp", headers={"authorization": f"Bearer {presented}"}, json={
            "jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}})
    assert resp.status_code == 401


@pytest.mark.parametrize("defect", [None, "empty", "missing_citation", "wrong_id", "unexpected_origin", "failure"])
async def test_knowledge_card_message_send_and_citations(defect):
    invocation_id = invocation_id_for("task")
    citation = {"documentId": "runbook", "documentVersionId": "rev2", "chunkId": "p1",
                "title": "orders", "content": "retry the query"}
    methods = []

    def rag(request):
        methods.append(request.method)
        if request.method == "GET":
            assert request.url.path == "/.well-known/agent-card.json" and "authorization" not in request.headers
            url = "http://elsewhere.invalid/" if defect == "unexpected_origin" else "http://knowledge:8000/"
            return httpx.Response(200, json={"skills": [{"id": "knowledge-retrieval"}],
                "supportedInterfaces": [{"protocolBinding": "JSONRPC", "protocolVersion": "1.0", "url": url}]})
        assert request.url == httpx.URL("http://knowledge:8000/")
        assert request.headers["authorization"] == "Bearer knowledge-token"
        assert request.headers["x-knowledge-timeout-ms"] == "30000"
        rpc = json.loads(request.content)
        assert rpc["method"] == "message/send" and rpc["id"] == invocation_id
        payload = rpc["params"]["message"]["parts"][0]["data"]
        assert payload["invocationId"] == invocation_id and payload["knowledgeSpaceIds"] == ["operations-manual"]
        assert payload["constraints"] == {"topK": 8, "requireCitations": True}
        assert payload["context"]["knownFacts"] == ["{'reason': 'timeout'}", " second ", "None", "fourth"]
        assert payload["query"] == "orders\n{'reason': 'timeout'}\nsecond\nfourth"
        if defect == "failure":
            return httpx.Response(503)
        hits = [] if defect == "empty" else [dict(citation)]
        if defect == "missing_citation":
            hits[0].pop("documentVersionId")
        data = {"schemaVersion": "knowledge-retrieval-result-v1",
                "invocationId": "wrong" if defect == "wrong_id" else invocation_id, "results": hits}
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": rpc["id"], "result": {"message": {
            "role": "ROLE_AGENT", "messageId": "reply", "parts": [{"data": data}]}}})

    state = {"task_id": "task", "service_name": "orders", "timeline_records": [
        {"content": {"reason": "timeout"}}, {"content": " second "}, {}, {"content": "fourth"}, {"content": "fifth"}]}
    async with httpx.AsyncClient(transport=httpx.MockTransport(rag)) as http:
        client = KnowledgeClient("http://knowledge:8000", "knowledge-token", http)
        if defect in (None, "empty"):
            assert (await client.invoke(state))["results"] == ([] if defect == "empty" else [citation])
        else:
            with pytest.raises(RuntimeError, match={
                "unexpected_origin": "地址", "missing_citation": "引用来源", "wrong_id": "检索结果", "failure": "503",
            }[defect]):
                await client.invoke(state)
    assert methods == (["GET"] if defect == "unexpected_origin" else ["GET", "POST"])
