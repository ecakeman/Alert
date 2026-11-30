"""Invoked by go test -tags=mcp_smoke ./backend/internal/k8stools."""

import asyncio
import json
import sys
from types import SimpleNamespace

import httpx

from alertflow_agent.http_app import create_app
from alertflow_agent.mcp_client import McpClient
from alertflow_agent.mcp_gateway import McpGateway
from alertflow_agent.runtime import SystemClient


async def smoke(provider_url: str):
    async with httpx.AsyncClient(trust_env=False) as http:
        upstream = McpClient(provider_url, "provider-token", http)
        app = create_app(SimpleNamespace(mcp_gateway=McpGateway(upstream, "main-token", "knowledge-token")))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://agent") as gateway:
            async def rpc(method, params, *, role="main"):
                response = await gateway.post("/mcp", headers={"Authorization": f"Bearer {role}-token"},
                    json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
                response.raise_for_status()
                return response.json()

            assert (await rpc("tools/list", {}, role="knowledge"))["result"]["tools"] == []
            catalog = (await rpc("tools/list", {}))["result"]["tools"]
            assert {tool["name"] for tool in catalog} == {
                "kubernetes.get_workloads", "kubernetes.list_pods", "kubernetes.get_events", "kubernetes.get_logs"}
            scope = {"task_id": "11111111-1111-1111-1111-111111111111",
                     "episode_id": "22222222-2222-2222-2222-222222222222", "execution_generation": 3,
                     "input_version": 7}

            async def evidence(tool, **arguments):
                response = await rpc("tools/call", {"name": "kubernetes." + tool,
                                                    "arguments": {"_context": scope, **arguments}})
                result = response["result"]
                assert not result["isError"], result
                return json.loads(result["content"][0]["text"])

            workload, = (await evidence("get_workloads"))["workloads"]
            assert workload["found"] and workload["name"] == "orders" and workload["namespace"] == "test"
            pod, = (await evidence("list_pods", target_id=workload["target_id"]))["pods"]
            assert pod["pod_name"] == "orders-pod"
            log = await evidence("get_logs", target_id=workload["target_id"], pod_name=pod["pod_name"],
                                 container=pod["containers"][0]["name"], tail_lines=5)
            assert log["pod_uid"] == pod["uid"] and log["text"] == "fixture: database connection timed out"

            # The diagnosis path must replace model-supplied context; stale tasks cannot resurrect a valid one.
            system = SystemClient(None, None)
            system.mcp = upstream
            state = {**scope, "input_version_to": 7, "mcp_tools": await upstream.list_tools()}
            action = {"name": "kubernetes.get_workloads", "arguments": {"_context": scope}}
            expired = await system.call_mcp({**state, "execution_generation": 2}, action)
            assert expired["error"] and "TASK_NOT_VISIBLE" in expired["text"], expired


if __name__ == "__main__":
    asyncio.run(smoke(sys.argv[1]))
