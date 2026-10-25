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
    subject_type: str  # object | asset | flow
    subject_id: str
    subject_version: int | None = None
    evidence: dict = {}
    resolution: FindingResolution = FindingResolution.OPEN
