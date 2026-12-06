import asyncio
import contextlib
import copy
import logging
import os
import signal
from datetime import datetime, timezone

import grpc
import httpx
import asyncmy
from google.protobuf.json_format import MessageToDict
from langgraph.checkpoint.mysql.asyncmy import AsyncMySaver

from alertflow_agent.artifacts import read_artifact
from alertflow_agent.db import connect, connection_options
from alertflow_agent.fault_vectors import FaultVectors
from alertflow_agent.fd import existing_job, index_job, save_fault_document, search_faults
from alertflow_agent.gen.alertflow.agent.v1 import agent_pb2, agent_pb2_grpc
from alertflow_agent.http_app import create_app
from alertflow_agent.invocation import KnowledgeClient
from alertflow_agent.mcp_client import MCP_TOOL_NAMES, McpClient, bounded_text
from alertflow_agent.mcp_gateway import McpGateway
from alertflow_agent.receipts import (
    accept_task, advisory_lock, advisory_unlock, mark_finished, mark_running, pending_completion,
    prepare_completion, unfinished,
)
from alertflow_agent.workflow import ArchiveModel, model_from_env, run_archive, run_diagnosis

RPC_TIMEOUT = 30

LOGGER = logging.getLogger(__name__)


class TaskRejected(RuntimeError):
    """Go has declined this execution or its callback."""


def _int_env(name: str, default: int) -> int:
    raw = os.environ.get(name, "")
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value > 0 else default


async def _mcp_catalog(client) -> tuple[list[dict], str]:
    if client is None:
        return [], ""
    try:
        return await client.list_tools(), ""
    except Exception as exc:
        return [], bounded_text(f"MCP 工具目录不可用：{exc}；本轮继续使用其他诊断材料", 2000)


