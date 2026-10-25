from enum import Enum


class TaskStatus(str, Enum):
    NEW = "new"
    PROCESSING = "processing"
    PENDING_REVIEW = "pending_review"
    APPROVED = "approved"
    EXPORTED = "exported"
    FAILED = "failed"
    # P2+ 预留，P0 转换表不含：
    PUBLISHING = "publishing"
    PUBLISHED = "published"


class ReviewState(str, Enum):
    DRAFT = "draft"
    PENDING_REVIEW = "pending_review"
    APPROVED = "approved"
    REJECTED = "rejected"
    NEEDS_CONTEXT = "needs_context"


class ObjectType(str, Enum):
    PROCESS = "process"
    STEP = "step"
    SECTION = "section"


class FindingKind(str, Enum):
    OCR_VISION_CONFLICT = "ocr_vision_conflict"
    DUPLICATE_CANDIDATE = "duplicate_candidate"
    VERSION_CONFLICT = "version_conflict"
    MISSING_CONTEXT = "missing_context"
    MISSING_STEP = "missing_step"


class FindingSeverity(str, Enum):
    BLOCKING = "blocking"
    INFO = "info"


class FindingResolution(str, Enum):
    OPEN = "open"
    KEEP_BOTH = "keep_both"
    REJECT_DRAFT = "reject_draft"
    RESOLVED_BY_REVISION = "resolved_by_revision"
    ESCALATE = "escalate"


class Decision(str, Enum):
    APPROVED = "approved"
    REJECTED = "rejected"
    NEEDS_CONTEXT = "needs_context"


class ArtifactStatus(str, Enum):
    PREPARING = "preparing"
    READY = "ready"
    FAILED = "failed"


class AssetOrigin(str, Enum):
    SIMULATED = "simulated"
    REAL = "real"


class Role(str, Enum):
    ADMIN = "admin"
    REVIEWER = "reviewer"
    VIEWER = "viewer"
