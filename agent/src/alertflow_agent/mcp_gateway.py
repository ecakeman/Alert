import hmac
import json

from fastapi import Request
from fastapi.responses import JSONResponse, Response

from alertflow_agent.mcp_client import MCP_TOOL_NAMES, SUPPORTED_PROTOCOLS, McpClient, McpError


class McpGateway:
    """HTTP 入口使用调用方自己的凭据，Go 上游凭据只由本进程持有。"""

    def __init__(self, upstream: McpClient | None, main_token: str, knowledge_token: str):
        self.upstream = upstream
        self._main = f"Bearer {main_token}".encode() if main_token.strip() else None
        self._knowledge = f"Bearer {knowledge_token}".encode() if knowledge_token.strip() else None

    async def handle(self, request: Request) -> Response:
        credential = request.headers.get("authorization", "").encode()
        main = self._main is not None and hmac.compare_digest(credential, self._main)
        knowledge = self._knowledge is not None and hmac.compare_digest(credential, self._knowledge)
        if main == knowledge:  # 缺少凭据或两个身份配置了同一凭据。
            return JSONResponse({"error": "unauthorized"}, status_code=401, headers={"WWW-Authenticate": "Bearer"})

        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > 64 << 10:
                return JSONResponse({"error": "MCP request too large"}, status_code=413)
            body.extend(chunk)
        try:
            rpc = json.loads(body)
        except (ValueError, UnicodeError, RecursionError):
            return self._error(None, -32700, "invalid JSON")
        if not isinstance(rpc, dict) or rpc.get("jsonrpc") != "2.0" or not isinstance(rpc.get("method"), str):
            return self._error(None, -32600, "invalid JSON-RPC request")
        if "id" not in rpc:
            return Response(status_code=202)
        rpc_id = rpc["id"]
        if type(rpc_id) not in (int, str):
            return self._error(None, -32600, "invalid request id")
        method, params = rpc["method"], rpc.get("params", {})
        if not isinstance(params, dict):
            return self._error(rpc_id, -32602, "params must be an object")
        try:
            if method == "initialize":
                version = params.get("protocolVersion")
                if not isinstance(version, str) or version not in SUPPORTED_PROTOCOLS:
                    return self._error(rpc_id, -32602, "unsupported protocol version")
                result = {"protocolVersion": version, "capabilities": {"tools": {"listChanged": False}},
                          "serverInfo": {"name": "alertflow-agent", "version": "0.1.0"}}
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                tools = await self.upstream.catalog() if main and self.upstream is not None else []
                result = {"tools": tools}
            elif method == "tools/call":
                name, arguments = params.get("name"), params.get("arguments", {})
                if not main or not isinstance(name, str) or name not in MCP_TOOL_NAMES:
                    return self._error(rpc_id, -32001, "tool is not authorized")
                if not isinstance(arguments, dict):
                    return self._error(rpc_id, -32602, "arguments must be an object")
                if self.upstream is None:
                    return self._error(rpc_id, -32002, "Kubernetes provider is not configured")
                result = await self.upstream.call_result(name, arguments)
            else:
                return self._error(rpc_id, -32601, "method not found")
        except McpError as exc:
            return self._error(rpc_id, -32002, str(exc))
        return JSONResponse({"jsonrpc": "2.0", "id": rpc_id, "result": result})

    @staticmethod
    def _error(rpc_id, code: int, message: str) -> JSONResponse:
        return JSONResponse({"jsonrpc": "2.0", "id": rpc_id, "error": {"code": code, "message": message}})
