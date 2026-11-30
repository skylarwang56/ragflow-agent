from pydantic import BaseModel

from .enums import Decision, FindingKind, FindingResolution, FindingSeverity


class ReviewRecord(BaseModel):
    review_id: str
    object_id: str
    version: int
    content_hash: str
    decision: Decision
    reviewer: str
    decided_at: str
    note: str = ""


class Finding(BaseModel):
    finding_id: str
    task_id: str
    kind: FindingKind
    severity: FindingSeverity
    subject_type: str  # object | asset | flow | draft | source（批次级聚合异常）
    subject_id: str
    subject_version: int | None = None
    # 主体引用资源的标签映射（P1 PR-2 持久化，F1 断链长期方案）：
    # 每个被引用资源一项（draft 配对为两项）。历史行为 NULL → 读取侧回退
    # stage_results 现场解析；畸形结构按"主体不可解析"默认拒绝。
    subject_labels: list | None = None
    evidence: dict = {}
    resolution: FindingResolution = FindingResolution.OPEN