class SystemClient:
    def __init__(self, stub, db, vectors=None):
        self.stub = stub
        self.db = db
        self.fault_job = None
        self.vectors = vectors if vectors is not None else FaultVectors()
        self.invocation = None
        self.mcp = None

    async def invoke_knowledge(self, state):
        if self.invocation is None:
            raise RuntimeError("knowledge agent is not configured")
        return await self.invocation.invoke(state)

    async def call_mcp(self, state, action):
        name = action.get("name")
        try:
            if self.mcp is None:
                raise ValueError("MCP Gateway 未配置")
            if not isinstance(name, str) or name not in MCP_TOOL_NAMES or not any(
                    isinstance(tool, dict) and tool.get("name") == name for tool in state.get("mcp_tools") or []):
                raise ValueError("只能调用本轮工具目录中的工具")
            arguments = action.get("arguments", {})
            if not isinstance(arguments, dict):
                raise ValueError("工具 arguments 必须是对象")
            arguments = copy.deepcopy(arguments)
            arguments["_context"] = {
                "task_id": state["task_id"], "episode_id": state["episode_id"],
                "execution_generation": int(state["execution_generation"]),
                "input_version": int(state["input_version_to"]),
            }
            text = await self.mcp.call_tool(name, arguments)
            return {"name": name, "text": bounded_text(text), "error": False}
        except Exception as exc:
            return {"name": name, "text": bounded_text(f"MCP 取证失败：{exc}", 4000), "error": True}

    async def get_input(self, task: dict):
        return await self.stub.GetEpisodeInput(agent_pb2.GetEpisodeInputRequest(
            task_id=task["task_id"], episode_id=task["episode_id"],
            target_input_version=int(task.get("input_version_to") or 0),
            execution_generation=int(task["execution_generation"]),
        ), timeout=RPC_TIMEOUT)

    async def query_timeline(self, state, parsed):
        response = await self.stub.QueryTimeline(agent_pb2.QueryTimelineRequest(
            task_id=state["task_id"], episode_id=state["episode_id"],
            target_input_version=int(state["input_version_to"]),
            execution_generation=int(state["execution_generation"]),
            start_time=_ts(parsed.start_time), end_time=_ts(parsed.end_time),
            monitor_point_ids=parsed.monitor_point_ids, app_event_ids=parsed.app_event_ids,
        ), timeout=RPC_TIMEOUT)
        records = []
        for rec in response.records:
            records.append({
                "record_type": rec.record_type, "record_id": rec.record_id,
                "event_time": rec.event_time.ToDatetime(timezone.utc).isoformat(),
                "received_at": rec.received_at.ToDatetime(timezone.utc).isoformat(),
                "source": rec.source, "content": MessageToDict(rec.content),
            })
        return records

    async def search_faults(self, state, query: str):
        return await search_faults(self.db, state["service_id"], query, vectors=self.vectors)

    async def register_artifact(self, state, artifact_type: str, version: int, content_type: str, content_hash: str):
        kind = agent_pb2.ARTIFACT_TYPE_DIAGNOSIS_REPORT if artifact_type == "DIAGNOSIS_REPORT" else agent_pb2.ARTIFACT_TYPE_INVESTIGATION
        response = await self.stub.RegisterArtifact(agent_pb2.RegisterArtifactRequest(
            task_id=state["task_id"], episode_id=state["episode_id"], artifact_type=kind,
            execution_generation=int(state["execution_generation"]), artifact_version=int(version),
            storage_key=f"{state['episode_id']}/{artifact_type}", content_type=content_type, content_hash=content_hash,
        ), timeout=RPC_TIMEOUT)
        if not response.registered:
            raise RuntimeError("artifact registration rejected")

    async def save_fault(self, task, investigation, report, index):
        self.fault_job = await save_fault_document(
            self.db, task["episode_id"], task["service_id"], investigation, report, index,
            task_id=task["task_id"], generation=task["execution_generation"], vectors=self.vectors,
        )
        return self.fault_job.fd_id

    async def archive(self, model, task):
        # A previous execution may have committed the immutable input before losing the Chroma or gRPC reply.
        job = await existing_job(self.db, task['task_id'], task['execution_generation'])
        if job is None:
            await run_archive(model, self, task)
        else:
            self.fault_job = await index_job(self.db, task['task_id'], task['execution_generation'], job, self.vectors)
        job = self.fault_job
        response = await self.stub.RegisterFaultDocument(agent_pb2.RegisterFaultDocumentRequest(
            task_id=task["task_id"], episode_id=task["episode_id"],
            execution_generation=int(task["execution_generation"]), fd_id=job.fd_id, content_hash=job.content_hash,
            index_revision=job.index_revision,
        ), timeout=RPC_TIMEOUT)
        if not response.registered:
            raise RuntimeError(response.message or "fault document registration rejected")
        return job.fd_id

    async def started(self, task):
        ack = await self.stub.ReportTaskStarted(agent_pb2.ReportTaskStartedRequest(
            task_id=task["task_id"], episode_id=task["episode_id"], execution_generation=int(task["execution_generation"]),
        ), timeout=RPC_TIMEOUT)
        if not ack.accepted:
            raise TaskRejected(ack.message or "start rejected")

    async def heartbeat(self, task):
        ack = await self.stub.HeartbeatTask(agent_pb2.HeartbeatTaskRequest(
            task_id=task["task_id"], episode_id=task["episode_id"], execution_generation=int(task["execution_generation"]),
        ), timeout=RPC_TIMEOUT)
        if not ack.accepted:
            raise TaskRejected(ack.message or "heartbeat rejected")

    async def complete(self, task, outcome: str, processed: int = 0, fd_id: str = "", error: str = ""):
        kind = agent_pb2.AGENT_TASK_TYPE_ARCHIVE if task["task_type"] == "ARCHIVE" else agent_pb2.AGENT_TASK_TYPE_DIAGNOSIS
        # Go 侧 last_error_code 为 varchar(100)，这里拆分为短错误码与完整错误信息，避免回调被 SQL 拒绝。
        error_code = (error.split(":", 1)[0].strip() or "AGENT_ERROR")[:100]
        ack = await self.stub.CompleteTask(agent_pb2.CompleteTaskRequest(
            task_id=task["task_id"], episode_id=task["episode_id"], task_type=kind,
            execution_generation=int(task["execution_generation"]), outcome=outcome,
            processed_input_version=int(processed), fd_id=fd_id, error_code=error_code, error_message=error[:400],
        ), timeout=RPC_TIMEOUT)
        if not ack.accepted:
            raise TaskRejected(ack.message or "complete rejected")


def _ts(value: datetime):
    from google.protobuf.timestamp_pb2 import Timestamp
    stamp = Timestamp()
    stamp.FromDatetime(value.astimezone(timezone.utc))
    return stamp


