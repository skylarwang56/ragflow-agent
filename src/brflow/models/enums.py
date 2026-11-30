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
    # P2+ 预留（发布通道属 P2，镜像 TaskStatus 的预留先例）：当前无状态转换可
    # 到达、无任何写入方；P1 formal 资源级过滤按本状态过滤，测试经 store 直插。
    # DB 列为 String 无 CHECK，旧库不含 "published" 行，无需迁移。
    PUBLISHED = "published"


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
    BATCH_ANOMALY = "batch_anomaly"  # 长文批次聚合结构异常（映射见 runner，M 接线）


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
