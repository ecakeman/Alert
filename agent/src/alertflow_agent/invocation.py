import asyncio
import json
import uuid

import httpx

NAMESPACE = uuid.UUID("6f0c1a4e-1b3a-4b8e-9c1a-0000000000aa")
SKILL = "knowledge-retrieval"
TOP_K = 8


def invocation_id_for(task_id: str) -> str:
    return str(uuid.uuid5(NAMESPACE, task_id))


def _payload(state: dict) -> dict:
    # 远端按整个 DataPart 的内容识别重复请求；重试已有 task 时保持原有序列化。
    records = (state.get("timeline_records") or [])[:4]
    service = state.get("service_name") or ""
    facts = [str(record.get("content") or "").strip()[:300] for record in records]
    query = "\n".join(filter(None, [str(service).strip(), *facts])) or "故障现象"
    return {
        "schemaVersion": "1.0", "invocationId": invocation_id_for(state["task_id"]), "skill": SKILL,
        "knowledgeSpaceIds": ["operations-manual"], "query": query,
        "context": {"serviceName": service, "episodeSummary": "",
                    "knownFacts": [str(record.get("content"))[:300] for record in records]},
        "constraints": {"topK": TOP_K, "requireCitations": True},
    }


class KnowledgeClient:
    """读取固定知识服务的 Agent Card，用一次非流式 A2A 请求检索带出处的原文。"""

    def __init__(self, base_url: str, token: str, client: httpx.AsyncClient, *, timeout: float = 30):
        self.base_url, self.token, self.client = base_url, token, client
        self.timeout = timeout
        self._slots = asyncio.Semaphore(4)

    async def _request(self, method: str, url: httpx.URL, **kwargs) -> dict:
        async with self.client.stream(method, url, follow_redirects=False, timeout=self.timeout, **kwargs) as response:
            if not 200 <= response.status_code < 300:
                raise RuntimeError(f"知识服务 HTTP 请求失败（{response.status_code}）")
            data = bytearray()
            async for chunk in response.aiter_bytes():
                if len(data) + len(chunk) > 1 << 20:
                    raise RuntimeError("知识服务响应超过大小上限")
                data.extend(chunk)
        try:
            parsed = json.loads(data)
        except (ValueError, UnicodeError, RecursionError) as exc:
            raise RuntimeError("知识服务返回了无效 JSON") from exc
        if not isinstance(parsed, dict):
            raise RuntimeError("知识服务响应必须是对象")
        return parsed

    async def invoke(self, state: dict) -> dict:
        if not self.base_url or not self.token:
            raise RuntimeError("知识服务未配置地址或凭据")
        try:
            async with asyncio.timeout(self.timeout), self._slots:
                base = httpx.URL(self.base_url.rstrip("/") + "/")
                if base.scheme not in ("http", "https") or not base.host or base.userinfo or base.query or base.fragment:
                    raise RuntimeError("知识服务地址无效")
                card = await self._request("GET", base.join(".well-known/agent-card.json"))
                skills = card.get("skills")
                if not isinstance(skills, list) or not any(isinstance(s, dict) and s.get("id") == SKILL for s in skills):
                    raise RuntimeError("知识服务未声明 knowledge-retrieval 能力")
                interfaces = card.get("supportedInterfaces")
                address = next((item["url"] for item in interfaces if isinstance(item, dict)
                                and item.get("protocolBinding") == "JSONRPC" and isinstance(item.get("url"), str)
                                and item["url"]), None) if isinstance(interfaces, list) else None
                if not address:
                    raise RuntimeError("知识服务未声明 JSONRPC 接口")
                endpoint = base.join(address)
                if ((endpoint.scheme, endpoint.host, endpoint.port) != (base.scheme, base.host, base.port)
                        or endpoint.userinfo or endpoint.fragment):
                    raise RuntimeError("知识服务接口不属于配置的服务地址")
                payload = _payload(state)
                request_id = payload["invocationId"]
                body = {"jsonrpc": "2.0", "id": request_id, "method": "message/send",
                        "params": {"message": {"messageId": request_id, "role": "ROLE_USER",
                                              "parts": [{"data": payload}]}}}
                rpc = await self._request("POST", endpoint, json=body, headers={
                    "Authorization": f"Bearer {self.token}", "X-Knowledge-Timeout-Ms": str(int(self.timeout * 1000)),
                })
                return _retrieval_result(rpc, request_id)
        except (TimeoutError, httpx.TimeoutException) as exc:
            raise RuntimeError("知识服务请求超时") from exc
        except httpx.RequestError as exc:
            raise RuntimeError("知识服务暂时无法连接") from exc
        except httpx.InvalidURL as exc:
            raise RuntimeError("知识服务地址无效") from exc


def _retrieval_result(rpc: dict, request_id: str) -> dict:
    if rpc.get("jsonrpc") != "2.0" or rpc.get("id") != request_id or "error" in rpc:
        raise RuntimeError("知识服务 A2A 调用失败或响应标识不匹配")
    envelope = rpc.get("result")
    message = envelope.get("message") if isinstance(envelope, dict) else None
    parts = message.get("parts") if isinstance(message, dict) else None
    if isinstance(parts, list):
        for part in parts:
            result = part.get("data") if isinstance(part, dict) else None
            if not isinstance(result, dict) or result.get("schemaVersion") != "knowledge-retrieval-result-v1":
                continue
            hits = result.get("results")
            if result.get("invocationId") != request_id or not isinstance(hits, list) or len(hits) > TOP_K:
                break
            for hit in hits:
                if not isinstance(hit, dict) or not all(isinstance(hit.get(key), str) and hit[key].strip()
                        for key in ("documentId", "documentVersionId", "chunkId", "title", "content")):
                    raise RuntimeError("知识服务命中缺少原文或引用来源")
            return result
    raise RuntimeError("知识服务返回了无效的检索结果")