class AgentRuntime:
    def __init__(self, dsn: str, go_target: str, *, max_concurrent: int | None = None, queue_capacity: int | None = None,
                 http_client: httpx.AsyncClient | None = None):
        self.dsn = dsn
        self.go_target = go_target
        self.max_concurrent = max_concurrent or _int_env("AGENT_MAX_CONCURRENT_TASKS", 4)
        self.queue_capacity = queue_capacity or _int_env("AGENT_TASK_QUEUE_CAPACITY", 128)
        self.http_client = http_client
        self.owns_http_client = http_client is None
        self.model = None
        self.archive_model = None
        self.checkpointer = None
        self.pool = None
        self.checkpoint_pool = None
        self.vectors = FaultVectors()
        self.queue: asyncio.Queue | None = None
        self.known: set[str] = set()
        self.lock = asyncio.Lock()
        self.workers: list[asyncio.Task] = []
        self.recovery_task: asyncio.Task | None = None
        self.channel = None
        self.grpc = None
        self.initialized = False
        self.grpc_started = False
        self.workers_started = False
        self.closing = False

    async def start(self, *, grpc_addr: str | None = None, serve_grpc: bool = True, start_recovery: bool = True):
        if self.http_client is None:
            self.http_client = httpx.AsyncClient(timeout=60)
        self.model = model_from_env(self.http_client)
        self.archive_model = ArchiveModel(self.http_client)
        self.pool = await asyncmy.create_pool(minsize=1, maxsize=max(4, self.max_concurrent), **connection_options(self.dsn))
        await self._open_checkpointer()
        self.queue = asyncio.Queue(maxsize=self.queue_capacity)
        self.channel = grpc.aio.insecure_channel(self.go_target)
        self.knowledge_enabled = os.environ.get("ALERTFLOW_KNOWLEDGE_ENABLED", "").lower() == "true"
        self.invocation_client = KnowledgeClient(os.environ.get("KNOWLEDGE_A2A_URL", ""),
                                                 os.environ.get("KNOWLEDGE_A2A_TOKEN", ""),
                                                 self.http_client) if self.knowledge_enabled else None
        mcp_endpoint = os.environ.get("ALERTFLOW_K8S_MCP_ENDPOINT", "")
        mcp_token = os.environ.get("ALERTFLOW_K8S_MCP_TOKEN", "")
        self.mcp_client = McpClient(mcp_endpoint, mcp_token, self.http_client) if mcp_endpoint and mcp_token else None
        self.mcp_gateway = McpGateway(self.mcp_client, os.environ.get("ALERTFLOW_MAIN_MCP_TOKEN", ""),
                                      os.environ.get("KNOWLEDGE_AGENT_MCP_TOKEN", ""))
        for _ in range(self.max_concurrent):
            self.workers.append(asyncio.create_task(self._worker()))
        self.workers_started = True
        if serve_grpc:
            self.grpc = grpc.aio.server()
            agent_pb2_grpc.add_AgentExecutionServiceServicer_to_server(ExecutionService(self), self.grpc)
            self.bound_port = self.grpc.add_insecure_port(grpc_addr or os.environ.get("AGENT_GRPC_ADDR", "0.0.0.0:9000"))
            await self.grpc.start()
            self.grpc_started = True
        else:
            self.grpc_started = True
        if start_recovery:
            self.recovery_task = asyncio.create_task(self._recover_loop())
        self.initialized = True
        LOGGER.info('MySQL task and checkpoint stores initialized. Chroma connectivity is checked on each fault search or archive')

    async def _open_checkpointer(self):
        self.checkpoint_pool = await asyncmy.create_pool(minsize=1, maxsize=max(4, self.max_concurrent),
                                                        **connection_options(self.dsn))
        self.checkpointer = AsyncMySaver(self.checkpoint_pool)
        async with self.pool.acquire() as guard:
            key = await advisory_lock(guard, 'checkpoint-schema-migration')
            try:
                await self.checkpointer.setup()
            finally:
                await advisory_unlock(guard, key)

    async def readiness(self, http_ready: bool) -> tuple[bool, str]:
        if self.closing:
            return False, "shutting down"
        if not self.initialized:
            return False, "runtime not initialized"
        if not http_ready:
            return False, "http not ready"
        if not self.grpc_started:
            return False, "grpc not started"
        if not self.workers_started:
            return False, "workers not started"
        try:
            async with asyncio.timeout(2), self.pool.acquire() as conn:
                async with conn.cursor() as cur:
                    await cur.execute("SELECT 1")
                    await cur.fetchone()
        except Exception:
            return False, "database unavailable"
        return True, ""

    async def submit(self, task: dict) -> dict:
        if self.closing:
            return {"accepted": False, "duplicate": False, "status": "", "message": "shutting down"}
        async with self.pool.acquire() as conn:
            result = await accept_task(conn, task)
        if result.get("accepted") and not result.get("duplicate"):
            task["thread_id"] = result["thread_id"]
            queued = await self.enqueue(task)
            if not queued:
                result["message"] = "queued for recovery"
        return result

    async def enqueue(self, task: dict) -> bool:
        async with self.lock:
            if task["task_id"] in self.known:
                return False
            self.known.add(task["task_id"])
        try:
            self.queue.put_nowait(task)
        except asyncio.QueueFull:
            async with self.lock:
                self.known.discard(task["task_id"])
            return False
        return True

    async def _worker(self):
        while True:
            task = await self.queue.get()
            try:
                if task is None:
                    return
                await self.execute(task)
            except Exception:
                LOGGER.exception("task %s will be recovered from its receipt", task["task_id"])
            finally:
                if task is not None:
                    async with self.lock:
                        self.known.discard(task["task_id"])
                self.queue.task_done()

    async def _heartbeat_loop(self, client, task):
        """真实模型推理可能持续数十秒，期间周期续租，避免执行租约过期。"""
        while True:
            await asyncio.sleep(10)
            try:
                await client.heartbeat(task)
            except (asyncio.CancelledError, TaskRejected):
                raise
            except Exception:
                continue

    async def _run_task(self, client, task):
        snap = await client.get_input(task)
        task["service_id"] = snap.service_id
        if task["task_type"] == "ARCHIVE":
            fd_id = await client.archive(self.archive_model, task)
            return {"outcome": "SUCCEEDED", "fd_id": fd_id}
        task["service_name"] = snap.service_name
        task["episode_started_at"] = snap.episode_started_at.ToDatetime(timezone.utc).isoformat()
        task["knowledge_enabled"] = self.knowledge_enabled
        task["mcp_tools"], task["mcp_error"] = await _mcp_catalog(self.mcp_client)
        await run_diagnosis(self.model, client, task, self.checkpointer)
        return {"outcome": "SUCCEEDED", "processed": int(task.get("input_version_to") or 0)}

    async def _run_with_lease(self, client, task):
        await client.started(task)
        await client.heartbeat(task)
        heartbeat = asyncio.create_task(self._heartbeat_loop(client, task))
        work = asyncio.create_task(self._run_task(client, task))
        try:
            done, _ = await asyncio.wait((heartbeat, work), return_when=asyncio.FIRST_COMPLETED)
            if heartbeat in done:
                await heartbeat
            return await work
        finally:
            heartbeat.cancel()
            work.cancel()
            await asyncio.gather(heartbeat, work, return_exceptions=True)

    async def execute(self, task: dict):
        task_id, generation = task["task_id"], task["execution_generation"]
        conn = await connect(self.dsn)
        key = None
        try:
            key = await advisory_lock(conn, task["thread_id"])
            if not await mark_running(conn, task_id, generation):
                return
            client = SystemClient(agent_pb2_grpc.SystemGatewayServiceStub(self.channel), conn, self.vectors)
            client.invocation = self.invocation_client
            client.mcp = self.mcp_client
            result = await pending_completion(conn, task_id, generation)
            if result is None:
                try:
                    result = await self._run_with_lease(client, task)
                except TaskRejected as exc:
                    await mark_finished(conn, task_id, generation, "FAILED", {"error": str(exc)}, "NOT_SENT")
                    return
                except Exception as exc:
                    LOGGER.exception("task %s failed", task_id)
                    result = {"outcome": "RETRYABLE_FAILURE", "error": f"{type(exc).__name__}: {exc}"[:400]}
                if not await prepare_completion(conn, task_id, generation, result):
                    return

            # A transport error leaves the intent recoverable. A replacement process sends the same callback.
            try:
                await client.complete(task, **result)
            except TaskRejected as exc:
                await mark_finished(conn, task_id, generation, "FAILED", {**result, "rejection": str(exc)}, "SENT")
                return
            status = "COMPLETED" if result["outcome"] == "SUCCEEDED" else "FAILED"
            await mark_finished(conn, task_id, generation, status, result, "CONFIRMED")
        finally:
            if key is not None:
                with contextlib.suppress(Exception):
                    await advisory_unlock(conn, key)
            conn.close()

    async def recover_once(self):
        async with self.pool.acquire() as conn:
            rows = await unfinished(conn)
        for row in rows:
            row["thread_id"] = row.get("thread_id") or f"diagnosis:{row['episode_id']}"
            try:
                await self.enqueue(row)
            except Exception:
                continue

    async def _recover_loop(self):
        while not self.closing:
            try:
                await asyncio.sleep(2)
                if self.closing:
                    return
                await self.recover_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                continue

    async def shutdown(self, timeout: float | None = None):
        self.closing = True
        if self.recovery_task is not None:
            self.recovery_task.cancel()
            try:
                await self.recovery_task
            except asyncio.CancelledError:
                pass
        if self.queue is not None:
            for _ in self.workers:
                try:
                    self.queue.put_nowait(None)
                except asyncio.QueueFull:
                    break
        if timeout is None:
            timeout = float(os.environ.get("AGENT_SHUTDOWN_TIMEOUT", "20"))
        if self.workers:
            done, pending = await asyncio.wait(self.workers, timeout=timeout)
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.wait(pending)
        if self.grpc is not None:
            await self.grpc.stop(5)
            self.grpc_started = False
        if self.channel is not None:
            await self.channel.close()
        if self.checkpoint_pool is not None:
            self.checkpoint_pool.close()
            await self.checkpoint_pool.wait_closed()
        if self.pool is not None:
            self.pool.close()
            await self.pool.wait_closed()
        if self.owns_http_client and self.http_client is not None:
            await self.http_client.aclose()


