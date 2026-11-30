import asyncio
import copy
import json

import httpx
import pytest

from alertflow_agent.mcp_client import MAX_RESPONSE_BYTES, MAX_RESULT_CHARS, McpClient, McpError
from alertflow_agent.runtime import SystemClient, _mcp_catalog
from alertflow_agent.workflow import ScriptedModel, run_diagnosis


def response(request, result):
    body = json.loads(request.content)
    return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": result})


def handshake(request):
    method = json.loads(request.content)["method"]
    if method == "initialize":
        return response(request, {"protocolVersion": "2025-11-25", "capabilities": {"tools": {}}})
    if method == "notifications/initialized":
        return httpx.Response(202)
    return None


async def test_catalog_initializes_notifies_paginates_and_preserves_model_schema():
    seen = []
    schema = {
        "type": "object", "additionalProperties": False,
        "properties": {"target_id": {"type": "string"}, "_context": {"type": "object"}},
        "required": ["target_id", "_context"],
    }
    original = copy.deepcopy(schema)

    def handler(request):
        seen.append(json.loads(request.content))
        assert request.headers["Authorization"] == "Bearer agent-token"
        initialized = handshake(request)
        if initialized is not None:
            return initialized
        if seen[-1]["params"].get("cursor") == "page-2":
            return response(request, {"tools": [{"name": "other.search", "description": "search",
                                                "inputSchema": {"type": "object", "required": ["query"],
                                                                "properties": {"query": {"type": "string"}}}}]})
        return response(request, {"tools": [{"name": "kubernetes.list_pods", "description": "pods", "inputSchema": schema}],
                                  "nextCursor": "page-2"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        mcp = McpClient("http://integration/mcp", "agent-token", http)
        tools = await mcp.list_tools()
        await mcp.list_tools()
    assert [item["method"] for item in seen[:4]] == ["initialize", "notifications/initialized", "tools/list", "tools/list"]
    assert "id" not in seen[1]
    assert sum(item["method"] == "initialize" for item in seen) == 1
    assert tools[0]["inputSchema"] == {
        "type": "object", "additionalProperties": False,
        "properties": {"target_id": {"type": "string"}}, "required": ["target_id"],
    }
    assert tools[1]["inputSchema"]["required"] == ["query"]
    assert schema == original


async def test_preserves_all_text_content_and_readable_tool_errors():
    is_error = False

    def handler(request):
        initialized = handshake(request)
        if initialized is not None:
            return initialized
        return response(request, {"content": [{"type": "text", "text": "第一段现场"},
                                              {"type": "text", "text": "第二段说明"}], "isError": is_error})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        mcp = McpClient("http://integration/mcp", "token", http)
        assert await mcp.call_tool("kubernetes.get_logs", {}) == "第一段现场\n第二段说明"
        is_error = True
        with pytest.raises(McpError) as caught:
            await mcp.call_tool("kubernetes.get_logs", {})
        assert "第一段现场" in str(caught.value) and "第二段说明" in str(caught.value)


@pytest.mark.parametrize("kind", ["http", "rpc", "invalid_json", "wrong_id", "transport"])
async def test_protocol_failures_are_readable_and_never_successful_evidence(kind):
    def handler(request):
        initialized = handshake(request)
        if initialized is not None:
            return initialized
        if kind == "http":
            return httpx.Response(503, text="unavailable")
        if kind == "rpc":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": json.loads(request.content)["id"],
                                            "error": {"code": -32002, "message": "provider unavailable"}})
        if kind == "invalid_json":
            return httpx.Response(200, text="<html>not JSON</html>")
        if kind == "wrong_id":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": "wrong", "result": {"content": []}})
        raise httpx.ConnectError("do not expose transport internals", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        mcp = McpClient("http://integration/mcp", "token", http)
        with pytest.raises(McpError) as caught:
            await mcp.call_tool("kubernetes.get_workloads", {})
    assert str(caught.value)
    assert "do not expose" not in str(caught.value)


async def test_limits_response_and_result_sizes_explicitly():
    oversized = False

    def handler(request):
        initialized = handshake(request)
        if initialized is not None:
            return initialized
        if oversized:
            return httpx.Response(200, content=b"x" * (MAX_RESPONSE_BYTES + 1))
        return response(request, {"content": [{"type": "text", "text": "x" * (MAX_RESULT_CHARS + 20)}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        mcp = McpClient("http://integration/mcp", "token", http)
        text = await mcp.call_tool("kubernetes.get_logs", {})
        assert text.startswith("x" * MAX_RESULT_CHARS)
        assert "已截断" in text
        oversized = True
        with pytest.raises(McpError, match="大小上限"):
            await mcp.call_tool("kubernetes.get_logs", {})


async def test_catalog_rejects_repeated_continuation_tokens():
    def handler(request):
        initialized = handshake(request)
        if initialized is not None:
            return initialized
        return response(request, {"tools": [], "nextCursor": "same-page"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        mcp = McpClient("http://integration/mcp", "token", http)
        with pytest.raises(McpError, match="分页游标"):
            await mcp.list_tools()


async def test_mcp_has_an_independent_four_request_concurrency_limit():
    active = peak = 0

    async def handler(request):
        nonlocal active, peak
        initialized = handshake(request)
        if initialized is not None:
            return initialized
        active += 1
        peak = max(peak, active)
        try:
            await asyncio.sleep(0.02)
            return response(request, {"content": [{"type": "text", "text": "ok"}]})
        finally:
            active -= 1

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        mcp = McpClient("http://integration/mcp", "token", http)
        results = await asyncio.gather(*(mcp.call_tool("kubernetes.get_workloads", {}) for _ in range(8)))
    assert results == ["ok"] * 8
    assert peak == 4 and active == 0


async def test_timeout_includes_queue_wait_and_releases_slots():
    blocked = True

    async def handler(request):
        initialized = handshake(request)
        if initialized is not None:
            return initialized
        if blocked:
            await asyncio.Event().wait()
        return response(request, {"content": [{"type": "text", "text": "recovered"}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        mcp = McpClient("http://integration/mcp", "token", http, timeout=0.03)
        results = await asyncio.gather(*(mcp.call_tool("kubernetes.get_workloads", {}) for _ in range(5)), return_exceptions=True)
        assert all(isinstance(item, McpError) and "超时" in str(item) for item in results)
        blocked = False
        assert await mcp.call_tool("kubernetes.get_workloads", {}) == "recovered"


class RecordingMcp:
    def __init__(self):
        self.calls = []

    async def call_tool(self, name, arguments):
        self.calls.append((name, copy.deepcopy(arguments)))
        if name.endswith("get_logs"):
            raise McpError("容器日志暂不可用")
        return json.dumps({"tool": name, "target_id": "target-1"})


def state():
    return {
        "task_id": "current-task", "episode_id": "current-episode", "execution_generation": 3,
        "input_version_to": 7,
        "mcp_tools": [{"name": name, "inputSchema": {"type": "object", "properties": {}}}
                      for name in ("kubernetes.get_workloads", "kubernetes.list_pods", "kubernetes.get_logs", "kubernetes.get_events", "other.search")],
    }


async def test_runtime_injects_trusted_context_and_keeps_other_provider_arguments():
    client = SystemClient(None, None)
    client.mcp = RecordingMcp()
    action = {"name": "kubernetes.list_pods", "arguments": {"target_id": "target-1", "_context": {
        "task_id": "forged", "episode_id": "foreign", "execution_generation": 999, "input_version": 999,
    }}}
    original = copy.deepcopy(action)
    result = await client.call_mcp(state(), action)
    assert not result["error"]
    assert client.mcp.calls[0][1] == {"target_id": "target-1", "_context": {
        "task_id": "current-task", "episode_id": "current-episode", "execution_generation": 3, "input_version": 7,
    }}
    assert action == original
    result = await client.call_mcp(state(), {"name": "other.search", "arguments": {"query": "pool", "episode_id": "foreign"}})
    assert not result["error"]
    assert client.mcp.calls[-1][1] == {"query": "pool", "episode_id": "current-episode"}


async def test_runtime_rejects_unknown_tools_and_non_object_args_and_retains_tool_failures():
    client = SystemClient(None, None)
    client.mcp = RecordingMcp()
    for action in ({"name": "kubernetes.delete_pod", "arguments": {}},
                   {"name": "kubernetes.list_pods", "arguments": ["bad"]}):
        assert (await client.call_mcp(state(), action))["error"]
    assert client.mcp.calls == []
    result = await client.call_mcp(state(), {"name": "kubernetes.get_logs", "arguments": {"target_id": "target-1"}})
    assert result["error"] and "容器日志暂不可用" in result["text"]


async def test_catalog_failure_becomes_an_unknown_and_required_tools_are_not_guessed():
    class Unavailable:
        async def list_tools(self):
            raise McpError("provider unavailable")

    tools, error = await _mcp_catalog(Unavailable())
    assert tools == [] and "provider unavailable" in error
    result = ScriptedModel().next_action({"timeline_called": True, "search_called": True, "mcp_error": error,
                                         "mcp_tools": [{"name": "kubernetes.list_pods", "inputSchema": {"required": ["target_id"]}}]})
    assert result["type"] == "finish"
    assert any("provider unavailable" in item for item in result["report"]["unknowns"])
    selected = ScriptedModel().next_action({"timeline_called": True, "search_called": True, "mcp_tools": [
        {"name": "kubernetes.list_pods", "inputSchema": {"required": ["target_id"]}},
        {"name": "kubernetes.get_workloads", "inputSchema": {"type": "object", "required": []}},
    ]})
    assert selected == {"type": "call_mcp_tool", "name": "kubernetes.get_workloads", "arguments": {}}


@pytest.mark.parametrize("finish_early", [False, True])
async def test_diagnosis_can_collect_multiple_mcp_results_and_finish_after_errors(monkeypatch, finish_early):
    import alertflow_agent.workflow as workflow

    artifacts = {}

    async def read(_db, _episode, kind):
        return artifacts.get(kind)

    async def write(_db, _episode, kind, content_type, text, content_json, _task, _generation, _expected):
        saved = {"version": 1, "content_hash": kind, "content_text": text, "content_json": content_json}
        artifacts[kind] = saved
        return saved

    monkeypatch.setattr(workflow, "read_artifact", read)
    monkeypatch.setattr(workflow, "write_artifact", write)
    client = SystemClient(None, None)
    client.mcp = RecordingMcp()

    async def query(_state, _parsed):
        return []

    async def search(_state, _query):
        return []

    async def register(*_args):
        return None

    client.query_timeline = query
    client.search_faults = search
    client.register_artifact = register

    class Model:
        def next_action(self, current):
            if not current.get("timeline_called"):
                return {"type": "query_timeline"}
            if not current.get("search_called"):
                return {"type": "search_faults", "query": "orders"}
            names = ["get_workloads", "list_pods", "get_logs", "get_events"]
            index = len(current.get("mcp_results") or [])
            if finish_early and index == 3:
                return {"type": "finish", "report": {
                    "summary": "阶段性诊断", "observations": [], "hypotheses": [], "unknowns": [], "next_steps": [],
                }}
            return {"type": "call_mcp_tool", "name": "kubernetes." + names[index],
                    "arguments": {} if index == 0 else {"target_id": "target-1"}}

    task = {**state(), "thread_id": "diagnosis:current-episode", "input_version_from": 1,
            "service_name": "orders", "knowledge_enabled": True}
    result = await run_diagnosis(Model(), client, task)
    assert result["current_stage"] == "done"
    assert result["tool_rounds"] == (5 if finish_early else 6)
    assert len(result["mcp_results"]) == (3 if finish_early else 4)
    assert result["mcp_results"][2]["error"]
    assert len(client.mcp.calls) == (3 if finish_early else 4)
    assert all(arguments["_context"]["task_id"] == "current-task" for _, arguments in client.mcp.calls)
    assert "容器日志暂不可用" in artifacts["INVESTIGATION"]["content_text"]
    assert any("容器日志暂不可用" in item for item in artifacts["DIAGNOSIS_REPORT"]["content_json"]["unknowns"])
