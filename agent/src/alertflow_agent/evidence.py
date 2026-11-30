import json
from urllib.parse import quote

from alertflow_agent.schemas import DiagnosisClaim, DiagnosisReport, EvidenceSource


LIVE_SOURCES = {"timeline", "mcp"}
_KINDS = {"observation": "观察", "hypothesis": "待验证线索", "conclusion": "结论"}
_EXCERPT_CHARS = 1500


def _id(kind: str, *parts: str) -> str:
    return kind + ":" + "/".join(quote(part, safe="") for part in parts)


def _excerpt(value) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    return text[:_EXCERPT_CHARS]


def collect_sources(state: dict) -> list[EvidenceSource]:
    sources: dict[str, EvidenceSource] = {}
    for item in state.get("timeline_records") or []:
        record_id = item.get("record_id")
        if record_id:
            record_type = item.get("record_type", "")
            key = _id("timeline", record_type, record_id)
            sources[key] = EvidenceSource(id=key, kind="timeline", record_id=record_id,
                label={"APP_EVENT": "应用上报", "MONITOR_POINT": "监控采样"}.get(record_type, "时间轴记录"),
                observed_at=item.get("event_time"), excerpt=_excerpt(item.get("content") or {}))
    for n, item in enumerate(state.get("mcp_results") or [], 1):
        if not item.get("error") and item.get("text"):
            key = _id("mcp", state["task_id"], str(state["execution_generation"]), str(n))
            sources[key] = EvidenceSource(id=key, kind="mcp", label=item["name"], excerpt=_excerpt(item["text"]))
    for hit in state.get("search_hits") or []:
        if hit.get("fd_id"):
            key = _id("history", hit["fd_id"])
            sources[key] = EvidenceSource(id=key, kind="history", fd_id=hit["fd_id"],
                label=hit.get("summary") or "历史案例", excerpt=_excerpt(hit.get("matched_content") or hit.get("summary") or ""))
    for hit in state.get("knowledge_results") or []:
        document, version, chunk = (hit.get(k) for k in ("documentId", "documentVersionId", "chunkId"))
        if document and version and chunk and hit.get("content") and hit.get("title"):
            key = _id("document", document, version, chunk)
            sources[key] = EvidenceSource(id=key, kind="document", label=hit["title"], excerpt=_excerpt(hit["content"]),
                document_id=document, document_version_id=version, chunk_id=chunk,
                section_path=hit.get("sectionPath"), page=hit.get("page"))
    return list(sources.values())


def available_sources(state: dict) -> list[EvidenceSource]:
    previous = state.get("previous_report") or {}
    sources = {item["id"]: EvidenceSource.model_validate(item) for item in previous.get("evidence") or []}
    sources.update((src.id, src) for src in collect_sources(state))
    return list(sources.values())


def retrieval_unknowns(state: dict) -> list[str]:
    unknowns = []
    if state.get("mcp_error"):
        unknowns.append(str(state["mcp_error"]))
    unknowns.extend(str(item.get("text") or "MCP 取证未完成")[:1000]
                    for item in state.get("mcp_results") or [] if item.get("error"))
    if state.get("knowledge_error"):
        unknowns.append(f"知识检索未完成：{state['knowledge_error']}")
    elif state.get("knowledge_called") and not state.get("knowledge_results"):
        unknowns.append("本次知识检索未命中可引用的文档。")
    if state.get("timeline_called") and not state.get("timeline_records"):
        unknowns.append("本批次时间轴没有返回记录。")
    return unknowns