class ExecutionService(agent_pb2_grpc.AgentExecutionServiceServicer):
    def __init__(self, runtime: AgentRuntime):
        self.runtime = runtime

    async def SubmitTask(self, request, context):
        task = _task_from_request(request)
        result = await self.runtime.submit(task)
        return agent_pb2.SubmitTaskResponse(
            accepted=bool(result.get("accepted")), duplicate=bool(result.get("duplicate")),
            task_id=task["task_id"], receipt_status=result.get("status", ""), message=result.get("message", ""),
        )

    async def GetArtifact(self, request, context):
        kind = "DIAGNOSIS_REPORT" if request.artifact_type == agent_pb2.ARTIFACT_TYPE_DIAGNOSIS_REPORT else "INVESTIGATION"
        async with self.runtime.pool.acquire() as conn:
            row = await read_artifact(conn, request.episode_id, kind)
        if row is None:
            await context.abort(grpc.StatusCode.NOT_FOUND, "artifact not found")
        response = agent_pb2.GetArtifactResponse(
            artifact_type=request.artifact_type, version=row["version"], content_type=row["content_type"],
            content_text=row["content_text"] or "", content_hash=row["content_hash"],
        )
        if row["content_json"]:
            from google.protobuf.struct_pb2 import Struct
            struct = Struct()
            struct.update(row["content_json"])
            response.content_json.CopyFrom(struct)
        return response


