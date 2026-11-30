import asyncio
import copy
import json

import httpx


MCP_TIMEOUT_SECONDS = 20
MAX_RESPONSE_BYTES = 1 << 20
MAX_RESULT_CHARS = 64 << 10
MAX_TOOLS = 128
MAX_TOOL_PAGES = 10
SUPPORTED_PROTOCOLS = {"2025-11-25", "2025-06-18", "2025-03-26"}
KUBERNETES_TOOLS = frozenset({"get_workloads", "list_pods", "get_events", "get_logs"})
MCP_TOOL_NAMES = {f"kubernetes.{tool}": tool for tool in KUBERNETES_TOOLS}


class McpError(RuntimeError):
    """可作为诊断未知项保留的 MCP 请求或工具错误。"""


def bounded_text(text: str, limit: int = MAX_RESULT_CHARS) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + "\n[MCP 结果已截断，请缩小查询范围]"


def model_tool(tool: dict) -> dict:
    """保留工具参数契约，仅隐藏由运行时维护的 Kubernetes 调用身份。"""
    schema = copy.deepcopy(tool["inputSchema"])
    if tool["name"].startswith("kubernetes."):
        properties = schema.get("properties")
        if isinstance(properties, dict):
            properties.pop("_context", None)
        required = schema.get("required")
        if isinstance(required, list):
            schema["required"] = [name for name in required if name != "_context"]
    return {"name": tool["name"], "description": tool.get("description") or "", "inputSchema": schema}


class McpClient:
    """把 Go 的只读工具发布为 kubernetes.*，仅使用配置的上游地址和凭据。"""

    def __init__(self, endpoint: str, token: str, client: httpx.AsyncClient, *, timeout: float = MCP_TIMEOUT_SECONDS):
        self.endpoint = endpoint
        self.token = token
        self.client = client
        self._id = 0
        self.timeout = timeout
        self._slots = asyncio.Semaphore(4)
        self._initialize_lock = asyncio.Lock()
        self._initialized = False

    async def list_tools(self) -> list[dict]:
        return [model_tool(tool) for tool in await self.catalog()]

    async def catalog(self) -> list[dict]:
        try:
            async with asyncio.timeout(self.timeout):
                await self._initialize()
                tools = []
                names = set()
                cursors = set()
                cursor = None
                for _ in range(MAX_TOOL_PAGES):
                    listed = await self._rpc("tools/list", {} if cursor is None else {"cursor": cursor})
                    items = listed.get("tools")
                    if not isinstance(items, list):
                        raise McpError("MCP 工具目录格式无效")
                    for item in items:
                        if not isinstance(item, dict):
                            raise McpError("MCP 工具目录包含无效条目")
                        name = item.get("name")
                        if not isinstance(name, str) or name not in KUBERNETES_TOOLS:
                            continue
                        if not isinstance(item.get("inputSchema"), dict):
                            raise McpError("MCP 工具缺少参数 schema")
                        if name in names:
                            continue
                        names.add(name)
                        tools.append({**item, "name": f"kubernetes.{name}"})
                        if len(tools) > MAX_TOOLS:
                            raise McpError("MCP 工具目录超过数量上限")
                    cursor = listed.get("nextCursor")
                    if not cursor:
                        return tools
                    if not isinstance(cursor, str) or cursor in cursors:
                        raise McpError("MCP 工具目录分页游标无效")
                    cursors.add(cursor)
                raise McpError("MCP 工具目录超过分页上限")
        except TimeoutError as exc:
            raise McpError("MCP 工具目录请求超时") from exc

    async def call_tool(self, name: str, arguments: dict) -> str:
        result = await self.call_result(name, arguments)
        content = result.get("content") or []
        parts = [part["text"] for part in content
                 if isinstance(part, dict) and isinstance(part.get("text"), str)]
        if not parts and "structuredContent" in result:
            parts.append(json.dumps(result["structuredContent"], ensure_ascii=False))
        text = bounded_text("\n".join(parts))
        if result.get("isError"):
            raise McpError(text or "MCP 工具执行失败，未返回说明")
        return text

    async def call_result(self, name: str, arguments: dict) -> dict:
        if not isinstance(name, str) or name not in MCP_TOOL_NAMES:
            raise McpError("没有权限调用该工具")
        if not isinstance(arguments, dict):
            raise McpError("MCP 工具参数必须是对象")
        try:
            async with asyncio.timeout(self.timeout):
                await self._initialize()
                result = await self._rpc("tools/call", {"name": MCP_TOOL_NAMES[name], "arguments": arguments})
                if not isinstance(result.get("content"), list) or not isinstance(result.get("isError", False), bool):
                    raise McpError("MCP 工具结果格式无效")
                return result
        except TimeoutError as exc:
            raise McpError("MCP 工具请求超时") from exc

    async def _initialize(self):
        if self._initialized:
            return
        async with self._initialize_lock:
            if self._initialized:
                return
            result = await self._rpc("initialize", {
                "protocolVersion": "2025-11-25", "capabilities": {},
                "clientInfo": {"name": "alertflow-main-agent", "version": "0.1.0"},
            })
            if result.get("protocolVersion") not in SUPPORTED_PROTOCOLS:
                raise McpError("MCP 服务未协商受支持的协议版本")
            await self._send({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}, notification=True)
            self._initialized = True

    async def _rpc(self, method: str, params: dict) -> dict:
        self._id += 1
        request_id = self._id
        body = await self._send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
        if not isinstance(body, dict) or body.get("jsonrpc") != "2.0" or body.get("id") != request_id:
            raise McpError("MCP 响应与请求不匹配")
        error = body.get("error")
        if error:
            message = error.get("message") if isinstance(error, dict) else "请求被拒绝"
            raise McpError(bounded_text(f"MCP 请求失败：{message or '请求被拒绝'}", 2000))
        result = body.get("result")
        if not isinstance(result, dict):
            raise McpError("MCP 响应缺少有效结果")
        return result

    async def _send(self, body: dict, *, notification: bool = False):
        try:
            async with self._slots:
                async with self.client.stream("POST", self.endpoint, headers={
                    "Authorization": f"Bearer {self.token}", "Accept": "application/json, text/event-stream",
                }, json=body, timeout=self.timeout, follow_redirects=False) as response:
                    if not 200 <= response.status_code < 300:
                        raise McpError(f"MCP HTTP 请求失败（{response.status_code}）")
                    data = bytearray()
                    async for chunk in response.aiter_bytes():
                        if len(data) + len(chunk) > MAX_RESPONSE_BYTES:
                            raise McpError("MCP 响应超过大小上限")
                        data.extend(chunk)
        except httpx.TimeoutException as exc:
            raise McpError("MCP HTTP 请求超时") from exc
        except httpx.RequestError as exc:
            raise McpError("MCP 服务暂时无法连接") from exc
        if notification:
            return None
        try:
            return json.loads(data)
        except (ValueError, UnicodeError) as exc:
            raise McpError("MCP 服务返回了无效 JSON") from exc