def scripted_claims(sources: list[EvidenceSource]) -> list[DiagnosisClaim]:
    claims = []
    for src in sources:
        snippet = src.excerpt[:220]
        if src.kind == "document":
            text = f"待核对《{src.label}》中的描述是否适用于本次故障：{snippet}"
            why = "这段文字来自检索到的指定文档版本，需要与当前现场核对。"
        elif src.kind == "history":
            text = f"待比对历史故障“{src.label}”与本次故障的表现。"
            why = "相似案例可以提示排查方向，无法单独证明本次原因。"
        else:
            text = f"{src.label}记录了：{snippet}"
            why = "直接摘自本次时间轴记录。" if src.kind == "timeline" else "直接摘自本轮只读工具的返回。"
        claims.append(DiagnosisClaim(kind="observation" if src.kind in LIVE_SOURCES else "hypothesis",
                                     text=text, evidence_ids=[src.id], rationale=why))
    return claims


def finalize_report(raw: dict, state: dict) -> DiagnosisReport:
    # 实际证据只能来自工具；即使模型返回同名 evidence，也不能替换原文。
    sources = available_sources(state)
    report = DiagnosisReport.model_validate({**raw, "evidence": sources})
    catalog = {src.id: src for src in sources}
    claims = []
    gaps = retrieval_unknowns(state)
    for claim in report.claims:
        if not claim.evidence_ids or any(ref not in catalog for ref in claim.evidence_ids):
            gaps.append(f"判断缺少可追溯的出处：{claim.text}")
        elif not claim.rationale.strip():
            gaps.append(f"尚未说明判断与材料的关系：{claim.text}")
        elif claim.kind != "hypothesis" and not any(catalog[ref].kind in LIVE_SOURCES for ref in claim.evidence_ids):
            gaps.append(f"判断只有参考资料，仍需本次现场证据：{claim.text}")
        else:
            claims.append(claim)
    # 兼容旧版模型输出：有现成记录就呈现记录；没有证据的文字不会成为事实。
    rejected = len(claims) != len(report.claims)
    observed = {c.text for c in claims if c.kind in {"observation", "conclusion"}}
    missing = [text for text in report.observations if text not in observed]
    gaps.extend(f"未注明现场出处，待核实：{text}" for text in missing)
    if not observed:
        claims.extend(scripted_claims([src for src in sources if src.kind in LIVE_SOURCES]))
    if rejected or missing or not observed:
        subject = state.get("service_name") or "服务"
        first = next((c.text for c in claims if c.kind in {"observation", "conclusion"}), "尚无带现场出处的判断")
        report.summary = f"{subject}：{first}。"
    report.claims = claims
    report.observations = list(dict.fromkeys(c.text for c in claims if c.kind in {"observation", "conclusion"}))
    report.hypotheses = list(dict.fromkeys([*(c.text for c in claims if c.kind == "hypothesis"), *report.hypotheses]))
    report.unknowns = list(dict.fromkeys([*report.unknowns, *gaps]))
    return report


def render_findings(report: DiagnosisReport, current_sources: list[EvidenceSource], previous: dict) -> str:
    # 嵌入内容可能是多行日志或 Markdown 文档；引用而非拼进调查文档的标题层级。
    def line(value: str) -> str:
        return " ".join(value.splitlines())

    rows = ["**证据**"]
    for src in current_sources:
        location = [src.observed_at, src.section_path, src.page]
        where = " · ".join(line(str(part)) for part in location if part is not None)
        rows.append(f"- [{src.id}] {line(src.label)}{' · ' + where if where else ''}：{line(src.excerpt)}")
    if not current_sources:
        rows.append("- 本轮没有可引用的材料。")
    current_ids = {src.id for src in current_sources}
    previous_claims = previous.get("claims") or []
    findings = [c for c in report.claims if current_ids.intersection(c.evidence_ids) or c.model_dump() not in previous_claims]
    if findings:
        rows.extend(["", "**判断及依据**"])
        for claim in findings:
            refs = "、".join(claim.evidence_ids)
            rows.append(f"- {_KINDS[claim.kind]}：{line(claim.text)}（{line(claim.rationale)}；{refs}）")
    if report.unknowns:
        rows.extend(["", "**本轮未确认**", *[f"- {line(text)}" for text in report.unknowns]])
    return "\n".join(rows)