def _task_from_request(request) -> dict:
    kind = "ARCHIVE" if request.task_type == agent_pb2.AGENT_TASK_TYPE_ARCHIVE else "DIAGNOSIS"
    points, events = [], []
    for notice in request.notifications:
        points.extend(notice.changed_monitor_point_ids)
        events.extend(notice.changed_app_event_ids)
    return {
        "task_id": request.task_id,
        "episode_id": request.episode_id,
        "task_type": kind,
        "execution_generation": request.execution_generation,
        "input_version_from": request.input_version_from or None,
        "input_version_to": request.input_version_to or None,
        "final_input_version": request.final_input_version or None,
        "monitor_point_ids": points,
        "app_event_ids": events,
    }


def _parse_addr(raw: str) -> tuple[str, int]:
    host, _, port = raw.rpartition(":")
    return host or "0.0.0.0", int(port or "8000")


async def serve():
    dsn = os.environ["ALERTFLOW_DATABASE_URL"]
    target = os.environ.get("ALERTFLOW_GRPC_TARGET", "127.0.0.1:9090")
    runtime = AgentRuntime(dsn, target)
    await runtime.start()
    import uvicorn
    app = create_app(runtime)
    host, port = _parse_addr(os.environ.get("AGENT_HTTP_ADDR", "0.0.0.0:8000"))
    config = uvicorn.Config(app, host=host, port=port, log_level="info")
    server = uvicorn.Server(config)
    server.install_signal_handlers = lambda: None
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    http_task = asyncio.create_task(server.serve())
    await stop.wait()
    runtime.closing = True
    server.should_exit = True
    await runtime.shutdown()
    await http_task


def main():
    logging.basicConfig(level=logging.WARNING)
    logging.getLogger('alertflow_agent').setLevel(logging.INFO)
    asyncio.run(serve())
