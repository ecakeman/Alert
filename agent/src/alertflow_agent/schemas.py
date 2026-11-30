from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class EvidenceSource(BaseModel):
    """运行时从现场或检索响应建立的出处；模型只能引用其 id。"""

    model_config = ConfigDict(extra="forbid")

    id: str
    kind: Literal["timeline", "mcp", "history", "document"]
    label: str
    excerpt: str
    record_id: str | None = None
    observed_at: str | None = None
    fd_id: str | None = None
    document_id: str | None = None
    document_version_id: str | None = None
    chunk_id: str | None = None
    section_path: list[str] | str | None = None
    page: int | str | None = None


class DiagnosisClaim(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["observation", "hypothesis", "conclusion"]
    text: str = Field(min_length=1)
    evidence_ids: list[str] = Field(default_factory=list)
    rationale: str = Field(default="", description="这组材料为何支持该判断，或还有什么需要核对")


class DiagnosisReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    summary: str = Field(description="当前故障的整体判断")
    observations: list[str] = Field(default_factory=list, description="已确认的客观表现")
    hypotheses: list[str] = Field(default_factory=list, description="可能原因及支持或削弱依据，保留确定程度")
    unknowns: list[str] = Field(default_factory=list, description="当前仍无法确认的信息")
    next_steps: list[str] = Field(default_factory=list, description="建议进一步检查或处理的方向")
    claims: list[DiagnosisClaim] = Field(default_factory=list)
    evidence: list[EvidenceSource] = Field(default_factory=list)


class FaultSearchIndex(BaseModel):
    model_config = ConfigDict(extra="forbid")

    summary: str = Field(description="整个故障历程的简要概括")
    symptoms: list[str] = Field(default_factory=list, description="服务实际出现的异常表现")
    observations: list[str] = Field(default_factory=list, description="调查中实际获取并确认的关键发现")
    diagnosis: list[str] = Field(default_factory=list, description="最终报告中有现场证据的结论")
    hypotheses: list[str] = Field(default_factory=list, description="尚待证实的解释或参考线索")
    unknowns: list[str] = Field(default_factory=list)
    claims: list[DiagnosisClaim] = Field(default_factory=list, description="引用归档报告内 evidence 的 id")

    @field_validator("symptoms", "observations", "diagnosis", "hypotheses", "unknowns", mode="before")
    @classmethod
    def coerce_text_list(cls, value):
        """模型偶尔把列表字段写成单个字符串，这里统一成列表，避免归档任务整单失败。"""
        if isinstance(value, str):
            text = value.strip()
            return [text] if text else []
        return value


class QueryTimelineInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    episode_id: str
    start_time: datetime
    end_time: datetime
    monitor_point_ids: list[str] = Field(default_factory=list)
    app_event_ids: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_range(self):
        if self.start_time.tzinfo is None or self.end_time.tzinfo is None:
            raise ValueError("查询时间必须包含时区")
        if self.end_time <= self.start_time:
            raise ValueError("end_time 必须晚于 start_time")
        return self


class SearchFaultsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=1)


class TimelineRecord(BaseModel):
    record_type: Literal["MONITOR_POINT", "APP_EVENT"]
    record_id: str
    event_time: datetime
    received_at: datetime
    source: str
    content: dict
