from datetime import datetime, timezone

from alertflow_agent.evidence import collect_sources, finalize_report
from alertflow_agent.schemas import FaultSearchIndex
from alertflow_agent.workflow import ArchiveModel, ScriptedModel, run_archive, run_diagnosis


def hit():
    return {"documentId": "orders/手册", "documentVersionId": "v2", "chunkId": "part:3", "title": "连接池排查",
            "page": 7, "sectionPath": ["排查", "连接"], "content": "同时检查等待队列与连接上限。"}


class Gateway:
    db = None

    async def query_timeline(self, state, parsed):
        record = parsed.app_event_ids[0]
        return [{"record_type": "APP_EVENT", "record_id": record, "event_time": state["episode_started_at"],
                 "content": {"health_status": "ABNORMAL" if record == "opened" else "NORMAL"}}]

    async def search_faults(self, state, query):
        return [{"fd_id": "case-17", "summary": "上次连接超时", "matched_content": "数据库升级期间出现超时。"}]

    async def invoke_knowledge(self, state):
        return {"results": [hit()]}

    async def register_artifact(self, *args):
        pass

    async def save_fault(self, task, investigation, report, index):
        self.archived = (investigation, report, index)
        return "archived"


async def test_two_input_batches_keep_observations_document_locators_and_archival_uncertainty(monkeypatch):
    import alertflow_agent.workflow as workflow

    artifacts = {}

    async def read(_db, _episode, kind):
        return artifacts.get(kind)

    async def write(_db, _episode, kind, fmt, text, data, task, generation, expected):
        artifacts[kind] = {"version": (expected or 0) + 1, "content_hash": kind, "content_type": fmt, "content_text": text,
                           "content_json": data, "updated_by_task_id": task, "execution_generation": generation}
        return artifacts[kind]

    monkeypatch.setattr(workflow, "read_artifact", read)
    monkeypatch.setattr(workflow, "write_artifact", write)
    monkeypatch.delenv("ALERTFLOW_LLM_API_KEY", raising=False)
    gw = Gateway()
    task = {"episode_id": "episode", "thread_id": "diagnosis:episode", "service_name": "orders",
            "execution_generation": 1, "input_version_from": 1, "input_version_to": 1,
            "episode_started_at": datetime.now(timezone.utc).isoformat(), "knowledge_enabled": True}
    await run_diagnosis(ScriptedModel(), gw, {**task, "task_id": "first", "app_event_ids": ["opened"]})
    second = {**task, "task_id": "second", "input_version_from": 2, "input_version_to": 2,
              "app_event_ids": ["recovered"], "knowledge_enabled": False}
    await run_diagnosis(ScriptedModel(), gw, second)
    investigation = artifacts["INVESTIGATION"]["content_text"]
    assert investigation.index("第 1 轮") < investigation.index("task:first") < investigation.index("第 2 轮")
    assert investigation.index("第 2 轮") < investigation.index("task:second") < investigation.index("# 阶段性认识")
    assert all(text in investigation for text in ("ABNORMAL", "NORMAL", "同时检查等待队列", "case-17"))
    async def already_stored(*_args):
        raise AssertionError("a completed round must not read later live data")
    gw.query_timeline = already_stored
    await run_diagnosis(ScriptedModel(), gw, second)
    assert investigation == artifacts["INVESTIGATION"]["content_text"]
    assert artifacts["DIAGNOSIS_REPORT"]["version"] == 2

    await run_archive(ArchiveModel(), gw, task)
    text, report, index = gw.archived
    assert text == investigation
    sources = {src["id"]: src for src in report["evidence"]}
    assert {s["record_id"] for s in sources.values() if s["kind"] == "timeline"} == {"opened", "recovered"}
    doc = next(s for s in sources.values() if s["kind"] == "document")
    assert (doc["label"], doc["document_id"], doc["document_version_id"], doc["chunk_id"], doc["page"],
            doc["section_path"], doc["excerpt"]) == ("连接池排查", "orders/手册", "v2", "part:3", 7, ["排查", "连接"], hit()["content"])
    assert all(c["rationale"] and set(c["evidence_ids"]) <= sources.keys() for c in report["claims"])
    assert any(doc["id"] in c["evidence_ids"] and c["kind"] == "hypothesis" for c in report["claims"])
    assert not any("上次连接超时" in s or hit()["content"] in s for s in report["observations"])
    assert not index.diagnosis and index.hypotheses == report["hypotheses"] and index.unknowns
    assert all(ref in sources for c in index.claims for ref in c.evidence_ids)


def test_source_validation_rejects_invented_evidence_and_document_only_conclusions():
    state = {"task_id": "task", "execution_generation": 1, "knowledge_results": [hit()],
             "mcp_results": [
                 {"name": "kubernetes.get_logs", "text": "first log", "error": False},
                 {"name": "kubernetes.get_logs", "text": "second log", "error": False},
                 {"name": "kubernetes.get_logs", "text": "log not available", "error": True},
             ]}
    log_a, log_b, doc = collect_sources(state)
    assert log_a.id != log_b.id
    raw = {
        "summary": "虚构的根因", "evidence": [{"id": "fabricated", "kind": "timeline", "label": "假", "excerpt": "假"}],
        "claims": [
            {"kind": "conclusion", "text": "文档没有证明现场发生了死锁", "evidence_ids": [doc.id], "rationale": "文档"},
            {"kind": "observation", "text": "伪造记录", "evidence_ids": ["fabricated"], "rationale": "工具"},
            {"kind": "conclusion", "text": "缺了引用", "rationale": "猜测"},
            {"kind": "hypothesis", "text": "未说明依据", "evidence_ids": [log_a.id]},
            {"kind": "conclusion", "text": "记录中同时有两段日志", "evidence_ids": [log_a.id, log_b.id], "rationale": "两次读取得到不同原文"},
        ],
    }
    report = finalize_report(raw, state)
    assert [c.kind for c in report.claims] == ["conclusion"]
    assert report.observations == ["记录中同时有两段日志"]
    assert "虚构的根因" not in report.summary
    assert all(s.id != "fabricated" for s in report.evidence)
    assert all(any(text in u for u in report.unknowns) for text in ("现场证据", "伪造记录", "缺了引用", "未说明依据", "log not available"))


def test_retrieval_failure_and_empty_result_never_confirm_a_cause():
    for state, message in [({"knowledge_error": "timeout"}, "timeout"), ({"knowledge_called": True}, "未命中")]:
        report = finalize_report({"summary": "尚待核查"}, state)
        assert not report.claims and not report.observations
        assert any(message in u for u in report.unknowns)


async def test_archive_extractor_cannot_upgrade_legacy_hypothesis(monkeypatch):
    import alertflow_agent.workflow as workflow

    async def read(_db, _episode, kind):
        if kind == "DIAGNOSIS_REPORT":
            return {"content_json": {"summary": "连接异常", "observations": ["应用上报超时"], "hypotheses": ["可能为 DNS"]}}
        return {"content_text": "复查网络"}

    class Extractor:
        def extract_index(self, investigation, report):
            return FaultSearchIndex(summary="DNS 已确定", diagnosis=["可能为 DNS"], symptoms=["DNS 已确定"])

    monkeypatch.setattr(workflow, "read_artifact", read)
    gw = Gateway()
    await run_archive(Extractor(), gw, {"episode_id": "e"})
    _, _, index = gw.archived
    assert index.summary == "连接异常" and index.symptoms == ["应用上报超时"]
    assert index.diagnosis == [] and index.hypotheses == ["可能为 DNS"]
