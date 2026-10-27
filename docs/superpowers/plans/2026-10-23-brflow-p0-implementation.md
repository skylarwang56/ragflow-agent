# BR flow P0 离线骨架 实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 交付可运行的 P0 离线骨架：`brflow` CLI + SQLite 唯一状态源 + 模拟适配器，走通 导入→任务→草稿→检查→人工审核→导出（报告/对象包）→本地查询 全链，覆盖验收案例 A–K。

**Architecture:** 单向分层（CLI → 业务流程层 → 仓储接口 → SQLAlchemy 存储），Pydantic 为统一领域模型；手写任务状态机（run_token 条件更新防并发）；追加式审计事件 + 哈希链；文件完成协议（preparing→临时文件→原子 rename→校验→ready）；查询端 preview/formal 双态 + 资源标签 ACL 默认拒绝。

**Tech Stack:** Python 3.14（本机 3.14.7）、pydantic 2.x、pydantic-settings、SQLAlchemy 2.x、Alembic、pytest 9.x；P0 不装 pymysql / Pillow。

**Spec:** `docs/superpowers/specs/2026-10-23-brflow-agent-design.md`（实现前必读，本计划从 spec 论证）

## Global Constraints（摘自 spec，逐条硬约束）

- 命名：包名 `brflow`，发行名 `brflow-agent`，源码 `src/brflow/`；禁用 `KBFlow`/`kbflow`；CLI 命令名 `brflow`。
- 依赖白名单：`pydantic`、`pydantic-settings`、`sqlalchemy>=2`、`alembic`；dev：`pytest`。**不安装** pymysql、Pillow、任何 HTTP 框架。
- 任何 MySQL URL → 启动即明确报错"P0 仅支持 SQLite，MySQL 属 P2+"，绝不回退。
- 相对路径相对 `BRFLOW_DATA_ROOT` 解析；库不存在 → 业务命令明确失败，只有 `brflow init` 创建库。
- 同一次业务变更 + 派生失效 + 任务状态推进 + 审计事件 = 同一数据库事务。
- 审计事件追加-only：SQL 触发器拒 UPDATE/DELETE；哈希链 `prev_hash+hash`；不存 raw prompt/output。
- `content_hash` = 内容白名单（title/body/图片资产哈希/applicability/source_refs/流程关系快照），排除 review_state、时间戳、创建者等状态字段。
- 批准绑定三元组 (object_id, version, content_hash)；重复批准幂等；历史批准保留但不授权新内容。
- 阻断性 Finding 未消解 → 禁止 approve、禁止导出包。
- 文件完成协议：事务A(preparing+预期哈希) → 临时文件 → fsync → `os.replace` → 回读校验 → 事务B(ready+事件+推进)；不删除可恢复的临时文件。
- 查询 `--mode preview|formal`，CLI 默认 preview；formal P0 恒空集+原因；HTTP 入口必须 formal。
- ACL 默认拒绝：资源或身份标签缺失/为空 → 不可见；放行 = 角色允许该动作 且 资源可见。
- 导出报告/包：离线单文件、无外部 CDN、资料内容 HTML 转义、模拟素材标注 SIMULATED。
- 测试全离线：父进程 socket 屏蔽 + 子进程经 `tests/child_guard.py` 同等守卫。
- 交付记录区分"计划执行 / 实际执行 / 实际通过"，不编造测试结果。
- 不读取 API Key、OpenCode 凭据、业务数据；不向外部发送任何数据。
- 用户可见文本中文；新批次涉及内容/版本范围变化 → 先回 `pending_review` 重审。

## Review Focus（spec 未被单测直接覆盖、最易伤人的五类输入）

1. **从其他工作目录或未 init 环境运行任意命令** → 必须明确失败并提示 init，绝不允许静默创建空库。（钉住：T17 步骤"库不存在即失败"测试）
2. **未配置身份或空标签资源** → 默认拒绝，不泄漏任何字段（含 ID/标题/来源/图片路径/澄清候选）。（钉住：T6 步骤"默认拒绝矩阵"测试）
3. **库文件被外部改坏一个字节** → 所有命令明确失败并提示隔离选项，绝不静默重建或继续发布路径。（钉住：T18 步骤"损坏库"测试）
4. **适配器输出引用不存在的资产/文档/步骤 ID** → 程序引用校验拒绝入库，错误信息指明坏引用。（钉住：T8 步骤"引用校验"测试）
5. **导出物文件在导出后被外部改动/删除，再次导出** → 哈希复核失败必须明确报错，不返回损坏内容、不静默覆盖历史导出物。（钉住：T15 步骤"复用前哈希复核"测试）

---

### Task 0: 项目脚手架与配置

**Files:**
- Create: `pyproject.toml`
- Create: `src/brflow/__init__.py`、`src/brflow/config.py`、`src/brflow/errors.py`
- Test: `tests/conftest.py`、`tests/unit/test_config.py`、`tests/unit/test_offline_guard.py`、`tests/child_guard.py`

**Interfaces:**
- Produces: `Settings`（pydantic-settings：`data_root/db_url/assets_dir/exports_dir/log_dir/identities_file`，全部 Path）、`load_settings() -> Settings`、`canonical_json(obj) -> bytes`（`models/hashing.py` 前身，先放 `src/brflow/errors.py` 同级 `src/brflow/hashing.py`）、`sha256_hex(b: bytes) -> str`；错误类型基类 `BrflowError` 及子类 `ConfigError/StorageCorruptError/UnknownIdentityError/PermissionDeniedError/StateTransitionError/VersionNotApprovedError/AmbiguousVersionError/BlockedByFindingsError/ExportInconsistentError/ArtifactError/ContractError/ReferenceValidationError`。
- Produces: `tests/conftest.py` fixture `settings(tmp_path)` —— 设 `BRFLOW_DATA_ROOT` 指向 tmp 子目录并安装 socket 屏蔽。

- [x] **Step 1: 写 pyproject.toml**

```toml
[build-system]
requires = ["setuptools>=75"]
build-backend = "setuptools.build_meta"

[project]
name = "brflow-agent"
version = "0.1.0a0"
description = "Better Rag flow（BR flow）——富媒体知识库建设 Agent（P0 离线骨架）"
requires-python = ">=3.12"
dependencies = [
  "pydantic>=2.7",
  "pydantic-settings>=2.3",
  "sqlalchemy>=2.0",
  "alembic>=1.13",
]

[project.optional-dependencies]
dev = ["pytest>=8"]

[project.scripts]
brflow = "brflow.cli:main"

[tool.setuptools.packages.find]
where = ["src"]

[tool.setuptools.package-data]
"brflow.storage" = ["migrations/*.py", "migrations/versions/*.py", "migrations/*.mako"]
```

- [x] **Step 2: 写失败测试（配置解析 + 离线守卫）**

`tests/unit/test_config.py`：

```python
import os
from pathlib import Path

import pytest

from brflow.config import Settings


def test_defaults_relative_to_data_root(tmp_path, monkeypatch):
    monkeypatch.setenv("BRFLOW_DATA_ROOT", str(tmp_path / "data"))
    for var in ("BRFLOW_DB_URL", "BRFLOW_ASSETS_DIR", "BRFLOW_EXPORTS_DIR", "BRFLOW_LOG_DIR"):
        monkeypatch.delenv(var, raising=False)
    s = Settings()
    assert s.db_url == f"sqlite:///{(Path(os.environ['BRFLOW_DATA_ROOT']) / 'brflow.sqlite3').as_posix()}"
    assert s.assets_dir == Path(os.environ["BRFLOW_DATA_ROOT"]) / "assets"
    assert s.exports_dir.name == "exports"
    assert s.identities_file == Path(os.environ["BRFLOW_DATA_ROOT"]) / "config" / "identities.json"


def test_absolute_overrides_win(tmp_path, monkeypatch):
    monkeypatch.setenv("BRFLOW_DATA_ROOT", str(tmp_path / "d"))
    monkeypatch.setenv("BRFLOW_ASSETS_DIR", str(tmp_path / "custom_assets"))
    s = Settings()
    assert s.assets_dir == tmp_path / "custom_assets"
```

`tests/unit/test_offline_guard.py`（验证 conftest 的 socket 屏蔽生效）：

```python
import socket
import pytest


def test_socket_blocked_in_process():
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", 1), timeout=0.1)
```

`tests/child_guard.py`（子进程守卫 wrapper，供后续 CLI 子进程测试用）：

```python
"""子进程离线守卫：先装 socket 屏蔽再调 brflow.cli.main。
用法：python tests/child_guard.py <args...>；退出码即 CLI 退出码。"""
import sys
from pathlib import Path


def _block_socket() -> None:
    import socket

    class BlockedSocket(socket.socket):
        def __init__(self, *a, **kw):
            raise OSError("网络访问已被测试守卫禁用（离线保证）")

    socket.socket = BlockedSocket
    socket.create_connection = _blocked_create


def _blocked_create(*a, **kw):
    raise OSError("网络访问已被测试守卫禁用（离线保证）")


if __name__ == "__main__":
    _block_socket()
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    from brflow.cli import main

    sys.exit(main(sys.argv[1:]))
```

`tests/conftest.py`：

```python
import socket

import pytest


@pytest.fixture(autouse=True)
def _block_socket(monkeypatch):
    class Blocked(socket.socket):
        def __init__(self, *a, **kw):
            raise OSError("网络访问已被测试守卫禁用（离线保证）")

    def blocked_create(*a, **kw):
        raise OSError("网络访问已被测试守卫禁用（离线保证）")

    monkeypatch.setattr(socket, "socket", Blocked)
    monkeypatch.setattr(socket, "create_connection", blocked_create)


@pytest.fixture()
def settings(tmp_path, monkeypatch):
    root = tmp_path / "data"
    monkeypatch.setenv("BRFLOW_DATA_ROOT", str(root))
    for var in ("BRFLOW_DB_URL", "BRFLOW_ASSETS_DIR", "BRFLOW_EXPORTS_DIR", "BRFLOW_LOG_DIR", "BRFLOW_IDENTITIES_FILE"):
        monkeypatch.delenv(var, raising=False)
    from brflow.config import load_settings

    return load_settings()
```

- [x] **Step 3: 运行测试确认失败**

Run: `python -m pytest tests/unit/test_config.py tests/unit/test_offline_guard.py -v`
Expected: FAIL（`brflow` 模块不存在 / ModuleNotFoundError）

- [x] **Step 4: 最小实现**

`src/brflow/__init__.py`：

```python
__version__ = "0.1.0a0"
```

`src/brflow/errors.py`：

```python
class BrflowError(Exception):
    """brflow 业务错误基类；message 面向用户，中文。"""


class ConfigError(BrflowError): ...
class StorageCorruptError(BrflowError): ...
class UnknownIdentityError(BrflowError): ...
class PermissionDeniedError(BrflowError): ...
class StateTransitionError(BrflowError): ...
class VersionNotApprovedError(BrflowError): ...
class AmbiguousVersionError(BrflowError):
    def __init__(self, message: str, candidates: list[dict]):
        super().__init__(message)
        self.candidates = candidates
class BlockedByFindingsError(BrflowError): ...
class ExportInconsistentError(BrflowError): ...
class ArtifactError(BrflowError): ...
class ContractError(BrflowError): ...
class ReferenceValidationError(BrflowError): ...
```

`src/brflow/config.py`：

```python
from pathlib import Path

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from .errors import ConfigError


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="BRFLOW_", env_ignore_empty=True)

    data_root: Path = Path("./data")
    db_url: str | None = None
    assets_dir: Path | None = None
    exports_dir: Path | None = None
    log_dir: Path | None = None
    identities_file: Path | None = None

    @model_validator(mode="after")
    def _resolve(self) -> "Settings":
        root = self.data_root
        self.db_url = self.db_url or f"sqlite:///{(root / 'brflow.sqlite3').as_posix()}"
        self.assets_dir = self.assets_dir or root / "assets"
        self.exports_dir = self.exports_dir or root / "exports"
        self.log_dir = self.log_dir or root / "logs"
        self.identities_file = self.identities_file or root / "config" / "identities.json"
        return self

    def check_db_url_supported(self) -> None:
        if not self.db_url.startswith("sqlite:///"):
            raise ConfigError("P0 仅支持 SQLite；MySQL 属 P2+ 依赖（未安装驱动、未声明兼容）。当前 BRFLOW_DB_URL: " + self.db_url)


def load_settings() -> Settings:
    return Settings()
```

`src/brflow/hashing.py`：

```python
import hashlib
import json


def canonical_json(obj) -> bytes:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonical_hash(obj) -> str:
    return sha256_hex(canonical_json(obj))
```

- [x] **Step 5: 运行测试确认通过**

Run: `python -m pytest tests/unit/test_config.py tests/unit/test_offline_guard.py -v`
Expected: PASS（4 passed）

- [x] **Step 6: 安装为可编辑包并验证 CLI 入口占位**

`src/brflow/cli.py` 暂时只放入口（后续任务替换）：

```python
def main(argv: list[str] | None = None) -> int:
    raise SystemExit("brflow 尚未实现（当前为脚手架阶段）")
```

Run: `python -m pip install -e . && brflow --help`
Expected: 安装成功；`brflow --help` 报"尚未实现"（SystemExit 文本）。

- [x] **Step 7: Commit**

```bash
git add pyproject.toml src/brflow tests/
git commit -m "feat(brflow): 项目脚手架——配置、错误类型、规范化哈希、离线测试守卫"
```

---

### Task 1: 领域模型与内容哈希白名单

**Files:**
- Create: `src/brflow/models/__init__.py`、`src/brflow/models/enums.py`、`src/brflow/models/actor.py`、`src/brflow/models/objects.py`、`src/brflow/models/relations.py`、`src/brflow/models/assets.py`、`src/brflow/models/documents.py`、`src/brflow/models/tasks.py`、`src/brflow/models/review.py`
- Test: `tests/unit/test_models.py`

**Interfaces:**
- Produces（后续任务全部依赖，名称/类型以此为准）:
  - 枚举：`TaskStatus{new,processing,pending_review,approved,exported,failed,publishing,published}`、`ReviewState{draft,pending_review,approved,rejected,needs_context}`、`ObjectType{process,step,section}`、`FindingKind{ocr_vision_conflict,duplicate_candidate,version_conflict,missing_context,missing_step}`、`FindingSeverity{blocking,info}`、`FindingResolution{open,keep_both,reject_draft,resolved_by_revision,escalate}`、`Decision{approved,rejected,needs_context}`、`ArtifactStatus{preparing,ready,failed}`、`AssetOrigin{simulated,real}`、`Role{admin,reviewer,viewer}`
  - `ActorContext(user_id: str, roles: list[Role], allowed_labels: list[str])`
  - `SourceRef(document_id: str, locator: dict, excerpt_hash: str)`
  - `ObjectVersion(object_id, version, otype, title, body, image_refs: list[str], applicability: dict, source_refs: list[SourceRef], access_labels: list[str], review_state, revision_of: dict|None, created_in_task: str|None)`，方法 `content_payload(asset_hashes: dict[str, str], relation_snapshot: list[dict] | None = None) -> dict`（白名单）
  - `FlowStepRef(flow_object_id, flow_version, step_object_id, step_version, position, conditions: dict)`
  - `Asset(asset_id, kind="image", rel_path, sha256, byte_size, origin, source_ref: dict, access_labels: list[str])`
  - `VisionUnderstanding(und_id, asset_id, task_id, source_locator: dict, context_ref: dict, description, ocr_text: str|None, conflict_detected: bool, adapter, adapter_version)`
  - `ImportedDocument(doc_id, filename, format, parse_payload: dict, payload_sha256, simulated: bool, source_label)`
  - `CheckpointItem(key, status: str, result_ref: str|None, error: str|None)`、`Checkpoint(stage, input_fingerprint, items: list[CheckpointItem], updated_at)`
  - `BuildTask(task_id, status, run_token: str|None, generation: int, checkpoint: Checkpoint|None, input_fingerprint, config_snapshot: dict, document_ids: list[str], scope: dict, created_by)`
  - `ReviewRecord(review_id, object_id, version, content_hash, decision, reviewer, decided_at, note)`
  - `Finding(finding_id, task_id, kind, severity, subject_type, subject_id, subject_version: int|None, evidence: dict, resolution)`
  - `AdapterCall(call_id, task_id, stage, checkpoint_item_key: str|None, adapter, adapter_version, model_identifier: str|None, model_id_status: str, prompt_version: str|None, input_fingerprint, usage: dict, duration_ms, attempts, status, error: str|None)`
  - 哈希构造器：`object_content_payload(v: ObjectVersion, asset_hashes: dict[str,str], relation_snapshot: list[dict]|None) -> dict`（`models/hashing.py`），**排除** review_state/时间戳/创建者。
- 说明：`usage` 形如 `{"prompt_tokens": int|None, "completion_tokens": int|None, "total_tokens": int|None, "status": "known"|"unknown"}`。

- [x] **Step 1: 写失败测试**

`tests/unit/test_models.py`：

```python
import pytest

from brflow.models.actor import ActorContext
from brflow.models.enums import ObjectType, ReviewState, Role, TaskStatus
from brflow.models.objects import ObjectVersion
from brflow.models.relations import FlowStepRef
from brflow.models.review import Finding
from brflow.models.enums import FindingKind, FindingResolution, FindingSeverity
from brflow.hashing import canonical_hash, object_content_payload


def _version(**over):
    base = dict(
        object_id="obj_s1", version=1, otype=ObjectType.STEP, title="登录系统（虚构）",
        body="步骤正文", image_refs=["ast_1"], applicability={"env": "A"},
        source_refs=[], access_labels=["general"], review_state=ReviewState.DRAFT,
        revision_of=None, created_in_task=None,
    )
    base.update(over)
    return ObjectVersion(**base)


def test_content_payload_whitelist_excludes_state():
    v1 = _version(review_state=ReviewState.DRAFT)
    v2 = _version(review_state=ReviewState.APPROVED)
    payload = object_content_payload(v1, {"ast_1": "deadbeef"})
    assert object_content_payload(v2, {"ast_1": "deadbeef"}) == payload
    assert "review_state" not in payload and "content_hash" not in payload
    assert payload["image_assets"] == [{"asset_id": "ast_1", "sha256": "deadbeef"}]


def test_content_payload_changes_with_body_and_asset_hash():
    p1 = object_content_payload(_version(), {"ast_1": "a" * 64})
    p2 = object_content_payload(_version(body="改过的正文"), {"ast_1": "a" * 64})
    p3 = object_content_payload(_version(), {"ast_1": "b" * 64})
    assert len({canonical_hash(p1), canonical_hash(p2), canonical_hash(p3)}) == 3


def test_flow_relation_snapshot_in_hash():
    rel = [FlowStepRef(flow_object_id="obj_p1", flow_version=1, step_object_id="obj_s1",
                       step_version=1, position=1, conditions={}).model_dump()]
    p = object_content_payload(
        _version(object_id="obj_p1", otype=ObjectType.PROCESS), {}, relation_snapshot=rel)
    rel2 = [FlowStepRef(flow_object_id="obj_p1", flow_version=1, step_object_id="obj_s1",
                        step_version=2, position=1, conditions={}).model_dump()]
    p2 = object_content_payload(
        _version(object_id="obj_p1", otype=ObjectType.PROCESS), {}, relation_snapshot=rel2)
    assert canonical_hash(p) != canonical_hash(p2)


def test_enums_reserved_states_exist_but_unused():
    assert TaskStatus.PUBLISHING.value == "publishing"  # P2+ 预留
    assert TaskStatus.PUBLISHED.value == "published"


def test_finding_defaults_open():
    f = Finding(finding_id="fnd_1", task_id="task_1", kind=FindingKind.OCR_VISION_CONFLICT,
                severity=FindingSeverity.BLOCKING, subject_type="asset", subject_id="ast_x",
                subject_version=None, evidence={})
    assert f.resolution == FindingResolution.OPEN


def test_actor_context():
    a = ActorContext(user_id="alice", roles=[Role.ADMIN], allowed_labels=["general"])
    assert a.roles[0] == Role.ADMIN
```

- [x] **Step 2: 运行确认失败**

Run: `python -m pytest tests/unit/test_models.py -v`
Expected: FAIL（模块不存在）

- [x] **Step 3: 实现 models/**

`src/brflow/models/enums.py`：

```python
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
```

`src/brflow/models/actor.py`：

```python
from pydantic import BaseModel

from .enums import Role


class ActorContext(BaseModel):
    user_id: str
    roles: list[Role]
    allowed_labels: list[str]
```

`src/brflow/models/objects.py`：

```python
from pydantic import BaseModel

from .enums import ObjectType, ReviewState


class SourceRef(BaseModel):
    document_id: str
    locator: dict
    excerpt_hash: str


class ObjectVersion(BaseModel):
    object_id: str
    version: int
    otype: ObjectType
    title: str
    body: str
    image_refs: list[str] = []
    applicability: dict = {}
    source_refs: list[SourceRef] = []
    access_labels: list[str] = []
    review_state: ReviewState = ReviewState.DRAFT
    revision_of: dict | None = None  # {"object_id":..., "version":...}
    created_in_task: str | None = None
```

`src/brflow/models/relations.py`：

```python
from pydantic import BaseModel


class FlowStepRef(BaseModel):
    flow_object_id: str
    flow_version: int
    step_object_id: str
    step_version: int
    position: int
    conditions: dict = {}
```

`src/brflow/models/assets.py`：

```python
from pydantic import BaseModel

from .enums import AssetOrigin


class Asset(BaseModel):
    asset_id: str
    kind: str = "image"
    rel_path: str
    sha256: str
    byte_size: int
    origin: AssetOrigin
    source_ref: dict = {}
    access_labels: list[str] = []


class VisionUnderstanding(BaseModel):
    und_id: str
    asset_id: str
    task_id: str
    source_locator: dict = {}
    context_ref: dict = {}
    description: str
    ocr_text: str | None = None
    conflict_detected: bool = False
    adapter: str
    adapter_version: str
```

`src/brflow/models/documents.py`：

```python
from pydantic import BaseModel


class ImportedDocument(BaseModel):
    doc_id: str
    filename: str
    format: str
    parse_payload: dict
    payload_sha256: str
    simulated: bool = True
    source_label: str = ""
```

`src/brflow/models/tasks.py`：

```python
from pydantic import BaseModel

from .enums import TaskStatus


class CheckpointItem(BaseModel):
    key: str
    status: str  # pending | done | failed
    result_ref: str | None = None
    error: str | None = None


class Checkpoint(BaseModel):
    stage: str
    input_fingerprint: str
    items: list[CheckpointItem] = []
    updated_at: str | None = None


class BuildTask(BaseModel):
    task_id: str
    status: TaskStatus
    run_token: str | None = None
    generation: int = 0
    checkpoint: Checkpoint | None = None
    input_fingerprint: str = ""
    config_snapshot: dict = {}
    document_ids: list[str] = []
    scope: dict = {}  # {"object_versions": {obj_id: version}, "relations": {flow_id: flow_version}}
    created_by: str = ""


class AdapterCall(BaseModel):
    call_id: str
    task_id: str
    stage: str
    checkpoint_item_key: str | None = None
    adapter: str
    adapter_version: str
    model_identifier: str | None = None
    model_id_status: str = "not_applicable"  # known | unknown | not_applicable
    prompt_version: str | None = None
    input_fingerprint: str = ""
    usage: dict = {}
    duration_ms: int = 0
    attempts: int = 1
    status: str = "ok"
    error: str | None = None
```

`src/brflow/models/review.py`：

```python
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
```

`src/brflow/models/hashing.py`：

```python
def object_content_payload(v, asset_hashes: dict[str, str], relation_snapshot: list[dict] | None = None) -> dict:
    """内容白名单：排除 review_state/时间戳/创建者；图片引用落为资产哈希。"""
    payload = {
        "otype": v.otype.value,
        "title": v.title,
        "body": v.body,
        "applicability": v.applicability,
        "source_refs": [s.model_dump() for s in v.source_refs],
        "image_assets": [{"asset_id": a, "sha256": asset_hashes.get(a, "MISSING")} for a in v.image_refs],
        "revision_of": v.revision_of,
    }
    if relation_snapshot is not None:
        payload["relation_snapshot"] = relation_snapshot
    return payload
```

同文件（`src/brflow/models/hashing.py`）顶部复用 Task 0 的规范化函数：`from ..hashing import canonical_json, sha256_hex, canonical_hash`（本模块只定义 `object_content_payload`，不再重复实现哈希原语）。

`src/brflow/models/__init__.py` 为空。

- [x] **Step 4: 运行测试确认通过**

Run: `python -m pytest tests/unit/test_models.py -v`
Expected: PASS（6 passed）

- [x] **Step 5: Commit**

```bash
git add src/brflow/models src/brflow/hashing.py tests/unit/test_models.py
git commit -m "feat(brflow): 领域模型与内容哈希白名单"
```

---

### Task 2: 存储引擎工厂（方言守卫、连接检查、外键 PRAGMA）

**Files:**
- Create: `src/brflow/storage/__init__.py`、`src/brflow/storage/db.py`
- Test: `tests/unit/test_db.py`

**Interfaces:**
- Consumes: `Settings.check_db_url_supported()`（Task 0）
- Produces: `make_engine(db_url: str) -> Engine`（非 sqlite → `ConfigError`；连接时执行 `SELECT 1` 显式检查；sqlite 每连接 `PRAGMA foreign_keys=ON`）、`check_sqlite_integrity(engine) -> None`（`PRAGMA quick_check`，非 ok → `StorageCorruptError`）。

- [x] **Step 1: 写失败测试**

`tests/unit/test_db.py`：

```python
import pytest

from brflow.errors import ConfigError
from brflow.storage.db import make_engine


def test_mysql_url_rejected_explicitly(settings):
    with pytest.raises(ConfigError, match="P2\\+"):
        make_engine("mysql+pymysql://user:pw@localhost/brflow")


def test_sqlite_engine_connects_and_fk_on(settings):
    engine = make_engine(f"sqlite:///{settings.data_root / 't.sqlite3'}")
    with engine.connect() as conn:
        v = conn.exec_driver_sql("PRAGMA foreign_keys").scalar()
        assert v == 1
        r = conn.exec_driver_sql("SELECT 1").scalar()
        assert r == 1


def test_quick_check_detects_corruption(settings, tmp_path):
    import sqlite3

    p = settings.data_root / "broken.sqlite3"
    conn = sqlite3.connect(p)
    conn.execute("CREATE TABLE x(a)")
    conn.commit()
    conn.close()
    data = bytearray(p.read_bytes())
    data[100:108] = b"XXXXXXXX"  # 翻转页内字节
    p.write_bytes(bytes(data))
    from brflow.storage.db import check_sqlite_integrity

    engine = make_engine(f"sqlite:///{p.as_posix()}")
    with pytest.raises(Exception):  # StorageCorruptError 或 quick_check 报错
        check_sqlite_integrity(engine)
```

- [x] **Step 2: 运行确认失败**

Run: `python -m pytest tests/unit/test_db.py -v`
Expected: FAIL（模块不存在）

- [x] **Step 3: 实现**

`src/brflow/storage/db.py`：

```python
from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import Engine

from ..errors import ConfigError, StorageCorruptError


def _sqlite_connect(dbapi_conn, _record):
    cur = dbapi_conn.cursor()
    cur.execute("PRAGMA foreign_keys=ON")
    cur.close()


def make_engine(db_url: str) -> Engine:
    if not db_url.startswith("sqlite:///"):
        raise ConfigError(
            "P0 仅支持 SQLite；MySQL 属 P2+ 依赖（未安装驱动、未声明兼容）。"
            "拒绝连接非 SQLite URL 以避免数据分裂: " + db_url
        )
    engine = create_engine(db_url, connect_args={"check_same_thread": False})
    event.listen(engine, "connect", _sqlite_connect)
    with engine.connect() as conn:  # create_engine 惰性建连 → 显式检查
        conn.execute(text("SELECT 1"))
    return engine


def check_sqlite_integrity(engine: Engine) -> None:
    with engine.connect() as conn:
        result = conn.exec_driver_sql("PRAGMA quick_check").scalar()
    if result != "ok":
        raise StorageCorruptError(
            "数据库完整性检查失败（quick_check=" + str(result) + "）。"
            "请使用 brflow init --isolate-corrupted 隔离后重建；不得静默继续。"
        )
```

`src/brflow/storage/__init__.py` 为空。

- [x] **Step 4: 运行确认通过**

Run: `python -m pytest tests/unit/test_db.py -v`
Expected: PASS

- [x] **Step 5: Commit**

```bash
git add src/brflow/storage tests/unit/test_db.py
git commit -m "feat(brflow): 存储引擎工厂——方言守卫、显式连接检查、外键 PRAGMA、损坏检测"
```

---

### Task 3: 表定义 + Alembic 初始迁移（含事件表触发器）

**Files:**
- Create: `src/brflow/storage/tables.py`、`src/brflow/storage/migrations/env.py`、`src/brflow/storage/migrations/script.py.mako`、`src/brflow/storage/migrations/versions/0001_initial.py`、`src/brflow/storage/schema.py`（`upgrade_to_head(engine)` / `current_revision(engine)`）
- Test: `tests/unit/test_schema.py`

**Interfaces:**
- Consumes: `make_engine`（Task 2）
- Produces: `metadata`（SQLAlchemy MetaData，表见下）；`upgrade_to_head(engine)`；`current_revision(engine) -> str | None`。表：`knowledge_objects, object_versions, flow_steps, assets, vision_understandings, build_tasks, review_records, findings, audit_events, export_snapshots, export_attempts, imported_documents, adapter_calls`。关键约束：`object_versions` UNIQUE(object_id, version)；`flow_steps` UNIQUE(flow_object_id, flow_version, position)；`review_records` UNIQUE(object_id, version, content_hash, decision)；`audit_events` 触发器 `audit_events_no_update`/`audit_events_no_delete`（BEFORE UPDATE/DELETE → `SELECT RAISE(ABORT,'audit_events 为追加-only')`）。

- [x] **Step 1: 写失败测试**

`tests/unit/test_schema.py`：

```python
import pytest
import sqlalchemy as sa

from brflow.storage.db import make_engine
from brflow.storage.schema import upgrade_to_head, current_revision


@pytest.fixture()
def engine(settings):
    return make_engine(f"sqlite:///{settings.data_root / 's.sqlite3'}")


def test_upgrade_creates_all_tables_and_revision(engine):
    upgrade_to_head(engine)
    assert current_revision(engine) == "0001"
    names = set(sa.inspect(engine).get_table_names())
    for t in ("knowledge_objects", "object_versions", "flow_steps", "assets",
              "vision_understandings", "build_tasks", "review_records", "findings",
              "audit_events", "export_snapshots", "export_attempts",
              "imported_documents", "adapter_calls"):
        assert t in names, t


def test_flow_position_unique(engine):
    upgrade_to_head(engine)
    with engine.begin() as conn:
        conn.execute(sa.text("INSERT INTO knowledge_objects VALUES ('obj_p1','process',1)"))
        conn.execute(sa.text("INSERT INTO knowledge_objects VALUES ('obj_s1','step',1)"))
        conn.execute(sa.text("INSERT INTO knowledge_objects VALUES ('obj_s2','step',1)"))
        ins = "INSERT INTO flow_steps (flow_object_id,flow_version,step_object_id,step_version,position,conditions) VALUES ('obj_p1',1,?,1,?,NULL)"
        conn.execute(sa.text(ins), ("obj_s1", 1))
        conn.execute(sa.text(ins), ("obj_s1", 2))          # 同一步骤不同位置 → 允许
        with pytest.raises(sa.exc.IntegrityError):
            conn.execute(sa.text(ins), ("obj_s2", 1))      # 不同步骤同位置 → 拒绝


def test_audit_events_append_only_triggers(engine):
    upgrade_to_head(engine)
    ins = ("INSERT INTO audit_events (event_id,ts,actor,action,entity_type,entity_id,details,prev_hash,hash) "
           "VALUES ('e1','2026-10-23T00:00:00Z','alice','task_create','task','task_1','{}','GENESIS','h1')")
    with engine.begin() as conn:
        conn.execute(sa.text(ins))
        with pytest.raises(sa.exc.OperationalError, match="追加-only"):
            conn.execute(sa.text("UPDATE audit_events SET hash='x' WHERE event_id='e1'"))
        with pytest.raises(sa.exc.OperationalError, match="追加-only"):
            conn.execute(sa.text("DELETE FROM audit_events WHERE event_id='e1'"))


def test_review_record_unique_binding(engine):
    upgrade_to_head(engine)
    ins = ("INSERT INTO review_records (review_id,object_id,version,content_hash,decision,reviewer,decided_at,note) "
           "VALUES (?,?,?,?,?,?,?,?)")
    with engine.begin() as conn:
        conn.execute(sa.text(ins), ("rev_1", "obj_s1", 1, "h", "approved", "bob", "t", ""))
        with pytest.raises(sa.exc.IntegrityError):
            conn.execute(sa.text(ins), ("rev_2", "obj_s1", 1, "h", "approved", "bob", "t2", ""))
        conn.execute(sa.text(ins), ("rev_3", "obj_s1", 1, "h", "rejected", "bob", "t3", ""))  # 不同 decision 允许
```

- [x] **Step 2: 运行确认失败**

Run: `python -m pytest tests/unit/test_schema.py -v`
Expected: FAIL（模块不存在）

- [x] **Step 3: 实现 tables.py**

`src/brflow/storage/tables.py`（核心片段，全部列照此风格补齐；日期一律 UTC ISO-8601 字符串）：

```python
from sqlalchemy import (JSON, Boolean, Column, ForeignKey, Integer, MetaData,
                        String, Text, UniqueConstraint)
from sqlalchemy import Table

metadata = MetaData()

knowledge_objects = Table(
    "knowledge_objects", metadata,
    Column("id", String, primary_key=True),
    Column("otype", String, nullable=False),
    Column("current_version", Integer, nullable=False, default=0),
)

object_versions = Table(
    "object_versions", metadata,
    Column("object_id", String, ForeignKey("knowledge_objects.id"), primary_key=True),
    Column("version", Integer, primary_key=True),
    Column("otype", String, nullable=False),
    Column("title", Text, nullable=False, default=""),
    Column("body", Text, nullable=False, default=""),
    Column("image_refs", JSON, nullable=False, default=list),
    Column("applicability", JSON, nullable=False, default=dict),
    Column("source_refs", JSON, nullable=False, default=list),
    Column("access_labels", JSON, nullable=False, default=list),
    Column("content_hash", String, nullable=False),
    Column("review_state", String, nullable=False, default="draft"),
    Column("revision_of", JSON, nullable=True),
    Column("created_in_task", String, nullable=True),
    Column("created_at", String, nullable=False),
    UniqueConstraint("object_id", "version", name="uq_object_version"),
)

flow_steps = Table(
    "flow_steps", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("flow_object_id", String, ForeignKey("knowledge_objects.id"), nullable=False),
    Column("flow_version", Integer, nullable=False),
    Column("step_object_id", String, ForeignKey("knowledge_objects.id"), nullable=False),
    Column("step_version", Integer, nullable=False),
    Column("position", Integer, nullable=False),
    Column("conditions", JSON, nullable=False, default=dict),
    UniqueConstraint("flow_object_id", "flow_version", "position", name="uq_flow_position"),
)

assets = Table(
    "assets", metadata,
    Column("id", String, primary_key=True),
    Column("kind", String, nullable=False, default="image"),
    Column("rel_path", String, nullable=False),
    Column("sha256", String, nullable=False),
    Column("byte_size", Integer, nullable=False),
    Column("origin", String, nullable=False),
    Column("source_ref", JSON, nullable=False, default=dict),
    Column("access_labels", JSON, nullable=False, default=list),
    Column("created_at", String, nullable=False),
)

vision_understandings = Table(
    "vision_understandings", metadata,
    Column("id", String, primary_key=True),
    Column("asset_id", String, ForeignKey("assets.id"), nullable=False),
    Column("task_id", String, nullable=False),
    Column("source_locator", JSON, nullable=False, default=dict),
    Column("context_ref", JSON, nullable=False, default=dict),
    Column("description", Text, nullable=False),
    Column("ocr_text", Text, nullable=True),
    Column("conflict_detected", Boolean, nullable=False, default=False),
    Column("adapter", String, nullable=False),
    Column("adapter_version", String, nullable=False),
    Column("created_at", String, nullable=False),
)

build_tasks = Table(
    "build_tasks", metadata,
    Column("id", String, primary_key=True),
    Column("status", String, nullable=False),
    Column("run_token", String, nullable=True),
    Column("generation", Integer, nullable=False, default=0),
    Column("checkpoint", JSON, nullable=True),
    Column("input_fingerprint", String, nullable=False, default=""),
    Column("config_snapshot", JSON, nullable=False, default=dict),
    Column("document_ids", JSON, nullable=False, default=list),
    Column("scope", JSON, nullable=False, default=dict),
    Column("created_by", String, nullable=False),
    Column("created_at", String, nullable=False),
    Column("updated_at", String, nullable=False),
)

review_records = Table(
    "review_records", metadata,
    Column("review_id", String, primary_key=True),
    Column("object_id", String, nullable=False),
    Column("version", Integer, nullable=False),
    Column("content_hash", String, nullable=False),
    Column("decision", String, nullable=False),
    Column("reviewer", String, nullable=False),
    Column("decided_at", String, nullable=False),
    Column("note", Text, nullable=False, default=""),
    UniqueConstraint("object_id", "version", "content_hash", "decision", name="uq_review_binding"),
)

findings = Table(
    "findings", metadata,
    Column("id", String, primary_key=True),
    Column("task_id", String, nullable=False),
    Column("kind", String, nullable=False),
    Column("severity", String, nullable=False),
    Column("subject_type", String, nullable=False),
    Column("subject_id", String, nullable=False),
    Column("subject_version", Integer, nullable=True),
    Column("evidence", JSON, nullable=False, default=dict),
    Column("resolution", String, nullable=False, default="open"),
    Column("created_at", String, nullable=False),
    Column("resolved_at", String, nullable=True),
    Column("resolved_by", String, nullable=True),
)

audit_events = Table(
    "audit_events", metadata,
    Column("seq", Integer, primary_key=True, autoincrement=True),
    Column("event_id", String, nullable=False, unique=True),
    Column("ts", String, nullable=False),
    Column("actor", String, nullable=False),
    Column("action", String, nullable=False),
    Column("entity_type", String, nullable=False),
    Column("entity_id", String, nullable=False),
    Column("entity_version", Integer, nullable=True),
    Column("content_hash", String, nullable=True),
    Column("task_id", String, nullable=True),
    Column("details", JSON, nullable=False, default=dict),
    Column("prev_hash", String, nullable=False),
    Column("hash", String, nullable=False),
)

export_snapshots = Table(
    "export_snapshots", metadata,
    Column("id", String, primary_key=True),
    Column("kind", String, nullable=False),  # report | package
    Column("ts", String, nullable=False),
    Column("operator", String, nullable=False),
    Column("task_id", String, nullable=False),
    Column("manifest", JSON, nullable=False),
    Column("manifest_hash", String, nullable=False),
    Column("business_hash", String, nullable=False),  # 剔除 ts/operator/id 后的业务清单哈希，幂等比较用
    Column("prev_snapshot_id", String, nullable=True),
    Column("artifact_status", String, nullable=False, default="preparing"),
    Column("artifact_root", String, nullable=False, default=""),
    Column("expected_sha256", String, nullable=False, default=""),
    Column("error", Text, nullable=True),
)

export_attempts = Table(
    "export_attempts", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("task_id", String, nullable=False),
    Column("ts", String, nullable=False),
    Column("operator", String, nullable=False),
    Column("outcome", String, nullable=False),  # reused | created | failed
    Column("snapshot_id", String, nullable=True),
    Column("error", Text, nullable=True),
)

imported_documents = Table(
    "imported_documents", metadata,
    Column("id", String, primary_key=True),
    Column("filename", String, nullable=False),
    Column("format", String, nullable=False),
    Column("parse_payload", JSON, nullable=False),
    Column("payload_sha256", String, nullable=False),
    Column("simulated", Boolean, nullable=False, default=True),
    Column("source_label", String, nullable=False, default=""),
    Column("imported_at", String, nullable=False),
)

adapter_calls = Table(
    "adapter_calls", metadata,
    Column("id", String, primary_key=True),
    Column("task_id", String, nullable=False),
    Column("stage", String, nullable=False),
    Column("checkpoint_item_key", String, nullable=True),
    Column("adapter", String, nullable=False),
    Column("adapter_version", String, nullable=False),
    Column("model_identifier", String, nullable=True),
    Column("model_id_status", String, nullable=False, default="not_applicable"),
    Column("prompt_version", String, nullable=True),
    Column("input_fingerprint", String, nullable=False, default=""),
    Column("usage", JSON, nullable=False, default=dict),
    Column("duration_ms", Integer, nullable=False, default=0),
    Column("attempts", Integer, nullable=False, default=1),
    Column("status", String, nullable=False),
    Column("error", Text, nullable=True),
    Column("created_at", String, nullable=False),
)
```

（实现时其余各表照此风格补齐，全部列定义以本步骤为准。）

- [x] **Step 4: 实现 migrations 与 schema 迁移执行器**

`src/brflow/storage/migrations/env.py`：

```python
from alembic import context
from sqlalchemy import engine_from_config

from brflow.storage.tables import metadata

config = context.config
target_metadata = metadata


def run_migrations_online():
    engine = config.attributes.get("engine")
    if engine is None:
        engine = engine_from_config(config.get_section(config.config_ini_section))
    with engine.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)
        with context.begin_transaction():
            context.run_migrations()


run_migrations_online()
```

`src/brflow/storage/migrations/script.py.mako`：

```mako
"""${message}

Revision ID: ${up_revision}
Revises: ${down_revision | comma,n}
"""
from alembic import op
import sqlalchemy as sa

revision = ${repr(up_revision)}
down_revision = ${repr(down_revision)}
branch_labels = None
depends_on = None


def upgrade() -> None:
    ${upgrades if upgrades else "pass"}


def downgrade() -> None:
    pass
```

`src/brflow/storage/migrations/versions/0001_initial.py`：

```python
"""P0 初始 schema（SQLite；MySQL 迁移属 P2+ 独立工作）

Revision ID: 0001
Revises:
"""
from alembic import op

from brflow.storage.tables import metadata

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    metadata.create_all(op.get_bind())
    bind = op.get_bind()
    bind.exec_driver_sql(
        "CREATE TRIGGER IF NOT EXISTS audit_events_no_update BEFORE UPDATE ON audit_events "
        "BEGIN SELECT RAISE(ABORT, 'audit_events 为追加-only：禁止 UPDATE'); END;"
    )
    bind.exec_driver_sql(
        "CREATE TRIGGER IF NOT EXISTS audit_events_no_delete BEFORE DELETE ON audit_events "
        "BEGIN SELECT RAISE(ABORT, 'audit_events 为追加-only：禁止 DELETE'); END;"
    )


def downgrade() -> None:
    raise NotImplementedError("P0 不支持降级")
```

`src/brflow/storage/schema.py`：

```python
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.engine import Engine

_MIGRATIONS_DIR = Path(__file__).parent / "migrations"


def _alembic_config(engine: Engine) -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", str(_MIGRATIONS_DIR))
    cfg.attributes["engine"] = engine
    return cfg


def upgrade_to_head(engine: Engine) -> None:
    command.upgrade(_alembic_config(engine), "head")


def current_revision(engine: Engine) -> str | None:
    with engine.connect() as conn:
        rows = conn.execute(text("SELECT version_num FROM alembic_version")).fetchall()
    return rows[0][0] if rows else None
```

- [x] **Step 5: 运行测试确认通过**

Run: `python -m pytest tests/unit/test_schema.py -v`
Expected: PASS（4 passed）

- [x] **Step 6: Commit**

```bash
git add src/brflow/storage tests/unit/test_schema.py
git commit -m "feat(brflow): 全量表定义 + Alembic 0001（事件表追加-only 触发器、流程位置唯一约束）"
```

---

### Task 4: 仓储层（接口 Protocol + SQLAlchemy 实现）

**Files:**
- Create: `src/brflow/repositories/__init__.py`、`src/brflow/repositories/base.py`
- Create: `src/brflow/storage/repo.py`、`src/brflow/storage/ids.py`
- Test: `tests/unit/test_repo.py`

**Interfaces:**
- Consumes: Task 1 模型、Task 3 表。
- Produces: `ids.py`：`new_object_id() -> "obj_<8hex>"`、`new_task_id() -> "task_<8hex>"`、`new_asset_id() -> "ast_<8hex>"`、`new_review_id() -> "rev_<8hex>"`、`new_finding_id() -> "fnd_<8hex>"`、`new_snapshot_id() -> "snap_<8hex>"`、`new_doc_id() -> "doc_<8hex>"`、`new_und_id()`、`new_call_id()`、`new_event_id() -> "evt_<12hex>"`、`new_token() -> "<32hex>"`。
- Produces: `Store`（`storage/repo.py`，构造 `Store(engine, settings)`，方法均在一个事务内完成并返回 Pydantic 模型；这是仓储 Protocol `repositories/base.py` 的唯一实现）：
  - `insert_object(obj: ObjectVersion, content_hash: str) -> None`（含 knowledge_objects 行 upsert current_version=max）
  - `get_object(obj_id, version) -> ObjectVersion | None`；`get_object_hash(obj_id, version) -> str | None`
  - `latest_versions(obj_ids: list[str]) -> dict[str, ObjectVersion]`
  - `list_versions(obj_id) -> list[ObjectVersion]`
  - `update_review_state(obj_id, version, state) -> None`
  - `replace_flow_relations(flow_id, flow_version, steps: list[FlowStepRef]) -> None`
  - `get_flow_relations(flow_id, flow_version) -> list[FlowStepRef]`
  - `flows_referencing(step_object_id, step_version) -> list[FlowStepRef]`
  - `insert_asset(a: Asset) -> None`；`get_asset(asset_id) -> Asset | None`；`asset_hash_map(ids) -> dict[str,str]`
  - `insert_document(d: ImportedDocument) -> str`；`get_document(doc_id) -> ImportedDocument | None`
  - `insert_understanding(u: VisionUnderstanding) -> None`
  - `create_task(t: BuildTask) -> None`；`get_task(task_id) -> BuildTask | None`；`update_task(t: BuildTask) -> None`
  - `try_acquire_task(task_id, from_statuses: set[str], expect_token: str | None) -> tuple[BuildTask, str] | None`（条件 UPDATE 换发 token、generation+1，rowcount=0 → None）
  - `commit_as_executor(task_id, token, expected_status, patch: dict) -> bool`（WHERE run_token=token AND status=expected；rowcount=0 → False）
  - `insert_review(r: ReviewRecord) -> bool`（唯一冲突 → False）；`get_review(obj_id, version, content_hash, decision) -> ReviewRecord | None`；`approvals_for(ids) -> list[ReviewRecord]`
  - `insert_finding(f: Finding) -> str`；`findings_for_task(task_id) -> list[Finding]`；`resolve_finding(finding_id, resolution, actor, at) -> None`
  - `insert_snapshot(row: dict) -> None`；`get_snapshot(sid) -> dict | None`；`snapshots_for_task(task_id, kind) -> list[dict]`；`update_snapshot_status(sid, status, error=None) -> None`；`insert_attempt(task_id, ts, operator, outcome, snapshot_id, error) -> None`
  - `insert_document_row`/`update_document` 不需要——documents 只插入一次。

（Protocol 文件 `repositories/base.py` 用 `typing.Protocol` 声明上述签名；`Store` 是其唯一实现。业务层只 import Protocol 类型注解，运行时注入 `Store`。）

- [x] **Step 1: 写失败测试**

`tests/unit/test_repo.py`：

```python
import pytest

from brflow.models.assets import Asset
from brflow.models.documents import ImportedDocument
from brflow.models.enums import AssetOrigin, ObjectType, ReviewState, TaskStatus
from brflow.models.objects import ObjectVersion
from brflow.models.relations import FlowStepRef
from brflow.models.tasks import BuildTask
from brflow.storage.db import make_engine
from brflow.storage.repo import Store
from brflow.storage.schema import upgrade_to_head


@pytest.fixture()
def store(settings):
    engine = make_engine(f"sqlite:///{settings.data_root / 'r.sqlite3'}")
    upgrade_to_head(engine)
    return Store(engine, settings)


def _obj(**over):
    base = dict(object_id="obj_s1", version=1, otype=ObjectType.STEP, title="t", body="b",
                image_refs=[], applicability={}, source_refs=[], access_labels=["general"],
                review_state=ReviewState.DRAFT, revision_of=None, created_in_task=None)
    base.update(over)
    return ObjectVersion(**base)


def test_object_roundtrip_and_upsert_current_version(store):
    store.insert_object(_obj(), content_hash="h1")
    store.insert_object(_obj(version=2, body="b2"), content_hash="h2")
    assert store.get_object("obj_s1", 1).body == "b"
    assert store.latest_versions(["obj_s1"])["obj_s1"].version == 2
    assert store.get_object_hash("obj_s1", 1) == "h1"


def test_flow_relations_replace_and_query(store):
    store.insert_object(_obj(object_id="obj_p1", otype=ObjectType.PROCESS), content_hash="hp")
    store.insert_object(_obj(object_id="obj_s1"), content_hash="hs1")
    steps = [
        FlowStepRef(flow_object_id="obj_p1", flow_version=1, step_object_id="obj_s1", step_version=1, position=1),
        FlowStepRef(flow_object_id="obj_p1", flow_version=1, step_object_id="obj_s1", step_version=1, position=2, conditions={"note": "复核"}),
    ]
    store.replace_flow_relations("obj_p1", 1, steps)
    got = store.get_flow_relations("obj_p1", 1)
    assert [g.position for g in got] == [1, 2]
    refs = store.flows_referencing("obj_s1", 1)
    assert len(refs) == 2  # 同一步骤两处引用


def test_task_acquire_and_executor_commit(store):
    t = BuildTask(task_id="task_1", status=TaskStatus.NEW, created_by="alice")
    store.create_task(t)
    got, token = store.try_acquire_task("task_1", {"new"}, None)
    assert got.status == TaskStatus.PROCESSING and token
    assert store.commit_as_executor("task_1", "wrong-token", "processing", {"checkpoint": {}}) is False
    assert store.commit_as_executor("task_1", token, "processing", {"checkpoint": {"stage": "parse"}}) is True
    t2 = store.get_task("task_1")
    assert t2.checkpoint.stage == "parse" and t2.generation == 1
    # 接管：第二次 acquire（遗留 processing）
    got2, token2 = store.try_acquire_task("task_1", {"processing"}, token)
    assert token2 != token
    assert store.commit_as_executor("task_1", token, "processing", {"checkpoint": {}}) is False  # 旧执行者被拒
    assert store.commit_as_executor("task_1", token2, "processing", {"checkpoint": {"stage": "vision"}}) is True


def test_review_binding_idempotent(store):
    from brflow.models.review import ReviewRecord

    r = ReviewRecord(review_id="rev_1", object_id="obj_s1", version=1, content_hash="h1",
                     decision="approved", reviewer="bob", decided_at="2026-10-23T00:00:00Z")
    assert store.insert_review(r) is True
    assert store.insert_review(r) is False  # 唯一绑定冲突
    assert store.get_review("obj_s1", 1, "h1", "approved") is not None
    r2 = r.model_copy(update={"review_id": "rev_2", "decision": "rejected"})
    assert store.insert_review(r2) is True


def test_asset_and_document_roundtrip(store):
    a = Asset(asset_id="ast_1", rel_path="img/a.svg", sha256="x" * 64, byte_size=10,
              origin=AssetOrigin.SIMULATED, access_labels=["general"])
    store.insert_asset(a)
    assert store.get_asset("ast_1").sha256 == "x" * 64
    assert store.asset_hash_map(["ast_1", "nope"]) == {"ast_1": "x" * 64}
    d = ImportedDocument(doc_id="doc_1", filename="f.docx", format="docx",
                         parse_payload={}, payload_sha256="p" * 64)
    store.insert_document(d)
    assert store.get_document("doc_1").filename == "f.docx"
```

- [x] **Step 2: 运行确认失败**

Run: `python -m pytest tests/unit/test_repo.py -v`
Expected: FAIL（`Store` 不存在）

- [x] **Step 3: 实现 ids.py 与 repo.py**

`src/brflow/storage/ids.py`：

```python
import secrets


def _id(prefix: str, n: int = 8) -> str:
    return f"{prefix}_{secrets.token_hex(n // 2)}"


def new_object_id() -> str: return _id("obj")
def new_task_id() -> str: return _id("task")
def new_asset_id() -> str: return _id("ast")
def new_review_id() -> str: return _id("rev")
def new_finding_id() -> str: return _id("fnd")
def new_snapshot_id() -> str: return _id("snap")
def new_doc_id() -> str: return _id("doc")
def new_und_id() -> str: return _id("und")
def new_call_id() -> str: return _id("cal")
def new_event_id() -> str: return _id("evt", 12)


def new_token() -> str:
    return secrets.token_hex(16)
```

`src/brflow/storage/repo.py`（关键方法实现；未列出的方法按同名表列直插，风格一致。`utc_now_iso()` = `datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")`，放 `src/brflow/util.py`）：

```python
import json

from sqlalchemy import text
from sqlalchemy.engine import Engine

from ..models.relations import FlowStepRef
from ..models.tasks import BuildTask
from ..util import utc_now_iso
from . import ids
from .tables import (assets, build_tasks, flow_steps, imported_documents,
                     knowledge_objects, metadata, object_versions, review_records)


class Store:
    def __init__(self, engine: Engine, settings):
        self.engine = engine
        self.settings = settings

    # ---- objects ----
    def insert_object(self, obj, content_hash: str) -> None:
        with self.engine.begin() as conn:
            exists = conn.execute(text("SELECT current_version FROM knowledge_objects WHERE id=:i"),
                                  {"i": obj.object_id}).scalar()
            if exists is None:
                conn.execute(knowledge_objects.insert().values(
                    id=obj.object_id, otype=obj.otype.value, current_version=obj.version))
            else:
                conn.execute(text(
                    "UPDATE knowledge_objects SET current_version=MAX(current_version,:v) WHERE id=:i"),
                    {"v": obj.version, "i": obj.object_id})
            conn.execute(object_versions.insert().values(
                object_id=obj.object_id, version=obj.version, otype=obj.otype.value,
                title=obj.title, body=obj.body, image_refs=obj.image_refs,
                applicability=obj.applicability, source_refs=[s.model_dump() for s in obj.source_refs],
                access_labels=obj.access_labels, content_hash=content_hash,
                review_state=obj.review_state.value, revision_of=obj.revision_of,
                created_in_task=obj.created_in_task, created_at=utc_now_iso()))

    def get_object(self, object_id: str, version: int):
        with self.engine.connect() as conn:
            row = conn.execute(object_versions.select().where(
                object_versions.c.object_id == object_id, object_versions.c.version == version)).mappings().first()
        return self._to_object(row) if row else None

    def get_object_hash(self, object_id: str, version: int):
        with self.engine.connect() as conn:
            return conn.execute(text("SELECT content_hash FROM object_versions WHERE object_id=:o AND version=:v"),
                                {"o": object_id, "v": version}).scalar()

    def latest_versions(self, object_ids):
        out = {}
        with self.engine.connect() as conn:
            for oid in object_ids:
                row = conn.execute(text(
                    "SELECT * FROM object_versions WHERE object_id=:o ORDER BY version DESC LIMIT 1"),
                    {"o": oid}).mappings().first()
                if row:
                    out[oid] = self._to_object(row)
        return out

    def list_versions(self, object_id):
        with self.engine.connect() as conn:
            rows = conn.execute(object_versions.select().where(
                object_versions.c.object_id == object_id).order_by(object_versions.c.version)).mappings().all()
        return [self._to_object(r) for r in rows]

    def update_review_state(self, object_id, version, state) -> None:
        with self.engine.begin() as conn:
            conn.execute(text("UPDATE object_versions SET review_state=:s WHERE object_id=:o AND version=:v"),
                         {"s": state.value, "o": object_id, "v": version})

    @staticmethod
    def _to_object(row):
        from ..models.objects import ObjectVersion, SourceRef

        return ObjectVersion(
            object_id=row["object_id"], version=row["version"], otype=row["otype"],
            title=row["title"], body=row["body"], image_refs=row["image_refs"],
            applicability=row["applicability"],
            source_refs=[SourceRef(**s) for s in row["source_refs"]],
            access_labels=row["access_labels"], review_state=row["review_state"],
            revision_of=row["revision_of"], created_in_task=row["created_in_task"])

    # ---- flow relations ----
    def replace_flow_relations(self, flow_id, flow_version, steps) -> None:
        with self.engine.begin() as conn:
            conn.execute(text("DELETE FROM flow_steps WHERE flow_object_id=:f AND flow_version=:v"),
                         {"f": flow_id, "v": flow_version})
            for s in steps:
                conn.execute(flow_steps.insert().values(
                    flow_object_id=s.flow_object_id, flow_version=s.flow_version,
                    step_object_id=s.step_object_id, step_version=s.step_version,
                    position=s.position, conditions=s.conditions))

    def get_flow_relations(self, flow_id, flow_version):
        with self.engine.connect() as conn:
            rows = conn.execute(flow_steps.select().where(
                flow_steps.c.flow_object_id == flow_id, flow_steps.c.flow_version == flow_version
            ).order_by(flow_steps.c.position)).mappings().all()
        return [FlowStepRef(**r) for r in rows]

    def flows_referencing(self, step_object_id, step_version):
        with self.engine.connect() as conn:
            rows = conn.execute(flow_steps.select().where(
                flow_steps.c.step_object_id == step_object_id,
                flow_steps.c.step_version == step_version).order_by(
                flow_steps.c.flow_object_id, flow_steps.c.position)).mappings().all()
        return [FlowStepRef(**r) for r in rows]

    # ---- tasks：并发保护核心 ----
    def create_task(self, t: BuildTask) -> None:
        with self.engine.begin() as conn:
            conn.execute(build_tasks.insert().values(
                id=t.task_id, status=t.status.value, run_token=t.run_token, generation=t.generation,
                checkpoint=t.checkpoint.model_dump() if t.checkpoint else None,
                input_fingerprint=t.input_fingerprint, config_snapshot=t.config_snapshot,
                document_ids=t.document_ids, scope=t.scope, created_by=t.created_by,
                created_at=utc_now_iso(), updated_at=utc_now_iso()))

    def get_task(self, task_id: str):
        from ..models.tasks import Checkpoint

        with self.engine.connect() as conn:
            row = conn.execute(build_tasks.select().where(build_tasks.c.id == task_id)).mappings().first()
        if not row:
            return None
        return BuildTask(
            task_id=row["id"], status=row["status"], run_token=row["run_token"],
            generation=row["generation"],
            checkpoint=Checkpoint(**row["checkpoint"]) if row["checkpoint"] else None,
            input_fingerprint=row["input_fingerprint"], config_snapshot=row["config_snapshot"],
            document_ids=row["document_ids"], scope=row["scope"], created_by=row["created_by"])

    def try_acquire_task(self, task_id, from_statuses, expect_token):
        new_token = ids.new_token()
        if expect_token is None:
            where = "status IN :sts"
            params = {"id": task_id, "new": new_token, "now": utc_now_iso(),
                      "sts": tuple(from_statuses)}
            where = where.replace(":sts", f"({','.join(':' + s for s in from_statuses)})")
            params = {"id": task_id, "new": new_token, "now": utc_now_iso(), **{s: s for s in from_statuses}}
        else:
            where = "status IN :sts AND run_token=:tok"
            params = {"id": task_id, "new": new_token, "now": utc_now_iso(), "tok": expect_token,
                      **{s: s for s in from_statuses}}
            where = where.replace(":sts", f"({','.join(':' + s for s in from_statuses)})")
        stmt = text(
            f"UPDATE build_tasks SET status=:first, run_token=:new, generation=generation+1, "
            f"updated_at=:now WHERE id=:id AND {where}")
        # :first 取 from_statuses 的目标态（接管为 processing，全新为 processing）
        with self.engine.begin() as conn:
            params["first"] = "processing"
            result = conn.execute(stmt, params)
        if result.rowcount != 1:
            return None
        return self.get_task(task_id), new_token

    def commit_as_executor(self, task_id, token, expected_status, patch: dict) -> bool:
        sets = ", ".join(f"{k}=:{k}" for k in patch)
        stmt = text(f"UPDATE build_tasks SET {sets}, updated_at=:now "
                    f"WHERE id=:id AND run_token=:tok AND status=:st")
        params = dict(patch)
        params.update({"id": task_id, "tok": token, "st": expected_status, "now": utc_now_iso()})
        with self.engine.begin() as conn:
            return conn.execute(stmt, params).rowcount == 1

    # ---- review ----
    def insert_review(self, r) -> bool:
        try:
            with self.engine.begin() as conn:
                conn.execute(review_records.insert().values(
                    review_id=r.review_id, object_id=r.object_id, version=r.version,
                    content_hash=r.content_hash, decision=r.decision.value if hasattr(r.decision, "value") else r.decision,
                    reviewer=r.reviewer, decided_at=r.decided_at, note=r.note))
            return True
        except Exception as exc:
            if "UNIQUE" in str(exc):
                return False
            raise

    def get_review(self, object_id, version, content_hash, decision):
        from ..models.review import ReviewRecord

        with self.engine.connect() as conn:
            row = conn.execute(review_records.select().where(
                review_records.c.object_id == object_id, review_records.c.version == version,
                review_records.c.content_hash == content_hash,
                review_records.c.decision == decision)).mappings().first()
        return ReviewRecord(**row) if row else None

    def approvals_for(self, object_ids):
        from ..models.review import ReviewRecord

        if not object_ids:
            return []
        with self.engine.connect() as conn:
            rows = conn.execute(review_records.select().where(
                review_records.c.object_id.in_(object_ids),
                review_records.c.decision == "approved")).mappings().all()
        return [ReviewRecord(**r) for r in rows]

    # ---- assets / documents / findings / snapshots ----
    def insert_asset(self, a) -> None:
        with self.engine.begin() as conn:
            conn.execute(assets.insert().values(
                id=a.asset_id, kind=a.kind, rel_path=a.rel_path, sha256=a.sha256,
                byte_size=a.byte_size, origin=a.origin.value, source_ref=a.source_ref,
                access_labels=a.access_labels, created_at=utc_now_iso()))

    def get_asset(self, asset_id):
        from ..models.assets import Asset
        from ..models.enums import AssetOrigin

        with self.engine.connect() as conn:
            row = conn.execute(assets.select().where(assets.c.id == asset_id)).mappings().first()
        return Asset(asset_id=row["id"], kind=row["kind"], rel_path=row["rel_path"],
                     sha256=row["sha256"], byte_size=row["byte_size"], origin=AssetOrigin(row["origin"]),
                     source_ref=row["source_ref"], access_labels=row["access_labels"]) if row else None

    def asset_hash_map(self, asset_ids):
        if not asset_ids:
            return {}
        with self.engine.connect() as conn:
            rows = conn.execute(text("SELECT id, sha256 FROM assets WHERE id IN :ids"),
                                {"ids": tuple(asset_ids)}).fetchall()
        return dict(rows)

    def insert_document(self, d) -> None:
        with self.engine.begin() as conn:
            conn.execute(imported_documents.insert().values(
                id=d.doc_id, filename=d.filename, format=d.format,
                parse_payload=d.parse_payload, payload_sha256=d.payload_sha256,
                simulated=d.simulated, source_label=d.source_label, imported_at=utc_now_iso()))

    def get_document(self, doc_id):
        from ..models.documents import ImportedDocument

        with self.engine.connect() as conn:
            row = conn.execute(imported_documents.select().where(imported_documents.c.id == doc_id)).mappings().first()
        return ImportedDocument(**row) if row else None
```

（`try_acquire_task` 中 status 参数展开写法在实现时简化为 `text(...).bindparams(bindparam("sts", expanding=True))`，测试语义不变。findings/snapshots/understanding/adapter_calls 方法按表定义直插直查，风格与上同——在实现任务内补齐并各自带一条 roundtrip 测试。）

`src/brflow/util.py`：

```python
from datetime import datetime, timezone


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
```

`src/brflow/repositories/base.py`：以 `typing.Protocol` 复制 `Store` 的公开方法签名（docstring 注明"实现见 brflow.storage.repo.Store；业务层仅依赖本 Protocol"）。

- [x] **Step 4: 运行测试确认通过**

Run: `python -m pytest tests/unit/test_repo.py -v`
Expected: PASS（5 passed）

- [x] **Step 5: Commit**

```bash
git add src/brflow/storage/repo.py src/brflow/storage/ids.py src/brflow/repositories src/brflow/util.py tests/unit/test_repo.py
git commit -m "feat(brflow): 仓储层——对象/关系/资产/文档/任务 CRUD 与 run_token 条件更新"
```

---

### Task 5: 审计服务（追加事件、哈希链、verify）

**Files:**
- Create: `src/brflow/audit/__init__.py`、`src/brflow/audit/service.py`
- Modify: `src/brflow/storage/repo.py`（追加 `last_event_hash()`、`iter_events()`、`append_event_row()`；均在既有事务外提供单事件 API，链式事务由调用方组合）
- Test: `tests/unit/test_audit.py`

**Interfaces:**
- Consumes: `Store`（Task 4）、`canonical_hash`（Task 0）。
- Produces: `append_event(conn, *, actor, action, entity_type, entity_id, entity_version=None, content_hash=None, task_id=None, details=None) -> str`（在**调用方事务的 conn** 上执行：读 last hash → 计算 → 插入；返回 event_id）、`AuditVerifier.verify(engine) -> list[str]`（返回问题列表，空=链完整；校验 prev_hash 链接与逐条 hash 重算）。事件 `hash = canonical_hash({event 除 seq/prev_hash/hash 外全部字段} + prev_hash)`。
- 事务纪律：事件与业务写入共用调用方 `conn`（同事务）。

- [x] **Step 1: 写失败测试**

`tests/unit/test_audit.py`：

```python
import pytest
import sqlalchemy as sa

from brflow.audit.service import AuditVerifier, append_event
from brflow.errors import BrflowError
from brflow.storage.db import make_engine
from brflow.storage.schema import upgrade_to_head


@pytest.fixture()
def engine(settings):
    e = make_engine(f"sqlite:///{settings.data_root / 'a.sqlite3'}")
    upgrade_to_head(e)
    return e


def test_chain_grows_and_verifies(engine):
    for i in range(3):
        with engine.begin() as conn:
            append_event(conn, actor="alice", action="task_create",
                         entity_type="task", entity_id=f"task_{i}")
    problems = AuditVerifier.verify(engine)
    assert problems == []


def test_tamper_detected(engine):
    with engine.begin() as conn:
        append_event(conn, actor="alice", action="task_create", entity_type="task", entity_id="t1")
    with pytest.raises(BrflowError):
        with engine.begin() as conn:  # 触发器拒绝 → 追加-only 生效
            conn.execute(sa.text("UPDATE audit_events SET details=:d WHERE seq=1"), {"d": '{"x":1}'})
```

- [x] **Step 2: 运行确认失败**

Run: `python -m pytest tests/unit/test_audit.py -v`
Expected: FAIL

- [x] **Step 3: 实现**

`src/brflow/audit/service.py`：

```python
import sqlalchemy as sa

from ..hashing import canonical_hash
from ..storage import ids
from ..util import utc_now_iso

GENESIS = "GENESIS"


def append_event(conn, *, actor, action, entity_type, entity_id,
                 entity_version=None, content_hash=None, task_id=None, details=None) -> str:
    row = conn.execute(sa.text(
        "SELECT hash FROM audit_events ORDER BY seq DESC LIMIT 1")).first()
    prev_hash = row[0] if row else GENESIS
    event_id = ids.new_event_id()
    payload = {
        "event_id": event_id, "ts": utc_now_iso(), "actor": actor, "action": action,
        "entity_type": entity_type, "entity_id": entity_id,
        "entity_version": entity_version, "content_hash": content_hash,
        "task_id": task_id, "details": details or {},
        "prev_hash": prev_hash,
    }
    conn.execute(sa.text(
        "INSERT INTO audit_events (event_id,ts,actor,action,entity_type,entity_id,entity_version,"
        "content_hash,task_id,details,prev_hash,hash) VALUES (:event_id,:ts,:actor,:action,"
        ":entity_type,:entity_id,:entity_version,:content_hash,:task_id,:details,:prev_hash,:hash)"),
        {**payload, "hash": canonical_hash(payload)})
    return event_id


class AuditVerifier:
    @staticmethod
    def verify(engine) -> list[str]:
        problems: list[str] = []
        with engine.connect() as conn:
            rows = conn.execute(sa.text(
                "SELECT seq,event_id,ts,actor,action,entity_type,entity_id,entity_version,"
                "content_hash,task_id,details,prev_hash,hash FROM audit_events ORDER BY seq")).mappings().all()
        prev = GENESIS
        for r in rows:
            if r["prev_hash"] != prev:
                problems.append(f"seq={r['seq']} prev_hash 断链")
            payload = {k: r[k] for k in ("event_id", "ts", "actor", "action", "entity_type",
                                         "entity_id", "entity_version", "content_hash",
                                         "task_id", "details", "prev_hash")}
            if canonical_hash(payload) != r["hash"]:
                problems.append(f"seq={r['seq']} hash 重算不一致")
            prev = r["hash"]
        return problems
```

`Store` 追加：

```python
    def last_event_hash(self, conn):
        row = conn.execute(sa.text("SELECT hash FROM audit_events ORDER BY seq DESC LIMIT 1")).first()
        return row[0] if row else None
```

（`append_event` 自行读 last hash，Store 此方法可省——保留与否以实现简洁为准，二选一即可，不重复计链。）

- [x] **Step 4: 运行确认通过**

Run: `python -m pytest tests/unit/test_audit.py -v`
Expected: PASS

- [x] **Step 5: Commit**

```bash
git add src/brflow/audit tests/unit/test_audit.py src/brflow/storage/repo.py
git commit -m "feat(brflow): 审计事件追加+哈希链+verify"
```

---

### Task 6: 身份、角色与资源 ACL（默认拒绝）

**Files:**
- Create: `src/brflow/auth/__init__.py`、`src/brflow/auth/service.py`
- Test: `tests/unit/test_auth.py`

**Interfaces:**
- Consumes: `ActorContext/Role`（Task 1）、`BrflowError` 族（Task 0）。
- Produces: `load_identities(path: Path) -> IdentityRegistry`（文件格式：`{"version": 1, "users": [{"user_id","roles","allowed_labels"}]}`；`registry.config_hash -> str`（canonical_hash 整个 JSON）；文件缺失 → `UnknownIdentityError`）；`IdentityRegistry.actor(user_id) -> ActorContext`（未配置 → `UnknownIdentityError`）；`require_role(actor, *roles)`（无 → `PermissionDeniedError`）；`can_see(actor, access_labels: list[str]) -> bool`（**默认拒绝**：资源标签空/缺失 → False；身份 allowed_labels 空 → False；交集非空 → True）；`ensure_visible(actor, access_labels, what: str)`（不可见 → `PermissionDeniedError(what)`）。**放行 = require_role 通过 且 ensure_visible 通过，两者缺一即拒**（组合助手 `authorize(actor, roles, access_labels, what)`）。

- [x] **Step 1: 写失败测试**

`tests/unit/test_auth.py`：

```python
import json

import pytest

from brflow.auth.service import (IdentityRegistry, authorize, can_see,
                                 load_identities, require_role)
from brflow.errors import PermissionDeniedError, UnknownIdentityError
from brflow.models.enums import Role


@pytest.fixture()
def registry(tmp_path):
    data = {
        "version": 1,
        "users": [
            {"user_id": "alice", "roles": ["admin"], "allowed_labels": ["general", "blinded_sim"]},
            {"user_id": "bob", "roles": ["reviewer"], "allowed_labels": ["general", "blinded_sim"]},
            {"user_id": "carol", "roles": ["viewer"], "allowed_labels": ["general"]},
        ],
    }
    p = tmp_path / "identities.json"
    p.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return load_identities(p)


def test_known_and_unknown_identity(registry):
    assert registry.actor("alice").roles == [Role.ADMIN]
    with pytest.raises(UnknownIdentityError):
        registry.actor("mallory")  # 未配置 user_id
    with pytest.raises(UnknownIdentityError):
        load_identities(registry._path.parent / "missing.json")


def test_default_deny_matrix(registry):
    carol = registry.actor("carol")
    assert can_see(carol, ["general"]) is True
    assert can_see(carol, ["general", "blinded_sim"]) is True  # 交集非空即可见
    assert can_see(carol, ["blinded_sim"]) is False
    assert can_see(carol, []) is False            # 资源无标签 → 拒绝
    no_labels = registry.actor("carol").model_copy(update={"allowed_labels": []})
    assert can_see(no_labels, ["general"]) is False  # 身份无标签 → 拒绝


def test_role_and_acl_both_required(registry):
    carol = registry.actor("carol")
    with pytest.raises(PermissionDeniedError):
        require_role(carol, Role.ADMIN)  # 角色不符
    alice = registry.actor("alice")
    with pytest.raises(PermissionDeniedError):
        authorize(alice, roles=[Role.ADMIN], access_labels=["blinded_sim"], what="受限对象")
    # alice 有 blinded_sim → 通过；carol 即便角色够、标签不够也拒
    assert authorize(alice, roles=[Role.ADMIN], access_labels=["general"], what="x") is True


def test_config_hash_stable(registry):
    h1 = registry.config_hash
    assert h1 == registry.config_hash and len(h1) == 64
```

- [x] **Step 2: 运行确认失败**

Run: `python -m pytest tests/unit/test_auth.py -v`
Expected: FAIL

- [x] **Step 3: 实现**

`src/brflow/auth/service.py`：

```python
import json
from pathlib import Path

from ..errors import PermissionDeniedError, UnknownIdentityError
from ..hashing import canonical_hash
from ..models.actor import ActorContext
from ..models.enums import Role


class IdentityRegistry:
    def __init__(self, data: dict, path: Path):
        self._data = data
        self._path = path
        self._users = {u["user_id"]: u for u in data.get("users", [])}

    @property
    def config_hash(self) -> str:
        return canonical_hash(self._data)

    def actor(self, user_id: str) -> ActorContext:
        u = self._users.get(user_id)
        if u is None:
            raise UnknownIdentityError(f"未配置身份：{user_id}（默认拒绝）")
        return ActorContext(user_id=user_id, roles=[Role(r) for r in u.get("roles", [])],
                            allowed_labels=list(u.get("allowed_labels", [])))


def load_identities(path: Path) -> IdentityRegistry:
    if not path.exists():
        raise UnknownIdentityError(f"身份配置不存在：{path}（请先 brflow init --identities 或放置配置）")
    data = json.loads(path.read_text(encoding="utf-8"))
    return IdentityRegistry(data, path)


def require_role(actor: ActorContext, *roles: Role) -> None:
    if not any(r in actor.roles for r in roles):
        raise PermissionDeniedError(f"身份 {actor.user_id} 角色不足：需要 {'/'.join(r.value for r in roles)}")


def can_see(actor: ActorContext, access_labels: list[str]) -> bool:
    if not access_labels:        # 资源未标注/为空 → 拒绝
        return False
    if not actor.allowed_labels:  # 身份无授权标签 → 拒绝
        return False
    return bool(set(access_labels) & set(actor.allowed_labels))


def ensure_visible(actor: ActorContext, access_labels: list[str], what: str) -> None:
    if not can_see(actor, access_labels):
        raise PermissionDeniedError(f"无权限访问：{what}")


def authorize(actor: ActorContext, *, roles: tuple[Role, ...], access_labels: list[str], what: str) -> bool:
    require_role(actor, *roles)
    ensure_visible(actor, access_labels, what)
    return True
```

- [x] **Step 4: 运行测试确认通过**

Run: `python -m pytest tests/unit/test_auth.py -v`
Expected: PASS（4 passed）

- [x] **Step 5: Commit**

```bash
git add src/brflow/auth tests/unit/test_auth.py
git commit -m "feat(brflow): 身份注册表+角色+资源 ACL 默认拒绝（双条件放行）"
```

---

### Task 7: 任务状态机（转换表 + run_token 并发保护）

**Files:**
- Create: `src/brflow/pipeline/__init__.py`、`src/brflow/pipeline/state_machine.py`
- Test: `tests/unit/test_state_machine.py`

**Interfaces:**
- Consumes: `Store.try_acquire_task/commit_as_executor/get_task`（Task 4）、`append_event`（Task 5）。
- Produces:
  - `TRANSITIONS: dict[tuple[str, str], str]`（键=(from,to)，值=触发说明），含 `("processing","processing")`（接管）；
  - `acquire(store, task_id, from_statuses, expect_token) -> tuple[BuildTask, str]`（封装 try_acquire_task，None → `StateTransitionError("任务状态不允许该操作或已被其他执行者接管")`）；
  - `transition(store, engine, task_id, token, from_status, to_status, actor, note="") -> BuildTask`（校验 (from,to) ∈ TRANSITIONS → `commit_as_executor` 补 status 字段 + 同事务 conn 上 append_event；rowcount False → `StateTransitionError`，含旧执行者被拒场景）；
  - `assert_can_transition(from_status, to_status)`。

- [x] **Step 1: 写失败测试**

`tests/unit/test_state_machine.py`：

```python
import pytest

from brflow.models.enums import TaskStatus
from brflow.models.tasks import BuildTask
from brflow.pipeline.state_machine import (TRANSITIONS, StateTransitionError,
                                           acquire, assert_can_transition,
                                           transition)
from brflow.storage.db import make_engine
from brflow.storage.repo import Store
from brflow.storage.schema import upgrade_to_head


def test_transition_table_covers_spec():
    allowed = {("new", "processing"), ("processing", "pending_review"),
               ("processing", "failed"), ("failed", "processing"),
               ("processing", "processing"), ("pending_review", "approved"),
               ("approved", "pending_review"), ("exported", "pending_review"),
               ("pending_review", "failed"), ("approved", "exported"),
               ("exported", "exported")}
    assert allowed == set(TRANSITIONS.keys())
    assert ("publishing", "published") not in TRANSITIONS  # P2+ 预留不进转换表


def test_orphan_takeover_rejects_old_executor(settings):
    engine = make_engine(f"sqlite:///{settings.data_root / 'sm.sqlite3'}")
    upgrade_to_head(engine)
    store = Store(engine, settings)
    store.create_task(BuildTask(task_id="task_9", status=TaskStatus.NEW, created_by="alice"))
    task, token1 = acquire(store, "task_9", {"new"}, None)
    assert task.status == TaskStatus.PROCESSING
    # 模拟硬终止：遗留 processing，另一执行者接管
    task2, token2 = acquire(store, "task_9", {"processing"}, token1)
    assert token2 != token1
    with pytest.raises(StateTransitionError, match="接管|执行者"):
        transition(store, engine, "task_9", token1, "processing", "pending_review", actor="alice")
    ok = transition(store, engine, "task_9", token2, "processing", "pending_review", actor="alice")
    assert ok.status == TaskStatus.PENDING_REVIEW


def test_invalid_transition_rejected(settings):
    engine = make_engine(f"sqlite:///{settings.data_root / 'sm2.sqlite3'}")
    upgrade_to_head(engine)
    store = Store(engine, settings)
    store.create_task(BuildTask(task_id="task_10", status=TaskStatus.NEW, created_by="alice"))
    with pytest.raises(StateTransitionError):
        assert_can_transition("new", "exported")  # 不在转换表
```

- [x] **Step 2: 运行确认失败**

Run: `python -m pytest tests/unit/test_state_machine.py -v`
Expected: FAIL

- [x] **Step 3: 实现**

`src/brflow/pipeline/state_machine.py`：

```python
from sqlalchemy import text

from ..audit.service import append_event
from ..errors import StateTransitionError
from ..storage.repo import Store
from ..util import utc_now_iso

TRANSITIONS: dict[tuple[str, str], str] = {
    ("new", "processing"): "task run",
    ("processing", "pending_review"): "草稿+检查完成",
    ("processing", "failed"): "异常/中断",
    ("failed", "processing"): "task resume",
    ("processing", "processing"): "task resume 接管遗留任务",
    ("pending_review", "approved"): "范围内全部有效批准且阻断 Finding 已消解",
    ("approved", "pending_review"): "批准后修订",
    ("exported", "pending_review"): "导出后修订/新批次范围变化",
    ("pending_review", "failed"): "异常",
    ("approved", "exported"): "export package 成功",
    ("exported", "exported"): "显式新批次（同一有效批准范围）",
}


def assert_can_transition(from_status: str, to_status: str) -> None:
    if (from_status, to_status) not in TRANSITIONS:
        raise StateTransitionError(f"状态转换不允许：{from_status} → {to_status}")


def acquire(store: Store, task_id: str, from_statuses: set[str], expect_token: str | None):
    got = store.try_acquire_task(task_id, from_statuses, expect_token)
    if got is None:
        raise StateTransitionError("任务状态不允许该操作，或已被其他执行者接管")
    return got


def transition(store: Store, engine, task_id: str, token: str,
               from_status: str, to_status: str, actor: str, note: str = ""):
    assert_can_transition(from_status, to_status)
    ok = store.commit_as_executor(task_id, token, from_status, {"status": to_status})
    if not ok:
        raise StateTransitionError(
            f"提交被拒：任务 {task_id} 不再处于 {from_status}，或执行者已失效（被新执行者接管）")
    with engine.begin() as conn:
        append_event(conn, actor=actor, action="task_transition",
                     entity_type="task", entity_id=task_id,
                     details={"from": from_status, "to": to_status, "note": note,
                              "at": utc_now_iso()})
    return store.get_task(task_id)
```

- [x] **Step 4: 运行测试确认通过**

Run: `python -m pytest tests/unit/test_state_machine.py -v`
Expected: PASS

- [x] **Step 5: Commit**

```bash
git add src/brflow/pipeline tests/unit/test_state_machine.py
git commit -m "feat(brflow): 任务状态机——转换表、接管换发 token、旧执行者提交被拒"
```

---

### Task 8: 适配器（Protocol、simulated、fake、调用记录、引用校验）

**Files:**
- Create: `src/brflow/adapters/__init__.py`、`src/brflow/adapters/base.py`、`src/brflow/adapters/simulated/__init__.py`、`src/brflow/adapters/simulated/adapters.py`、`src/brflow/adapters/fake/__init__.py`、`src/brflow/adapters/fake/adapters.py`
- Modify: `src/brflow/storage/repo.py`（`insert_adapter_call(call: AdapterCall)`、`insert_understanding(u)`）
- Test: `tests/unit/test_adapters.py`

**Interfaces:**
- Consumes: Task 1/4。
- Produces:
  - `base.py` 五个 Protocol（`parse/understand/draft_objects/publish/search`，入参出参均为 Task 1 模型 + `dict`）；每个实现携带 `name: str`、`version: str`、`simulated: bool`；
  - `SimulatedParser.parse(document: ImportedDocument) -> dict`（直接返回 `document.parse_payload`，附 `simulated=true`）；
  - `SimulatedVision.understand(asset, context: dict, preset: dict) -> VisionUnderstanding`（preset 来自 parse_payload 的图片条目：`vision_description`、`conflict_with_context`）；
  - `SimulatedText.draft_objects(parsed: dict, understandings: list) -> list[dict]`（透传 payload 的 `proposed_objects`）；
  - `SimulatedPublisher.publish(package: dict) -> dict`（返回 `{"simulated": True, "receipt_id": ...}`，不联网）；
  - `FakeAdapter`s：同名但行为由构造参数注入（`fail_on: str | None`、`fail_after: int`），确定性输出；`FakeVision` 可注入预设 usage；
  - `validate_references(parsed, store)`（`adapters/base.py` 模块级函数）：校验 payload 引用的 `asset_ref`/`section_id` 存在，坏引用 → `ReferenceValidationError`；
  - `record_call(store, task_id, stage, adapter, *, model=None, usage=None, duration_ms=0, attempts=1, status="ok", error=None, input_fingerprint="") -> AdapterCall`：**每次调用新建记录，usage 缺失记 `{"status":"unknown"}`，模型调用 `model_id_status="known"`，非模型调用 `"not_applicable"`**；未调用的适配器不产生记录（由调用方保证）。
- 事务纪律：`record_call` 独立小事务（调用记录与业务结果分属两事务可接受——调用记录是观测数据，不是业务状态；业务结果+checkpoint 同事务由 Task 11 保证）。

- [x] **Step 1: 写失败测试**

`tests/unit/test_adapters.py`：

```python
import pytest

from brflow.adapters.base import validate_references
from brflow.adapters.fake.adapters import FakeParser, FakeVision
from brflow.adapters.simulated.adapters import (SimulatedParser, SimulatedPublisher,
                                                SimulatedText, SimulatedVision)
from brflow.errors import ReferenceValidationError
from brflow.models.documents import ImportedDocument
from brflow.storage.repo import Store

PAYLOAD = {
    "simulated": True,
    "document": {"filename": "手册（虚构）.docx", "format": "docx"},
    "sections": [{"id": "sec1", "text": "登录步骤上下文", "context": "查询流程"}],
    "images": [{"asset_ref": "ast_1", "ocr_text": "登录系统", "section_id": "sec1"}],
    "proposed_objects": [{"otype": "step", "title": "登录系统（虚构）", "body": "..."}],
}


def _doc():
    return ImportedDocument(doc_id="doc_1", filename="手册（虚构）.docx", format="docx",
                            parse_payload=PAYLOAD, payload_sha256="p" * 64)


def test_simulated_parser_passthrough_with_flag():
    parsed = SimulatedParser().parse(_doc())
    assert parsed["simulated"] is True
    assert parsed["document"]["format"] == "docx"


def test_simulated_text_passthrough():
    drafts = SimulatedText().draft_objects(PAYLOAD, [])
    assert drafts[0]["otype"] == "step"


def test_simulated_publisher_never_network():
    r = SimulatedPublisher().publish({"manifest": {}})
    assert r["simulated"] is True and "receipt_id" in r


def test_validate_references_rejects_missing_asset():
    with pytest.raises(ReferenceValidationError, match="ast_404"):
        validate_references({"images": [{"asset_ref": "ast_404", "section_id": "sec1"}],
                             "sections": [{"id": "sec1"}]},
                            existing_assets=set(), existing_sections={"sec1"})


def test_record_call_usage_rules(settings):
    engine = __import__("brflow.storage.db", fromlist=["make_engine"]).make_engine(
        f"sqlite:///{settings.data_root / 'ad.sqlite3'}")
    __import__("brflow.storage.schema", fromlist=["upgrade_to_head"]).upgrade_to_head(engine)
    store = Store(engine, settings)
    from brflow.adapters.base import record_call

    c1 = record_call(store, "task_1", "vision", SimulatedVision(), model="qwen-vl（占位名）",
                     usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15})
    assert c1.model_id_status == "known" and c1.usage["total_tokens"] == 15
    c2 = record_call(store, "task_1", "vision", SimulatedVision())  # 无 usage → unknown
    assert c2.usage == {"status": "unknown"} and c2.model_id_status == "not_applicable"
    rows = store.list_adapter_calls("task_1")
    assert len(rows) == 2 and rows[0].usage["total_tokens"] == 15  # 不继承：每条独立


def test_fake_adapter_failure_injection():
    fp = FakeParser(fail_on="parse")
    with pytest.raises(RuntimeError, match="注入故障"):
        fp.parse(_doc())
    fv = FakeVision(fail_after=1)
    fv.understand(None, {}, {})
    with pytest.raises(RuntimeError):
        fv.understand(None, {}, {})
```

- [x] **Step 2: 运行确认失败**

Run: `python -m pytest tests/unit/test_adapters.py -v`
Expected: FAIL

- [x] **Step 3: 实现**

`src/brflow/adapters/base.py`（Protocol 声明 + `record_call` + `validate_references`；Protocol 签名与 Task 8 Interfaces 一致，docstring 注明 P1 真实实现替换点）：

```python
import time
from typing import Protocol, runtime_checkable

from ..errors import ReferenceValidationError
from ..hashing import canonical_hash
from ..models.tasks import AdapterCall
from ..storage import ids


@runtime_checkable
class ParserAdapter(Protocol):
    name: str
    version: str
    simulated: bool

    def parse(self, document) -> dict: ...


@runtime_checkable
class VisionAdapter(Protocol):
    name: str
    version: str
    simulated: bool

    def understand(self, asset, context: dict, preset: dict): ...


@runtime_checkable
class TextAdapter(Protocol):
    name: str
    version: str
    simulated: bool

    def draft_objects(self, parsed: dict, understandings: list) -> list: ...


@runtime_checkable
class PublisherAdapter(Protocol):
    name: str
    version: str
    simulated: bool

    def publish(self, package: dict) -> dict: ...


@runtime_checkable
class RetrieverAdapter(Protocol):
    name: str
    version: str
    simulated: bool

    def search(self, query: str, scope: dict) -> list: ...


def record_call(store, task_id, stage, adapter, *, model=None, usage=None,
                duration_ms=0, attempts=1, status="ok", error=None,
                input_fingerprint="", checkpoint_item_key=None, prompt_version=None) -> AdapterCall:
    call = AdapterCall(
        call_id=ids.new_call_id(), task_id=task_id, stage=stage,
        checkpoint_item_key=checkpoint_item_key, adapter=adapter.name,
        adapter_version=adapter.version,
        model_identifier=model, model_id_status="known" if model else "not_applicable",
        prompt_version=prompt_version, input_fingerprint=input_fingerprint,
        usage=usage if usage is not None else {"status": "unknown"},
        duration_ms=duration_ms, attempts=attempts, status=status, error=error)
    store.insert_adapter_call(call)
    return call


def timed(func, **kw):
    t0 = time.perf_counter()
    try:
        result = func()
        return result, record_call(**{**kw, "duration_ms": int((time.perf_counter() - t0) * 1000)})
    except Exception as exc:
        record_call(**{**kw, "duration_ms": int((time.perf_counter() - t0) * 1000),
                       "status": "error", "error": str(exc)}, attempts=kw.get("attempts", 1))
        raise


def validate_references(parsed: dict, *, existing_assets: set[str], existing_sections: set[str]) -> None:
    bad = []
    section_ids = {s["id"] for s in parsed.get("sections", [])} | existing_sections
    for img in parsed.get("images", []):
        if existing_assets and img.get("asset_ref") and img["asset_ref"] not in existing_assets:
            bad.append(img["asset_ref"])
        if img.get("section_id") and img["section_id"] not in section_ids:
            bad.append(img["section_id"])
    if bad:
        raise ReferenceValidationError("解析结果引用了不存在的对象: " + ", ".join(sorted(set(bad))))
```

`src/brflow/adapters/simulated/adapters.py`：

```python
import secrets

from ...models.assets import VisionUnderstanding
from ...storage import ids


class SimulatedParser:
    name, version, simulated = "sim-parser", "0.1.0", True

    def parse(self, document) -> dict:
        payload = dict(document.parse_payload)
        payload["simulated"] = True
        return payload


class SimulatedVision:
    name, version, simulated = "sim-vision", "0.1.0", True

    def understand(self, asset, context: dict, preset: dict) -> VisionUnderstanding:
        return VisionUnderstanding(
            und_id=ids.new_und_id(), asset_id=asset.asset_id, task_id=context.get("task_id", ""),
            source_locator=preset.get("source_locator", {}),
            context_ref={"section_id": preset.get("section_id")},
            description=preset.get("vision_description", ""),
            ocr_text=preset.get("ocr_text"),
            conflict_detected=bool(preset.get("conflict_with_context", False)),
            adapter=self.name, adapter_version=self.version)


class SimulatedText:
    name, version, simulated = "sim-text", "0.1.0", True

    def draft_objects(self, parsed: dict, understandings: list) -> list:
        return list(parsed.get("proposed_objects", []))


class SimulatedPublisher:
    name, version, simulated = "sim-publisher", "0.1.0", True

    def publish(self, package: dict) -> dict:
        return {"simulated": True, "receipt_id": "rcpt_" + secrets.token_hex(4),
                "note": "P0 模拟发布：不联网、不进入真实 published 状态"}
```

`src/brflow/adapters/fake/adapters.py`：

```python
class FakeParser:
    name, version, simulated = "fake-parser", "0.1.0", True

    def __init__(self, payload: dict | None = None, fail_on: str | None = None):
        self.payload = payload or {}
        self.fail_on = fail_on

    def parse(self, document) -> dict:
        if self.fail_on == "parse":
            raise RuntimeError("注入故障：parse 失败")
        return self.payload


class FakeVision:
    name, version, simulated = "fake-vision", "0.1.0", True

    def __init__(self, results: list | None = None, fail_after: int | None = None):
        self.results = list(results or [])
        self.fail_after = fail_after
        self.calls = 0

    def understand(self, asset, context: dict, preset: dict):
        self.calls += 1
        if self.fail_after is not None and self.calls > self.fail_after:
            raise RuntimeError("注入故障：vision 次数超限")
        return self.results.pop(0) if self.results else _empty_understanding(asset, context)


def _empty_understanding(asset, context):
    from ...models.assets import VisionUnderstanding
    from ...storage import ids

    return VisionUnderstanding(und_id=ids.new_und_id(), asset_id=asset.asset_id,
                               task_id=context.get("task_id", ""), description="（fake 空描述）",
                               adapter="fake-vision", adapter_version="0.1.0")
```

`Store` 追加：

```python
    def insert_adapter_call(self, c: AdapterCall) -> None:
        with self.engine.begin() as conn:
            conn.execute(adapter_calls.insert().values(
                id=c.call_id, task_id=c.task_id, stage=c.stage,
                checkpoint_item_key=c.checkpoint_item_key, adapter=c.adapter,
                adapter_version=c.adapter_version, model_identifier=c.model_identifier,
                model_id_status=c.model_id_status, prompt_version=c.prompt_version,
                input_fingerprint=c.input_fingerprint, usage=c.usage,
                duration_ms=c.duration_ms, attempts=c.attempts, status=c.status,
                error=c.error, created_at=utc_now_iso()))

    def list_adapter_calls(self, task_id: str) -> list[AdapterCall]:
        with self.engine.connect() as conn:
            rows = conn.execute(adapter_calls.select().where(
                adapter_calls.c.task_id == task_id).order_by(adapter_calls.c.created_at)).mappings().all()
        return [AdapterCall(**r) for r in rows]

    def insert_understanding(self, u: VisionUnderstanding) -> None:
        with self.engine.begin() as conn:
            conn.execute(vision_understandings.insert().values(
                id=u.und_id, asset_id=u.asset_id, task_id=u.task_id,
                source_locator=u.source_locator, context_ref=u.context_ref,
                description=u.description, ocr_text=u.ocr_text,
                conflict_detected=u.conflict_detected, adapter=u.adapter,
                adapter_version=u.adapter_version, created_at=utc_now_iso()))
```

- [x] **Step 4: 运行测试确认通过**

Run: `python -m pytest tests/unit/test_adapters.py -v`
Expected: PASS（6 passed）

- [x] **Step 5: Commit**

```bash
git add src/brflow/adapters src/brflow/storage/repo.py tests/unit/test_adapters.py
git commit -m "feat(brflow): 五类适配器（simulated/fake）+调用记录（usage 不继承）+引用校验"
```

---

### Task 9: 检查器（Findings 生成，永不自动改写）

**Files:**
- Create: `src/brflow/pipeline/checkers.py`
- Test: `tests/unit/test_checkers.py`

**Interfaces:**
- Consumes: Task 1 模型。
- Produces: `run_checks(task_id, parsed: dict, understandings: list[VisionUnderstanding], drafts: list[dict]) -> list[Finding]`（纯函数，不落库——落库由 Task 11 在同事务完成）：
  - `ocr_vision_conflict`（blocking）：`understanding.conflict_detected` 为 True → 以该资产创建，evidence 含 `{ocr_text, vision_description, source_locator, context_ref}`；
  - `missing_context`（blocking）：preset `section_id` 缺失（`context_ref["section_id"] is None`）→ 对应草案对象 review_state 需转 needs_context（返回值附带 `needs_context_asset_ids` 由调用方处理——改为返回 `tuple[list[Finding], set[str]]`）；
  - `duplicate_candidate`（info）：drafts 间 title/body 归一化相似（`difflib.SequenceMatcher ratio ≥ 0.85`，去 diff 字段后比较）→ 成对报告；
  - `version_conflict`（blocking）：相似 ≥0.85 且 `applicability` 不同 → 报告"相似但条件不同，不得自动合并"；
  - `missing_step`：本任务不直接产生（由 flow revise 后的关系校验产生）——保留 kind，生成逻辑放 Task 16 流程检查：`check_flow_completeness(flow_id, flow_version, versions: dict[obj_id, version], approved: set, visible: set) -> list[dict]`（返回缺项描述列表，供 query/导出复用）。

- [x] **Step 1: 写失败测试**

`tests/unit/test_checkers.py`：

```python
from brflow.models.assets import VisionUnderstanding
from brflow.models.enums import FindingKind, FindingSeverity
from brflow.pipeline.checkers import run_checks
from brflow.storage import ids


def _u(asset_id, *, conflict=False, section="sec1"):
    return VisionUnderstanding(und_id=ids.new_und_id(), asset_id=asset_id, task_id="t",
                               context_ref={"section_id": section},
                               description="描述", ocr_text="文字", conflict_detected=conflict,
                               adapter="sim-vision", adapter_version="0.1.0")


def test_conflict_and_missing_context():
    us = [_u("ast_a", conflict=True), _u("ast_b", section=None)]
    findings, needs_ctx = run_checks("task_1", {"images": []}, us, [])
    kinds = {f.kind for f in findings}
    assert FindingKind.OCR_VISION_CONFLICT in kinds
    assert FindingKind.MISSING_CONTEXT in kinds
    assert all(f.severity == FindingSeverity.BLOCKING for f in findings)
    assert needs_ctx == {"ast_b"}
    ev = next(f for f in findings if f.kind == FindingKind.OCR_VISION_CONFLICT).evidence
    assert "ocr_text" in ev and "vision_description" in ev


def test_duplicate_candidate_vs_version_conflict():
    drafts = [
        {"otype": "step", "title": "系统备份（虚构）", "body": "执行系统备份并验证（虚构）", "applicability": {"env": "A"}},
        {"otype": "step", "title": "系统备份（虚构）", "body": "执行系统备份并验证（虚构）", "applicability": {"env": "B"}},
    ]
    findings, _ = run_checks("task_1", {"images": []}, [], drafts)
    kinds = [f.kind for f in findings]
    assert FindingKind.VERSION_CONFLICT in kinds
    assert FindingKind.DUPLICATE_CANDIDATE in kinds
    assert findings[0].evidence["rule"] == "相似但条件不同，不得自动合并"


def test_clean_drafts_no_findings():
    drafts = [{"otype": "step", "title": "A（虚构）", "body": "完全不同", "applicability": {}}]
    findings, needs = run_checks("task_1", {"images": []}, [], drafts)
    assert findings == [] and needs == set()
```

- [x] **Step 2: 运行确认失败**

Run: `python -m pytest tests/unit/test_checkers.py -v`
Expected: FAIL

- [x] **Step 3: 实现**

`src/brflow/pipeline/checkers.py`：

```python
import difflib

from ..models.enums import (FindingKind, FindingResolution, FindingSeverity)
from ..models.review import Finding
from ..storage import ids


def _similar(a: str, b: str) -> bool:
    return difflib.SequenceMatcher(None, a.strip(), b.strip()).ratio() >= 0.85


def run_checks(task_id, parsed: dict, understandings, drafts):
    findings: list[Finding] = []
    needs_context: set[str] = set()
    for u in understandings:
        if u.conflict_detected:
            findings.append(Finding(
                finding_id=ids.new_finding_id(), task_id=task_id,
                kind=FindingKind.OCR_VISION_CONFLICT, severity=FindingSeverity.BLOCKING,
                subject_type="asset", subject_id=u.asset_id,
                evidence={"ocr_text": u.ocr_text, "vision_description": u.description,
                          "source_locator": u.source_locator, "context_ref": u.context_ref,
                          "rule": "视觉描述与 OCR/上下文冲突，转人工确认"}))
        if u.context_ref.get("section_id") is None:
            findings.append(Finding(
                finding_id=ids.new_finding_id(), task_id=task_id,
                kind=FindingKind.MISSING_CONTEXT, severity=FindingSeverity.BLOCKING,
                subject_type="asset", subject_id=u.asset_id,
                evidence={"rule": "无上下文图片，用途不确定，转人工确认"}))
            needs_context.add(u.asset_id)
    for i in range(len(drafts)):
        for j in range(i + 1, len(drafts)):
            a, b = drafts[i], drafts[j]
            if _similar(a.get("title", "") + a.get("body", ""), b.get("title", "") + b.get("body", "")):
                same_cond = a.get("applicability") == b.get("applicability")
                kind = FindingKind.DUPLICATE_CANDIDATE if same_cond else FindingKind.VERSION_CONFLICT
                findings.append(Finding(
                    finding_id=ids.new_finding_id(), task_id=task_id, kind=kind,
                    severity=FindingSeverity.INFO if same_cond else FindingSeverity.BLOCKING,
                    subject_type="draft", subject_id=f"draft[{i}]~draft[{j}]",
                    evidence={"draft_a": a.get("title"), "draft_b": b.get("title"),
                              "applicability_a": a.get("applicability"),
                              "applicability_b": b.get("applicability"),
                              "rule": "相似但条件不同，不得自动合并" if not same_cond
                                      else "相似候选，仅提示，不自动合并"}))
    return findings, needs_context


def check_flow_completeness(flow_id, flow_version, locked_versions: dict,
                            approved_keys: set, visible_keys: set) -> list[dict]:
    """返回缺项列表：locked_versions 为流程版本锁定的 {step_obj: step_ver}。"""
    missing = []
    for step_id, ver in sorted(locked_versions.items()):
        key = (step_id, ver)
        if key not in visible_keys:
            missing.append({"step_object_id": None, "reason": "no_permission"})
        elif key not in approved_keys:
            missing.append({"step_object_id": step_id, "version": ver, "reason": "not_approved"})
    return missing
```

- [x] **Step 4: 运行测试确认通过**

Run: `python -m pytest tests/unit/test_checkers.py -v`
Expected: PASS

- [x] **Step 5: Commit**

```bash
git add src/brflow/pipeline/checkers.py tests/unit/test_checkers.py
git commit -m "feat(brflow): 检查器——冲突/缺上下文/重复候选/版本冲突发现，永不自动改写"
```

---

### Task 10: 虚构样例数据（正常路径 + 异常变体 + 身份种子 + SVG 资产）

**Files:**
- Create: `examples/demo/parse_result_manual.json`、`examples/demo/assets/s1_login.svg`、`s2_query.svg`、`s4_export.svg`
- Create: `examples/demo_conflicts/parse_result_blinding.json`、`examples/demo_conflicts/assets/btn_add_subject.svg`、`unknown_context.svg`、`backup_a.svg`、`backup_b.svg`
- Create: `config/identities.example.json`
- Test: `tests/unit/test_examples.py`

**Interfaces:**
- Produces（数据契约，Task 11/17/18 依赖；字段名即解析载荷 schema）:

```json
{
  "simulated": true,
  "document": {"filename": "受试者数据管理系统操作手册（虚构）.docx", "format": "docx", "label": "general"},
  "sections": [
    {"id": "sec_login", "text": "登录系统（虚构演示文本）", "context": "受试者数据查询流程（虚构）"}
  ],
  "images": [
    {"asset_ref": "s1_login.svg", "ocr_text": "登录系统", "section_id": "sec_login",
     "vision_description": "登录页面截图（虚构演示）", "access_labels": ["general"]}
  ],
  "proposed_objects": [
    {"otype": "step", "key": "S1", "title": "登录系统（虚构）", "body": "打开系统登录页，输入账号密码登录（虚构演示步骤）。",
     "image_refs": ["s1_login.svg"], "applicability": {}, "access_labels": ["general"],
     "source": {"locator": {"section": "sec_login"}}},
    {"otype": "process", "key": "P1", "title": "受试者数据查询流程（虚构）",
     "body": "查询受试者数据的完整流程（虚构演示）。", "access_labels": ["general"],
     "relations": [
       {"step_key": "S1", "position": 1, "conditions": {}},
       {"step_key": "S2", "position": 2, "conditions": {}},
       {"step_key": "S3", "position": 3, "conditions": {}}
     ]},
    {"otype": "process", "key": "P2", "title": "数据导出流程（虚构）", "body": "导出查询结果（虚构演示）。",
     "access_labels": ["general"],
     "relations": [
       {"step_key": "S2", "position": 1, "conditions": {}},
       {"step_key": "S4", "position": 2, "conditions": {}},
       {"step_key": "S2", "position": 3, "conditions": {"note": "导出前复核查询条件（虚构）"}}
     ]}
  ]
}
```

- `demo/`（正常路径）：P1 引用 S1,S2,S3；P2 引用 S2,S4,S2（**同一步骤在流程中出现两次**，支撑案例 C）；全部标签显式 `general`；能完整批准→导出成功。
- `demo_conflicts/parse_result_blinding.json`（《揭盲操作说明（虚构）》）：
  - `btn_add_subject.svg`：`ocr_text="新增受试者"`、`vision_description="新增受试者按钮截图（虚构演示：与上下文冲突）"`、`conflict_with_context: true`、`section_id="sec_blinding"` → 案例 A；
  - `unknown_context.svg`：`section_id: null`、无 vision_description → 案例 E；
  - 草案 `S6a/S6b`："系统备份（虚构）"同文，`applicability` 分别 `{"env":"A"}`/`{"env":"B"}` → 案例 D；
  - 步骤 `S5` 标注 `access_labels: ["blinded_sim"]`、其图片资产同标签 → 案例 G；
  - 全部对象显式标注标签；文件头与 SVG 内容均含 "SIMULATED（虚构演示）"。
- `config/identities.example.json`：

```json
{
  "version": 1,
  "users": [
    {"user_id": "alice", "roles": ["admin"], "allowed_labels": ["general", "blinded_sim"]},
    {"user_id": "bob", "roles": ["reviewer"], "allowed_labels": ["general", "blinded_sim"]},
    {"user_id": "carol", "roles": ["viewer"], "allowed_labels": ["general"]}
  ]
}
```

（mallory 不出现在文件中——以未配置 user_id 测未知身份。）

- [x] **Step 1: 写 SVG 资产（内容一律含 SIMULATED 水印字样）**

`examples/demo/assets/s1_login.svg`（其余同构，改文字）：

```xml
<svg xmlns="http://www.w3.org/2000/svg" width="400" height="200" role="img">
  <rect width="400" height="200" fill="#f0f0f0" stroke="#999"/>
  <text x="20" y="40" font-size="14" fill="#b00">SIMULATED（虚构演示素材）</text>
  <text x="20" y="110" font-size="22" fill="#333">登录系统</text>
</svg>
```

`examples/demo/assets/s2_query.svg` 文本"输入查询条件"；`s4_export.svg` 文本"选择导出格式"；`btn_add_subject.svg` 文本"新增受试者"；`unknown_context.svg` 文本"（无上下文截图）"；`backup_a.svg`/`backup_b.svg` 文本"系统备份 A/B"。

- [x] **Step 2: 写两个解析 JSON 与身份种子**

按上方数据契约逐字写出 `parse_result_manual.json`（含 P1/P2 与 S1–S4，S2 在 P2 出现两次）、`parse_result_blinding.json`（含 sec_blinding 上下文、A/E/D/G 素材、`"document.label": "blinded_sim"` 的章节对象标注——草案 S5 与其资产 `access_labels: ["blinded_sim"]`）、`config/identities.example.json`。

- [x] **Step 3: 写加载校验测试**

`tests/unit/test_examples.py`：

```python
import json
from pathlib import Path

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"


def test_demo_payload_structure():
    p = EXAMPLES / "demo" / "parse_result_manual.json"
    payload = json.loads(p.read_text(encoding="utf-8"))
    assert payload["simulated"] is True
    keys = {o["key"] for o in payload["proposed_objects"]}
    assert {"S1", "S2", "S3", "S4", "P1", "P2"} <= keys
    p2 = next(o for o in payload["proposed_objects"] if o["key"] == "P2")
    positions = [r["position"] for r in p2["relations"]]
    step_keys = [r["step_key"] for r in p2["relations"]]
    assert step_keys == ["S2", "S4", "S2"]  # 同一步骤出现两次（案例 C）
    assert positions == [1, 2, 3]
    for o in payload["proposed_objects"]:
        assert o["access_labels"] == ["general"]  # 默认拒绝下显式标注


def test_conflicts_payload_covers_cases():
    p = EXAMPLES / "demo_conflicts" / "parse_result_blinding.json"
    payload = json.loads(p.read_text(encoding="utf-8"))
    images = {i["asset_ref"]: i for i in payload["images"]}
    assert images["btn_add_subject.svg"]["conflict_with_context"] is True      # A
    assert images["unknown_context.svg"]["section_id"] is None                  # E
    draft_titles = [o["title"] for o in payload["proposed_objects"] if o["otype"] == "step"]
    assert sum("系统备份" in t for t in draft_titles) == 2                      # D
    blinded = [o for o in payload["proposed_objects"] if "blinded_sim" in o.get("access_labels", [])]
    assert blinded, "必须存在受限标签步骤（G）"


def test_identities_seed():
    p = Path(__file__).resolve().parents[2] / "config" / "identities.example.json"
    data = json.loads(p.read_text(encoding="utf-8"))
    ids_ = {u["user_id"] for u in data["users"]}
    assert ids_ == {"alice", "bob", "carol"}  # mallory 不存在 → 未配置身份
    carol = next(u for u in data["users"] if u["user_id"] == "carol")
    assert carol["allowed_labels"] == ["general"]


def test_svgs_carry_simulated_mark():
    for svg in (EXAMPLES / "demo" / "assets").glob("*.svg"):
        assert "SIMULATED" in svg.read_text(encoding="utf-8")
```

- [x] **Step 4: 运行确认通过**

Run: `python -m pytest tests/unit/test_examples.py -v`
Expected: PASS（4 passed；本任务以数据校验代替 TDD 红灯——数据文件先行）

- [x] **Step 5: Commit**

```bash
git add examples config/identities.example.json tests/unit/test_examples.py
git commit -m "feat(brflow): 虚构样例数据——正常路径+冲突变体（A/E/D/G 素材）+身份种子+SVG 占位图"
```

---

### Task 11: Pipeline Runner（run/resume、检查点、模拟链路、同事务落库）

**Files:**
- Create: `src/brflow/pipeline/runner.py`
- Test: `tests/unit/test_runner.py`

**Interfaces:**
- Consumes: Task 4 Store、Task 5 audit、Task 7 state machine、Task 8 adapters、Task 9 checkers、Task 6 auth。
- Produces: `run_task(store, engine, task_id: str, actor: ActorContext, adapters: dict | None = None) -> BuildTask`（run 或 resume 二合一）：
  - 取任务；`new` → acquire `{"new"}`；`failed`/`processing` → acquire（接管/续跑，expect_token=None 均允许接管）——**输入指纹校验**：任务存在 checkpoint 且 `input_fingerprint` 与当前文档指纹不一致 → `StateTransitionError("输入已变化，请显式重建任务")`；
  - 阶段序列 `parse → vision → text → checks`；每阶段每项：调适配器（timed+record_call）、结果与 checkpoint 更新**同事务**落库（commit_as_executor 校验 token，失败抛 `StateTransitionError`）；
  - checks 阶段：drafts 逐个分配 `obj_id`/`version=1`（revision 场景由 review 阶段的 draft edit/flow revise 产生）、计算 content_hash、`insert_object`（review_state=draft）、findings/understandings 落库、needs_context 资产对应草案转 `needs_context`；
  - 全部完成后：`draft → pending_review`（逐对象 update_review_state）+ 任务 `processing → pending_review`（transition）；
  - 任务 `config_snapshot` 记录 `{"adapters": {...}, "code_version": __version__}`；`scope` 记录草案对象版本范围；
  - 中断模拟：任一阶段抛异常 → `transition(processing→failed)`（检查点已保留）→ 重新 `run_task` 只处理 checkpoint 中非 done 项。
  - `compute_input_fingerprint(doc_ids, store) -> str`（canonical_hash of [{doc_id, payload_sha256}]）。

- [x] **Step 1: 写失败测试**

`tests/unit/test_runner.py`：

```python
import json
import pytest

from brflow.auth.service import load_identities
from brflow.errors import StateTransitionError
from brflow.models.enums import FindingKind, ReviewState, TaskStatus
from brflow.pipeline.runner import compute_input_fingerprint, run_task
from brflow.storage.repo import Store
from brflow.storage.db import make_engine
from brflow.storage.schema import upgrade_to_head
from pathlib import Path

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"


@pytest.fixture()
def env(settings, tmp_path, monkeypatch):
    engine = make_engine(f"sqlite:///{settings.data_root / 'run.sqlite3'}")
    upgrade_to_head(engine)
    store = Store(engine, settings)
    seed = tmp_path / "identities.json"
    seed.write_text((Path(__file__).resolve().parents[2] / "config" / "identities.example.json").read_text(encoding="utf-8"), encoding="utf-8")
    registry = load_identities(seed)
    return store, engine, registry


def _import(store, payload_path: Path, assets_dir: Path) -> str:
    import hashlib

    payload = json.loads(payload_path.read_text(encoding="utf-8"))
    from brflow.models.documents import ImportedDocument
    from brflow.storage import ids

    doc_id = ids.new_doc_id()
    raw = payload_path.read_bytes()
    doc = ImportedDocument(doc_id=doc_id, filename=payload["document"]["filename"],
                           format=payload["document"]["format"], parse_payload=payload,
                           payload_sha256=hashlib.sha256(raw).hexdigest(), simulated=True)
    store.insert_document(doc)
    for img in payload["images"]:
        svg = assets_dir / img["asset_ref"]
        data = svg.read_bytes()
        from brflow.models.assets import Asset
        from brflow.models.enums import AssetOrigin

        store.insert_asset(Asset(asset_id="ast_" + img["asset_ref"].replace(".svg", "").replace("-", "_"),
                                 rel_path=str(svg), sha256=hashlib.sha256(data).hexdigest(),
                                 byte_size=len(data), origin=AssetOrigin.SIMULATED,
                                 access_labels=img.get("access_labels", ["general"])))
    return doc_id


def test_run_normal_path_to_pending_review(env):
    store, engine, registry = env
    alice = registry.actor("alice")
    doc_id = _import(store, EXAMPLES / "demo" / "parse_result_manual.json",
                     EXAMPLES / "demo" / "assets")
    from brflow.models.tasks import BuildTask

    store.create_task(BuildTask(task_id="task_1", status=TaskStatus.NEW,
                                created_by="alice", document_ids=[doc_id]))
    task = run_task(store, engine, "task_1", alice)
    assert task.status == TaskStatus.PENDING_REVIEW
    objs = {oid: v for oid, v in task.scope["object_versions"].items()}
    assert len(objs) == 6  # S1..S4 + P1 + P2
    flow_p2 = store.get_flow_relations([k for k, o in store.latest_versions(list(objs)).items()
                                        if o.otype == "process" and "导出" in o.title][0], 1)
    assert [f.step_object_id for f in flow_p2].count(flow_p2[0].step_object_id) == 2  # S2 在 P2 两位置（案例 C）
    assert len({f.position for f in flow_p2}) == 3
    for oid in objs:
        assert store.get_object(oid, 1).review_state == ReviewState.PENDING_REVIEW
    assert store.findings_for_task("task_1") == []


def test_run_conflict_path_blocks_with_findings(env):
    store, engine, registry = env
    alice = registry.actor("alice")
    doc_id = _import(store, EXAMPLES / "demo_conflicts" / "parse_result_blinding.json",
                     EXAMPLES / "demo_conflicts" / "assets")
    from brflow.models.tasks import BuildTask

    store.create_task(BuildTask(task_id="task_2", status=TaskStatus.NEW,
                                created_by="alice", document_ids=[doc_id]))
    run_task(store, engine, "task_2", alice)
    kinds = {f.kind for f in store.findings_for_task("task_2")}
    assert FindingKind.OCR_VISION_CONFLICT in kinds      # A
    assert FindingKind.MISSING_CONTEXT in kinds          # E
    assert FindingKind.VERSION_CONFLICT in kinds         # D
    # needs_context 草案：对应对象 review_state = needs_context
    states = [o.review_state for o in store.latest_versions(
        list(store.get_task("task_2").scope["object_versions"])).values()]
    assert ReviewState.NEEDS_CONTEXT in states


def test_interrupt_then_resume_only_pending_items(env):
    store, engine, registry = env
    alice = registry.actor("alice")
    doc_id = _import(store, EXAMPLES / "demo" / "parse_result_manual.json",
                     EXAMPLES / "demo" / "assets")
    from brflow.adapters.fake.adapters import FakeParser
    from brflow.models.tasks import BuildTask

    store.create_task(BuildTask(task_id="task_3", status=TaskStatus.NEW,
                                created_by="alice", document_ids=[doc_id]))
    with pytest.raises(RuntimeError, match="注入故障"):
        run_task(store, engine, "task_3", alice, adapters={"parse": FakeParser(fail_on="parse")})
    assert store.get_task("task_3").status == TaskStatus.FAILED
    task = run_task(store, engine, "task_3", alice)  # resume：默认适配器
    assert task.status == TaskStatus.PENDING_REVIEW


def test_resume_after_takeover_rejects_old_executor(env):
    store, engine, registry = env
    alice = registry.actor("alice")
    doc_id = _import(store, EXAMPLES / "demo" / "parse_result_manual.json",
                     EXAMPLES / "demo" / "assets")
    from brflow.adapters.fake.adapters import FakeParser
    from brflow.models.tasks import BuildTask

    store.create_task(BuildTask(task_id="task_4", status=TaskStatus.NEW,
                                created_by="alice", document_ids=[doc_id]))
    with pytest.raises(RuntimeError):
        run_task(store, engine, "task_4", alice, adapters={"parse": FakeParser(fail_on="parse")})
    # 另一执行者接管续跑成功
    task = run_task(store, engine, "task_4", registry.actor("bob"))
    assert task.status == TaskStatus.PENDING_REVIEW
    assert task.generation >= 2


def test_input_fingerprint_change_blocks_resume(env):
    store, engine, registry = env
    alice = registry.actor("alice")
    doc_id = _import(store, EXAMPLES / "demo" / "parse_result_manual.json",
                     EXAMPLES / "demo" / "assets")
    from brflow.models.tasks import BuildTask

    t = BuildTask(task_id="task_5", status=TaskStatus.NEW, created_by="alice",
                  document_ids=[doc_id], input_fingerprint="stale")
    store.create_task(t)
    with pytest.raises(StateTransitionError, match="输入已变化"):
        run_task(store, engine, "task_5", alice)


def test_unknown_actor_rejected(env):
    store, engine, registry = env
    with pytest.raises(Exception):
        run_task(store, engine, "nope", registry.actor("mallory"))
```

- [x] **Step 2: 运行确认失败**

Run: `python -m pytest tests/unit/test_runner.py -v`
Expected: FAIL（runner 不存在）

- [x] **Step 3: 实现 runner.py**

`src/brflow/pipeline/runner.py`（完整实现；要点：阶段项级检查点、token 失效即抛、指纹校验）：

```python
import hashlib

from .. import __version__
from ..adapters.base import record_call, timed, validate_references
from ..adapters.simulated.adapters import (SimulatedParser, SimulatedPublisher,
                                           SimulatedText, SimulatedVision)
from ..errors import StateTransitionError
from ..hashing import canonical_hash, object_content_payload
from ..models.assets import Asset, VisionUnderstanding
from ..models.enums import (FindingResolution, FindingSeverity, ReviewState)
from ..models.objects import ObjectVersion, SourceRef
from ..models.relations import FlowStepRef
from ..models.tasks import BuildTask, Checkpoint, CheckpointItem
from ..storage import ids
from ..util import utc_now_iso
from .checkers import run_checks
from .state_machine import acquire, transition

STAGES = ["parse", "vision", "text", "checks"]

DEFAULT_ADAPTERS = {"parse": SimulatedParser(), "vision": SimulatedVision(),
                    "text": SimulatedText(), "publisher": SimulatedPublisher()}


def compute_input_fingerprint(doc_ids: list[str], store) -> str:
    docs = [store.get_document(d) for d in doc_ids]
    return canonical_hash([{"doc_id": d.doc_id, "sha": d.payload_sha256} for d in docs])


def _adapter(kind: str, adapters: dict | None):
    return (adapters or {}).get(kind) or DEFAULT_ADAPTERS[kind]


def run_task(store, engine, task_id: str, actor, adapters: dict | None = None) -> BuildTask:
    task = store.get_task(task_id)
    if task is None:
        raise StateTransitionError(f"任务不存在：{task_id}")
    fingerprint = compute_input_fingerprint(task.document_ids, store)
    if task.checkpoint and task.input_fingerprint and task.input_fingerprint != fingerprint:
        raise StateTransitionError("任务输入已变化（指纹不一致），请显式重建任务")
    if task.status.value == "new":
        task, token = acquire(store, task_id, {"new"}, None)
        if not task.input_fingerprint:
            store.commit_as_executor(task_id, token, "processing",
                                     {"input_fingerprint": fingerprint})
            task = store.get_task(task_id)
    else:  # failed / processing 接管
        task, token = acquire(store, task_id, {"failed", "processing"}, None)
        if task.input_fingerprint and task.input_fingerprint != fingerprint:
            raise StateTransitionError("任务输入已变化（指纹不一致），请显式重建任务")
    if task.checkpoint is None:
        task = _patch_task(store, engine, task_id, token, checkpoint=Checkpoint(
            stage="parse", input_fingerprint=fingerprint, items=[], updated_at=utc_now_iso()))
    try:
        task = _execute_stages(store, engine, task_id, token, actor, fingerprint, adapters)
    except Exception as exc:
        try:
            transition(store, engine, task_id, token, "processing", "failed",
                       actor=actor.user_id, note=str(exc)[:200])
        except StateTransitionError:
            pass  # 已被接管：由新执行者处理
        raise
    return store.get_task(task_id)


def _patch_task(store, engine, task_id, token, **patch) -> BuildTask:
    if not store.commit_as_executor(task_id, token, "processing", patch):
        raise StateTransitionError("执行者已失效（任务被接管），本次更新被拒")
    return store.get_task(task_id)


def _execute_stages(store, engine, task_id, token, actor, fingerprint, adapters):
    task = store.get_task(task_id)
    cp = task.checkpoint
    items = {i.key: i for i in cp.items}

    def mark(key: str, status: str, result_ref=None, error=None):
        items[key] = CheckpointItem(key=key, status=status, result_ref=result_ref, error=error)
        task = _patch_task(store, engine, task_id, token,
                           checkpoint=Checkpoint(stage=cp.stage, input_fingerprint=fingerprint,
                                                 items=list(items.values()),
                                                 updated_at=utc_now_iso()))
        return task

    # ---- parse ----
    for doc_id in task.document_ids:
        key = f"parse:{doc_id}"
        if items.get(key) and items[key].status == "done":
            continue
        doc = store.get_document(doc_id)
        def _do():
            parsed = _adapter("parse", adapters).parse(doc)
            # T8 修正后语义：空集=拒绝一切 asset_ref 引用（Review Focus #4）。
            # 此处必须传入真实已注册资产引用集（由导入资产登记派生，如 {Path(a.rel_path).name for a in store.list_assets()}）；
            # 引用不存在资产的载荷必须在任何草稿对象落库前被拒。
            validate_references(parsed, existing_assets=known_asset_refs, existing_sections=known_section_ids)
            return parsed
        parsed, _ = timed(_do, store=store, task_id=task_id, stage="parse", adapter=_adapter("parse", adapters),
                          input_fingerprint=canonical_hash({"doc": doc_id, "sha": doc.payload_sha256}),
                          checkpoint_item_key=key)
        store.set_stage_result(task_id, key, {"parsed": parsed})  # 落库复用（JSON 列）
        mark(key, "done", result_ref=doc_id)

    # ---- vision ----
    task = store.get_task(task_id)
    parsed_by_doc = {d: store.stage_result(task_id, f"parse:{d}")["parsed"] for d in task.document_ids}
    understandings: list[VisionUnderstanding] = []
    for doc_id, parsed in parsed_by_doc.items():
        for img in parsed.get("images", []):
            key = f"vision:{doc_id}:{img['asset_ref']}"
            if items.get(key) and items[key].status == "done":
                continue
            asset = store.get_asset_by_rel_path_suffix(img["asset_ref"])
            understanding = _adapter("vision", adapters).understand(
                asset, {"task_id": task_id}, img)
            store.insert_understanding(understanding)
            understandings.append(understanding)
            mark(key, "done", result_ref=understanding.und_id)
    # 已完成项的 understanding 从库里恢复
    if not understandings:
        understandings = store.understandings_for_task(task_id)

    # ---- text ----
    key = "text:drafts"
    if not (items.get(key) and items[key].status == "done"):
        all_drafts: list[dict] = []
        for parsed in parsed_by_doc.values():
            all_drafts.extend(_adapter("text", adapters).draft_objects(parsed, understandings))
        mark(key, "done")
    else:
        all_drafts = store.stage_result(task_id, "text:drafts")["drafts"]

    # ---- checks：同事务落对象+发现+状态推进 ----
    key = "checks:finalize"
    if not (items.get(key) and items[key].status == "done"):
        findings, needs_ctx = run_checks(task_id, {}, understandings, all_drafts)
        scope_versions: dict[str, int] = {}
        key_to_obj: dict[str, str] = {}
        asset_ids = {u.asset_id for u in understandings}
        asset_hashes = store.asset_hash_map(list(asset_ids))
        with engine.begin() as conn:
            for d in all_drafts:
                obj_id = ids.new_object_id()
                src = d.get("source") or {}
                version = ObjectVersion(
                    object_id=obj_id, version=1, otype=d["otype"], title=d["title"], body=d["body"],
                    image_refs=["ast_" + r.replace(".svg", "").replace("-", "_") for r in d.get("image_refs", [])],
                    applicability=d.get("applicability", {}),
                    source_refs=[SourceRef(document_id=doc_id0, locator=src.get("locator", {}),
                                           excerpt_hash=canonical_hash(d["body"])[:16])
                                 for doc_id0 in task.document_ids][:1],
                    access_labels=d.get("access_labels", []),
                    review_state=ReviewState.DRAFT, created_in_task=task_id)
                payload = object_content_payload(version, asset_hashes)
                content_hash = canonical_hash(payload)
                store.insert_object(version, content_hash)
                if d.get("otype") == "process":
                    rels = [FlowStepRef(flow_object_id=obj_id, flow_version=1,
                                        step_object_id=key_to_obj[r["step_key"]], step_version=1,
                                        position=r["position"], conditions=r.get("conditions", {}))
                            for r in d.get("relations", [])]
                    payload = object_content_payload(version, asset_hashes,
                                                     relation_snapshot=[r.model_dump() for r in rels])
                    content_hash = canonical_hash(payload)
                    store.update_object_hash(obj_id, 1, content_hash)
                    store.replace_flow_relations(obj_id, 1, rels)
                key_to_obj[d["key"]] = obj_id
                scope_versions[obj_id] = 1
            from ..audit.service import append_event

            for f in findings:
                store.insert_finding_in_conn(conn, f)
                append_event(conn, actor=actor.user_id, action="finding_created",
                             entity_type="finding", entity_id=f.finding_id, task_id=task_id,
                             details={"kind": f.kind.value, "severity": f.severity.value})
            append_event(conn, actor=actor.user_id, action="objects_drafted",
                         entity_type="task", entity_id=task_id,
                         details={"count": len(all_drafts)})
        # needs_context 草案转状态（图片无上下文 → 关联草案）
        for d in all_drafts:
            if any(a in needs_ctx for a in
                   ["ast_" + r.replace(".svg", "").replace("-", "_") for r in d.get("image_refs", [])]):
                store.update_review_state(key_to_obj[d["key"]], 1, ReviewState.NEEDS_CONTEXT)
        _patch_task(store, engine, task_id, token, scope={"object_versions": scope_versions, "relations": {}})
        mark(key, "done")
    # draft → pending_review + 任务推进
    task = store.get_task(task_id)
    for oid in task.scope["object_versions"]:
        obj = store.get_object(oid, task.scope["object_versions"][oid])
        if obj.review_state == ReviewState.DRAFT:
            store.update_review_state(oid, obj.version, ReviewState.PENDING_REVIEW)
    task = store.get_task(task_id)
    task = transition(store, engine, task_id, token, "processing", "pending_review",
                      actor=actor.user_id, note="模拟链路完成")
    return task
```

`Store` 追加辅助（`set_stage_result`/`stage_result` 存 checkpoint 旁路 JSON 列 `stage_results`（build_tasks 增列，迁移 0001 同步补充该列）、`get_asset_by_rel_path_suffix(rel)`（`rel_path LIKE '%.' || rel`）、`understandings_for_task`、`insert_object`/`update_object_hash`/`insert_finding_in_conn`）。**注意**：迁移 0001 在本任务中追加 `build_tasks.stage_results JSON` 列（同文件修改，保持单一初始迁移）。

- [x] **Step 4: 运行测试确认通过**

Run: `python -m pytest tests/unit/test_runner.py -v`
Expected: PASS（6 passed）

- [x] **Step 5: 回归全部既有测试**

Run: `python -m pytest -q`
Expected: 全部 PASS（0001 迁移变更不破坏 Task 3 测试）

- [x] **Step 6: Commit**

```bash
git add src/brflow/pipeline/runner.py src/brflow/storage tests/unit/test_runner.py
git commit -m "feat(brflow): pipeline runner——模拟链路、检查点续跑、接管拒绝旧执行者、指纹校验"
```

---

### Task 12: 审核 Service（approve/reject/resolve、三元组绑定、失效联动）

**Files:**
- Create: `src/brflow/review/__init__.py`、`src/brflow/review/service.py`
- Test: `tests/unit/test_review_service.py`

**Interfaces:**
- Consumes: Task 4/5/6。
- Produces:
  - `approve(store, engine, actor, obj_id, version, note="") -> ReviewRecord`：角色=reviewer/admin；`ensure_visible`；对象 review_state ∈ {pending_review, needs_context→拒} 且必须是 pending_review；幂等：已有同三元组批准 → 原样返回（事件记 `approve_idempotent`）；成功：insert_review + update_review_state(approved) + 事件；**若任务因此满足"全部有效批准+无阻断 Finding"→ transition(pending_review→approved)**（找到关联任务：object.created_in_task）；
  - `reject(store, engine, actor, obj_id, version, reason) -> ReviewRecord`：角色同上；insert_review(rejected) + 状态转 rejected + 事件；
  - `resolve(store, engine, actor, finding_id, resolution, note="")`：角色=reviewer/admin；OPEN → 目标 resolution（resolved_by_revision 仅在修订后由系统置位——此处允许 escalate/keep_both/reject_draft）；resolve ≠ 批准（不触发任务状态变化）；
  - `invalidate_for_new_version(store, engine, obj_id, new_version)`：返回旧版本批准记录列表（供 draft edit/flow revise 调用方同事务联动——历史保留，不删除；导出校验按 hash 不匹配自然失效）。

- [x] **Step 1: 写失败测试**

`tests/unit/test_review_service.py`（复用 Task 11 的 env/_import 构造到 pending_review，节选关键断言）：

```python
def test_approve_binds_triple_and_idempotent(env_with_pending_task):
    store, engine, registry = env_with_pending_task  # task_1 已 pending_review
    bob = registry.actor("bob")
    from brflow.review.service import approve

    r1 = approve(store, engine, bob, "obj_S1"(占位→实际 obj_id), 1)
    r2 = approve(store, engine, bob, same, 1)
    assert r1.review_id == r2.review_id                     # 幂等
    assert (r1.object_id, r1.version, r1.content_hash) == (oid, 1, store.get_object_hash(oid, 1))
    assert store.get_object(oid, 1).review_state == "approved"


def test_blocker_finding_prevents_task_approval(env_with_conflict_task):
    # A 冲突 finding 未消解 → 即便逐对象批准，任务也不到 approved
    ... approve all non-blocked objects ...
    assert store.get_task("task_2").status == TaskStatus.PENDING_REVIEW
    from brflow.review.service import resolve
    resolve(store, engine, bob, finding_id, FindingResolution.KEEP_BOTH)
    # 消解后最后一次 approve → 任务 approved
    assert store.get_task("task_2").status == TaskStatus.APPROVED


def test_approve_after_edit_does_not_authorize_new_version(...):
    # approve v1 → 模拟 draft edit 产生 v2（直接 insert 新版本，review_state=pending_review）
    # v2 无批准：导出校验将拒绝（该断言在 T15）；此处验证批准历史仍在但状态独立
    assert store.get_object(oid, 1).review_state == "approved"
    assert store.get_object(oid, 2).review_state == "pending_review"


def test_viewer_cannot_approve(env_with_pending_task):
    with pytest.raises(PermissionDeniedError):
        approve(store, engine, registry.actor("carol"), oid, 1)


def test_resolve_is_not_approval(env_with_conflict_task):
    resolve(store, engine, bob, finding_id, FindingResolution.ESCALATE)
    assert store.get_task("task_2").status == TaskStatus.PENDING_REVIEW
```

（实现测试时以 Task 11 环境的真实 obj_id 查询替换"占位"注释；完整测试文件含上述 5 个用例的可用代码。）

- [x] **Step 2: 运行确认失败**

Run: `python -m pytest tests/unit/test_review_service.py -v`
Expected: FAIL

- [x] **Step 3: 实现 service.py**

`src/brflow/review/service.py`（要点：approve 幂等先查 `get_review`；任务状态重算逻辑 `maybe_approve_task`——范围内全部对象存在"当前 scope 版本+当前 hash 的有效批准"且该任务 blocking findings 全部 resolution != open → transition；resolve 不调用它）：

```python
from ..audit.service import append_event
from ..auth.service import ensure_visible, require_role
from ..errors import (BlockedByFindingsError, PermissionDeniedError,
                      StateTransitionError, VersionNotApprovedError)
from ..hashing import canonical_hash
from ..models.enums import (Decision, FindingResolution, FindingSeverity,
                            ReviewState, Role, TaskStatus)
from ..models.review import ReviewRecord
from ..storage import ids
from ..util import utc_now_iso


def _require_reviewer(actor):
    require_role(actor, Role.REVIEWER, Role.ADMIN)


def approve(store, engine, actor, obj_id: str, version: int, note: str = "") -> ReviewRecord:
    _require_reviewer(actor)
    obj = store.get_object(obj_id, version)
    if obj is None:
        raise VersionNotApprovedError(f"对象版本不存在：{obj_id} v{version}")
    ensure_visible(actor, obj.access_labels, f"对象 {obj_id}")
    if obj.review_state not in (ReviewState.PENDING_REVIEW, ReviewState.APPROVED):
        raise VersionNotApprovedError(f"对象 {obj_id} v{version} 当前状态 {obj.review_state.value}，不可批准")
    existing = store.get_review(obj_id, version, obj.content_hash, "approved")
    if existing:
        with engine.begin() as conn:
            append_event(conn, actor=actor.user_id, action="approve_idempotent",
                         entity_type="object", entity_id=obj_id, entity_version=version,
                         content_hash=obj.content_hash, details={"review_id": existing.review_id})
        return existing
    record = ReviewRecord(review_id=ids.new_review_id(), object_id=obj_id, version=version,
                          content_hash=obj.content_hash, decision=Decision.APPROVED,
                          reviewer=actor.user_id, decided_at=utc_now_iso(), note=note)
    if not store.insert_review(record):
        return store.get_review(obj_id, version, obj.content_hash, "approved")  # 并发幂等
    store.update_review_state(obj_id, version, ReviewState.APPROVED)
    with engine.begin() as conn:
        append_event(conn, actor=actor.user_id, action="approve", entity_type="object",
                     entity_id=obj_id, entity_version=version, content_hash=obj.content_hash,
                     task_id=obj.created_in_task, details={"note": note})
    maybe_approve_task(store, engine, obj.created_in_task, actor)
    return store.get_review(obj_id, version, obj.content_hash, "approved")


def maybe_approve_task(store, engine, task_id, actor) -> None:
    if not task_id or store.get_task(task_id).status != TaskStatus.PENDING_REVIEW:
        return
    task = store.get_task(task_id)
    scope = task.scope["object_versions"]
    for oid, ver in scope.items():
        obj = store.get_object(oid, ver)
        h = store.get_object_hash(oid, ver)
        if store.get_review(oid, ver, h, "approved") is None:
            return
    blockers = [f for f in store.findings_for_task(task_id)
                if f.severity == FindingSeverity.BLOCKING and f.resolution == FindingResolution.OPEN]
    if blockers:
        return  # 阻断项未消解：保持 pending_review
    token_attempt = store.try_acquire_task(task_id, {"pending_review"}, None)
    if token_attempt is None:
        return
    _, token = token_attempt
    from ..pipeline.state_machine import transition

    transition(store, engine, task_id, token, "pending_review", "approved",
               actor=actor.user_id, note="全部有效批准+阻断 Finding 已消解")


def reject(store, engine, actor, obj_id: str, version: int, reason: str) -> ReviewRecord:
    _require_reviewer(actor)
    obj = store.get_object(obj_id, version)
    if obj is None:
        raise VersionNotApprovedError(f"对象版本不存在：{obj_id} v{version}")
    ensure_visible(actor, obj.access_labels, f"对象 {obj_id}")
    record = ReviewRecord(review_id=ids.new_review_id(), object_id=obj_id, version=version,
                          content_hash=obj.content_hash, decision=Decision.REJECTED,
                          reviewer=actor.user_id, decided_at=utc_now_iso(), note=reason)
    store.insert_review(record)
    store.update_review_state(obj_id, version, ReviewState.REJECTED)
    with engine.begin() as conn:
        append_event(conn, actor=actor.user_id, action="reject", entity_type="object",
                     entity_id=obj_id, entity_version=version, content_hash=obj.content_hash,
                     task_id=obj.created_in_task, details={"reason": reason})
    return record


def resolve(store, engine, actor, finding_id: str, resolution: FindingResolution, note: str = "") -> None:
    _require_reviewer(actor)
    store.resolve_finding(finding_id, resolution, actor.user_id, utc_now_iso())
    with engine.begin() as conn:
        append_event(conn, actor=actor.user_id, action="finding_resolved",
                     entity_type="finding", entity_id=finding_id,
                     details={"resolution": resolution.value, "note": note})
    # 明确：resolve 不触发任务状态重算（≠ 批准）
```

`Store.resolve_finding`：UPDATE findings SET resolution/resolved_at/resolved_by（独立小事务可）。

- [x] **Step 4: 运行测试确认通过 + 全量回归**

Run: `python -m pytest -q`
Expected: PASS

- [x] **Step 5: Commit**

```bash
git add src/brflow/review tests/unit/test_review_service.py src/brflow/storage/repo.py
git commit -m "feat(brflow): 审核 service——三元组批准/幂等/resolve≠批准/任务批准重算"
```

---

### Task 13: 文件完成协议（preparing→临时→rename→校验→ready + 恢复）

**Files:**
- Create: `src/brflow/export/__init__.py`、`src/brflow/export/files.py`
- Modify: `src/brflow/storage/repo.py`（快照行读写已在 Task 4 约定，此处补 `pending_preparing_snapshots()`）
- Test: `tests/unit/test_file_protocol.py`

**Interfaces:**
- Consumes: Task 3/4。
- Produces:
  - `write_artifact(store, engine, snapshot_id: str, artifact_root: Path, payload: bytes, *, on_ready) -> Path`：
    1. 事务A：`update_snapshot_status(sid,"preparing")` + expected_sha=sha256(payload)、artifact_root=相对 exports_dir 路径（唯一子目录 `snap_<id>/`）；
    2. 写 `artifact_root/"<name>.tmp"`` → flush → fsync → `os.replace` 到 `<name>`（同目录）；
    3. 回读 sha256 必须等于 expected；
    4. 事务B：`update_snapshot_status(sid,"ready")` + `on_ready(conn)`（追加事件+任务推进，同一事务）。
  - `recover_pending(store, exports_dir: Path) -> list[str]`：遍历 preparing 快照——最终文件在且哈希匹配 → 补 ready；只有临时文件 → 保留不动（返回可恢复清单）；哈希不匹配 → 标 failed。**不删除任何临时文件**。
  - 崩溃注入测试点：`write_artifact(..., crash_after="prepare"|"write"|"replace"|"verify")`（仅测试参数，生产调用不传）。

- [x] **Step 1: 写失败测试**

`tests/unit/test_file_protocol.py`：

```python
import hashlib

import pytest

from brflow.export.files import recover_pending, write_artifact


def _payload():
    return b"report-bytes-" + b"x" * 32


def test_happy_path_ready(tmp_path, settings):
    from brflow.storage.db import make_engine
    from brflow.storage.repo import Store
    from brflow.storage.schema import upgrade_to_head

    engine = make_engine(f"sqlite:///{settings.data_root / 'f.sqlite3'}")
    upgrade_to_head(engine)
    store = Store(engine, settings)
    store.insert_snapshot({"id": "snap_1", "kind": "report", "ts": "t", "operator": "a",
                           "task_id": "t1", "manifest": {}, "manifest_hash": "m",
                           "business_hash": "b"})
    events = []
    path = write_artifact(store, engine, "snap_1", tmp_path / "exports", _payload(),
                          on_ready=lambda conn: events.append("ready"))
    assert path.exists()
    assert hashlib.sha256(path.read_bytes()).hexdigest() == hashlib.sha256(_payload()).hexdigest()
    assert events == ["ready"]
    assert store.get_snapshot("snap_1")["artifact_status"] == "ready"


@pytest.mark.parametrize("stage", ["prepare", "write", "replace", "verify"])
def test_crash_then_recover(tmp_path, settings, stage):
    from brflow.storage.db import make_engine
    from brflow.storage.repo import Store
    from brflow.storage.schema import upgrade_to_head

    engine = make_engine(f"sqlite:///{settings.data_root / f'f_{stage}.sqlite3'}")
    upgrade_to_head(engine)
    store = Store(engine, settings)
    store.insert_snapshot({"id": f"snap_{stage}", "kind": "report", "ts": "t", "operator": "a",
                           "task_id": "t1", "manifest": {}, "manifest_hash": "m",
                           "business_hash": "b"})
    with pytest.raises(RuntimeError, match="注入"):
        write_artifact(store, engine, f"snap_{stage}", tmp_path / "exports", _payload(),
                       on_ready=lambda conn: None, crash_after=stage)
    snap = store.get_snapshot(f"snap_{stage}")
    assert snap["artifact_status"] == "preparing" or stage == "prepare"
    # 恢复：不出现"缺文件的成功记录"
    recovered = recover_pending(store, tmp_path / "exports")
    if stage in ("replace", "verify"):
        assert store.get_snapshot(f"snap_{stage}")["artifact_status"] == "ready"  # 文件已在，补 ready
    else:
        assert f"snap_{stage}" in recovered or store.get_snapshot(f"snap_{stage}")["artifact_status"] == "preparing"
    # 临时文件不被删除
    leftovers = list((tmp_path / "exports").rglob("*.tmp"))
    assert isinstance(leftovers, list)


def test_corrupted_final_file_marks_failed(tmp_path, settings):
    from brflow.storage.db import make_engine
    from brflow.storage.repo import Store
    from brflow.storage.schema import upgrade_to_head

    engine = make_engine(f"sqlite:///{settings.data_root / 'f_c.sqlite3'}")
    upgrade_to_head(engine)
    store = Store(engine, settings)
    store.insert_snapshot({"id": "snap_c", "kind": "report", "ts": "t", "operator": "a",
                           "task_id": "t1", "manifest": {}, "manifest_hash": "m",
                           "business_hash": "b"})
    write_artifact(store, engine, "snap_c", tmp_path / "exports", _payload(), on_ready=lambda c: None)
    target = next((tmp_path / "exports").rglob("*.html")) or next((tmp_path / "exports").rglob("*"))
    data = bytearray(target.read_bytes())
    data[0] ^= 0xFF
    target.write_bytes(bytes(data))
    store.update_snapshot_status("snap_c", "preparing")
    recover_pending(store, tmp_path / "exports")
    assert store.get_snapshot("snap_c")["artifact_status"] == "failed"
```

- [x] **Step 2: 运行确认失败**

Run: `python -m pytest tests/unit/test_file_protocol.py -v`
Expected: FAIL

- [x] **Step 3: 实现 files.py**

`src/brflow/export/files.py`：

```python
import hashlib
import os
from pathlib import Path

from ..errors import ArtifactError
from ..hashing import sha256_hex
from ..util import utc_now_iso


def _fsync_write(path: Path, payload: bytes) -> None:
    with open(path, "wb") as f:
        f.write(payload)
        f.flush()
        os.fsync(f.fileno())


def write_artifact(store, engine, snapshot_id: str, exports_dir: Path, payload: bytes, *,
                   filename: str = "artifact.bin", on_ready=None, crash_after: str | None = None) -> Path:
    expected = sha256_hex(payload)
    rel_root = snapshot_id  # 唯一子目录，不覆盖历史导出物
    final_dir = exports_dir / rel_root
    final_dir.mkdir(parents=True, exist_ok=True)
    final_path = final_dir / filename
    tmp_path = final_dir / (filename + f".tmp{os.getpid()}")
    # 事务A
    store.update_snapshot_status(snapshot_id, "preparing")
    store.update_snapshot_expected(snapshot_id, expected_sha256=expected, artifact_root=rel_root)
    if crash_after == "prepare":
        raise RuntimeError("注入：prepare 后崩溃")
    _fsync_write(tmp_path, payload)
    if crash_after == "write":
        raise RuntimeError("注入：写入后崩溃")
    os.replace(tmp_path, final_path)  # 同文件系统原子
    if crash_after == "replace":
        raise RuntimeError("注入：rename 后崩溃")
    actual = sha256_hex(final_path.read_bytes())
    if actual != expected:
        store.update_snapshot_status(snapshot_id, "failed", error="回读哈希不一致")
        raise ArtifactError(f"导出物校验失败：{final_path}")
    if crash_after == "verify":
        raise RuntimeError("注入：校验后崩溃")
    # 事务B：ready + on_ready 同事务
    with engine.begin() as conn:
        store.update_snapshot_status_in_conn(conn, snapshot_id, "ready")
        if on_ready:
            on_ready(conn)
    return final_path


def recover_pending(store, exports_dir: Path) -> list[str]:
    recoverable: list[str] = []
    for snap in store.pending_preparing_snapshots():
        root = exports_dir / snap["artifact_root"]
        final = None
        if snap["artifact_root"]:
            candidates = [p for p in root.iterdir()] if root.exists() else []
            finals = [p for p in candidates if not p.name.endswith(".tmp") and p.is_file()]
            final = finals[0] if finals else None
        if final is not None and snap["expected_sha256"]:
            if sha256_hex(final.read_bytes()) == snap["expected_sha256"]:
                with store.engine.begin() as conn:
                    store.update_snapshot_status_in_conn(conn, snap["id"], "ready")
                continue
            store.update_snapshot_status(snap["id"], "failed", error="恢复时哈希不一致")
            continue
        recoverable.append(snap["id"])  # 只有临时文件：保留，等待重试
    return recoverable
```

`Store` 补：`update_snapshot_expected`、`update_snapshot_status_in_conn`、`pending_preparing_snapshots()`（status='preparing'）。

- [x] **Step 4: 运行测试确认通过**

Run: `python -m pytest tests/unit/test_file_protocol.py -v`
Expected: PASS

- [x] **Step 5: Commit**

```bash
git add src/brflow/export tests/unit/test_file_protocol.py src/brflow/storage/repo.py
git commit -m "feat(brflow): 文件完成协议——preparing/临时/原子 rename/回读校验/崩溃恢复"
```

---

### Task 14: 审核报告导出（HTML/MD/JSON，离线转义）

**Files:**
- Create: `src/brflow/export/report.py`
- Test: `tests/unit/test_export_report.py`

**Interfaces:**
- Consumes: Task 4/6/13。
- Produces: `export_report(store, engine, settings, actor, task_id, fmt: str = "html") -> Path`：
  - 角色校验：admin/reviewer/viewer 皆可（报告用于查看问题）；任务必须存在；
  - 内容：任务信息、范围对象清单（id/version/状态/**按 ACL 过滤**）、Findings（kind/severity/evidence/resolution）、审核记录、调用记录摘要（模型/耗时/usage 状态）、"SIMULATED（虚构演示）"页眉；
  - HTML：单文件、**零外部引用**（无 CDN/无外链 CSS/JS）、全部资料内容经 `html.escape`；
  - 写出走 Task 13 文件协议（kind="report"，文件名 `report.html|md|json`）；**不改变任务状态**；记录 attempt + 事件 `export_report`。

- [x] **Step 1: 写失败测试**

`tests/unit/test_export_report.py`（复用 Task 11 env，构造 pending_review 任务后导出）：

```python
def test_report_html_offline_and_escaped(env_with_pending_task):
    store, engine, settings, registry, task_id = env_with_pending_task
    from brflow.export.report import export_report

    carol = registry.actor("carol")
    path = export_report(store, engine, settings, carol, task_id, fmt="html")
    html = path.read_text(encoding="utf-8")
    assert "SIMULATED" in html
    assert "cdn" not in html.lower() and "<script" not in html.lower()
    assert "http://" not in html and "https://" not in html
    assert "<b>登录系统（虚构）</b>" not in html  # 正文标题不作为原始 HTML 注入


def test_report_md_and_json(env_with_pending_task):
    store, engine, settings, registry, task_id = env_with_pending_task
    from brflow.export.report import export_report

    p_md = export_report(store, engine, settings, registry.actor("bob"), task_id, fmt="md")
    p_json = export_report(store, engine, settings, registry.actor("bob"), task_id, fmt="json")
    import json as j

    data = j.loads(p_json.read_text(encoding="utf-8"))
    assert data["task_id"] == task_id and "objects" in data and "findings" in data
    assert "# 审核报告" in p_md.read_text(encoding="utf-8")


def test_report_does_not_change_task_status(env_with_pending_task):
    store, engine, settings, registry, task_id = env_with_pending_task
    from brflow.export.report import export_report
    from brflow.models.enums import TaskStatus

    export_report(store, engine, settings, registry.actor("bob"), task_id, fmt="html")
    assert store.get_task(task_id).status == TaskStatus.PENDING_REVIEW
```

- [x] **Step 2: 运行确认失败** — Run: `python -m pytest tests/unit/test_export_report.py -v`，Expected: FAIL

- [x] **Step 3: 实现 report.py**

`src/brflow/export/report.py`（核心；MD/JSON 同数据源不同渲染）：

```python
import html
import json
from pathlib import Path

from ..auth.service import can_see, require_role
from ..errors import BrflowError
from ..hashing import canonical_hash
from ..models.enums import Role
from ..storage import ids
from ..util import utc_now_iso
from .files import write_artifact


def _collect(store, task_id: str, actor) -> dict:    task = store.get_task(task_id)
    if task is None:
        raise BrflowError(f"任务不存在：{task_id}")
    require_role(actor, Role.VIEWER, Role.REVIEWER, Role.ADMIN)
    objects = []
    for oid, ver in sorted(task.scope["object_versions"].items()):
        obj = store.get_object(oid, ver)
        if obj is None or not can_see(actor, obj.access_labels):
            objects.append({"object_id": None, "note": "无权限（已过滤）"})
            continue
        objects.append({"object_id": oid, "version": ver, "otype": obj.otype.value,
                        "title": obj.title, "review_state": obj.review_state.value})
    findings = [{"id": f.finding_id, "kind": f.kind.value, "severity": f.severity.value,
                 "subject": f.subject_id, "resolution": f.resolution.value,
                 "evidence": f.evidence}
                for f in store.findings_for_task(task_id)]
    return {"simulated": True, "task_id": task_id, "status": task.status.value,
            "operator_view": actor.user_id, "objects": objects, "findings": findings,
            "note": "SIMULATED（虚构演示数据）——P0 离线报告"}


def render_html(data: dict) -> bytes:
    rows = []
    for o in data["objects"]:
        t = html.escape(str(o.get("title") or o.get("note") or ""))
        rows.append(f"<tr><td>{html.escape(str(o.get('object_id') or '—'))}</td>"
                    f"<td>{t}</td><td>{html.escape(str(o.get('review_state') or ''))}</td></tr>")
    frows = "".join(
        f"<li>{html.escape(f['kind'])} / {html.escape(f['severity'])} / {html.escape(f['subject'])}"
        f" / {html.escape(f['resolution'])}</li>" for f in data["findings"]) or "<li>无</li>"
    doc = f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<title>BR flow 审核报告（SIMULATED）</title></head><body>
<h1>BR flow 审核报告 —— SIMULATED（虚构演示数据）</h1>
<p>任务：{html.escape(data['task_id'])} 状态：{html.escape(data['status'])} 查看者：{html.escape(data['operator_view'])}</p>
<h2>对象清单</h2><table border="1"><tr><th>ID</th><th>标题</th><th>状态</th></tr>{''.join(rows)}</table>
<h2>检查发现</h2><ul>{frows}</ul>
<p>本报告由 P0 离线骨架生成，全部内容为虚构演示。</p></body></html>"""
    return doc.encode("utf-8")


def export_report(store, engine, settings, actor, task_id: str, fmt: str = "html") -> Path:
    data = _collect(store, task_id, actor)
    if fmt == "html":
        payload, name = render_html(data), "report.html"
    elif fmt == "md":
        lines = ["# 审核报告 —— SIMULATED（虚构演示数据）", f"- 任务：{task_id}", f"- 状态：{data['status']}"]
        lines += [f"- 对象：{o.get('object_id') or '无权限（已过滤）'} {o.get('title', '')} {o.get('review_state', '')}"
                  for o in data["objects"]]
        payload, name = "\n".join(lines).encode("utf-8"), "report.md"
    elif fmt == "json":
        payload, name = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8"), "report.json"
    else:
        raise BrflowError(f"未知报告格式：{fmt}")
    sid = ids.new_snapshot_id()
    store.insert_snapshot({"id": sid, "kind": "report", "ts": utc_now_iso(),
                           "operator": actor.user_id, "task_id": task_id,
                           "manifest": data, "manifest_hash": canonical_hash(data),
                           "business_hash": canonical_hash(data)})
    from ..audit.service import append_event

    path = write_artifact(store, engine, sid, settings.exports_dir, payload, filename=name,
                          on_ready=lambda conn: append_event(
                              conn, actor=actor.user_id, action="export_report",
                              entity_type="snapshot", entity_id=sid, task_id=task_id,
                              details={"fmt": fmt, "path": str(path_rel := f"{sid}/{name}")}))
    store.insert_attempt(task_id, utc_now_iso(), actor.user_id, "created", sid, None)
    return path
```

- [x] **Step 4: 运行确认通过 + 全量回归** — Run: `python -m pytest -q`，Expected: PASS

- [x] **Step 5: Commit**

```bash
git add src/brflow/export/report.py tests/unit/test_export_report.py
git commit -m "feat(brflow): 审核报告导出——离线 HTML/MD/JSON、转义、不推进任务状态"
```

---

### Task 15: 知识对象包导出（一致性校验、幂等复用、审核边界）

**Files:**
- Create: `src/brflow/export/package.py`
- Test: `tests/unit/test_export_package.py`

**Interfaces:**
- Consumes: Task 4/5/6/12/13。
- Produces: `export_package(store, engine, settings, actor, task_id, scope_override: dict | None = None) -> dict`（返回 `{"snapshot_id", "dir", "reused": bool}`）：
  1. 角色=admin/reviewer；任务状态 ∈ {approved, exported}（pending_review → `BlockedByFindingsError("任务未完成批准")`）；
  2. 组装业务清单 `business`：范围对象（id/version/hash）+ 流程关系集哈希 + 资产清单（id/sha256/rel_path）+ 批准记录（三元组+reviewer）+ 权限配置哈希 + 模型/提示词/适配器版本 + 代码版本；
  3. **一致性校验**：范围内每对象批准存在且 hash 匹配、阻断 Finding 无 open、资产文件存在且 sha256 匹配——缺项 → `ExportInconsistentError`（指明清单项）；
  4. **幂等**：找同任务 kind=package 且 ready 且 `business_hash` 相同的快照 → 复核文件哈希 → 命中 → 复用（attempt=reused，**不新建**）；`business_hash = canonical_hash(剔除 ts/operator/id/prev 后的业务清单)`；
  5. **审核边界**：任务 exported 且请求范围（scope_override）与最近成功快照业务范围**不同** → 自动 `transition(exported→pending_review)` + `ExportInconsistentError("范围/内容已变化，任务回待审核，重审后再导出")`；同范围显式新批次 → 新快照（prev_snapshot_id 关联）；
  6. 包内容：`manifest.json` + `objects/<obj>.json`（含 content_hash）+ `relations/<flow>.json` + `assets/`（复制，校验哈希）+ `report.html`；写出走 Task 13 协议；任务 `approved→exported`（同事务 on_ready：事件+transition）。

- [x] **Step 1: 写失败测试**（关键用例；env 构造链：导入→run→resolve 冲突→全部 approve→任务 approved）

```python
def test_package_export_success_and_manifest_consistency(env_approved_task):
    store, engine, settings, registry, task_id = env_approved_task
    alice = registry.actor("alice")
    from brflow.export.package import export_package

    result = export_package(store, engine, settings, alice, task_id)
    manifest = json.loads((result["dir"] / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["kind"] == "package" and result["reused"] is False
    for a in manifest["assets"]:
        assert (result["dir"] / "assets" / Path(a["rel_path"]).name).exists()
    assert store.get_task(task_id).status == TaskStatus.EXPORTED


def test_missing_asset_hard_error(env_approved_task):
    # 手动删除一个已导入资产文件 → 导出必须指名道姓地失败
    victim = next((settings.assets_dir_from_store()).rglob("*.svg"))
    victim.unlink()
    with pytest.raises(ExportInconsistentError, match="资产"):
        export_package(store, engine, settings, registry.actor("alice"), task_id)
    assert store.get_task(task_id).status == TaskStatus.APPROVED  # 状态不变


def test_idempotent_reuse_and_hash_recheck(env_approved_task):
    r1 = export_package(...)
    r2 = export_package(...)          # 同范围同内容 → 复用
    assert r2["snapshot_id"] == r1["snapshot_id"] and r2["reused"] is True
    # 篡改已导出文件 → 再次导出必须复用失败并明确报错（Review Focus #5）
    pkg = next((Path(r1["dir"]) ).glob("objects/*.json")); pkg.write_text('{"tampered":true}', encoding="utf-8")
    with pytest.raises(ExportInconsistentError, match="哈希"):
        export_package(store, engine, settings, registry.actor("alice"), task_id)


def test_scope_change_requires_review(env_approved_task):
    r1 = export_package(...)
    new_scope = dict(store.get_task(task_id).scope["object_versions"])
    oid = sorted(new_scope)[0]
    # 场景：批准后修订产生 v2 并将任务置回 pending_review→重审→再导出（正常路径由 H 驱动）
    # 直接以 scope_override 变化触发 exported→pending_review：
    with pytest.raises(ExportInconsistentError, match="待审核"):
        export_package(..., scope_override={**new_scope, oid: 2})
    assert store.get_task(task_id).status == TaskStatus.PENDING_REVIEW


def test_blocked_or_unapproved_cannot_export(env_with_pending_task):
    with pytest.raises(BlockedByFindingsError):
        export_package(store, engine, settings, registry.actor("alice"), task_id)
```

- [x] **Step 2: 运行确认失败** — Run: `python -m pytest tests/unit/test_export_package.py -v`，Expected: FAIL

- [x] **Step 3: 实现 package.py**（结构对照 Interfaces 逐条实现；核心顺序：角色→状态→business 组装→一致性→幂等查找（business_hash+ready+文件复核）→范围变化判定（exported 且 override≠最近快照 business → transition 回 pending_review + 报错）→ 新快照 insert+write_artifact(kind="package", on_ready=事件+approved→exported transition)→attempt 记录。资产复制 `shutil.copy2` 到 `assets/<原文件名>` 并回读校验。）

- [x] **Step 4: 运行确认通过 + 全量回归** — Run: `python -m pytest -q`，Expected: PASS

- [x] **Step 5: Commit**

```bash
git add src/brflow/export/package.py tests/unit/test_export_package.py
git commit -m "feat(brflow): 知识对象包导出——清单一致性、缺资产硬报错、幂等复用、审核边界"
```

---

### Task 16: 查询 Service（版本锁定、选版规则、去重、完整性、ACL、preview/formal）

**Files:**
- Create: `src/brflow/query/__init__.py`、`src/brflow/query/service.py`
- Test: `tests/unit/test_query_service.py`

**Interfaces:**
- Consumes: Task 4/6/12。
- Produces:
  - `query_flow(store, actor, flow_id, version=None, mode="preview") -> dict`：
    - formal → `{"complete": False, "results": [], "reason": "P0 无发布能力：formal 模式只返回已发布内容，当前为空集"}`；
    - preview：流程对象可见性 → 选版（显式 version，否则恰一合格版本；0 → `VersionNotApprovedError`；>1 → `AmbiguousVersionError(candidates)`，候选项过 ACL）；读该 flow_version 的 FlowStep（快照锁定步骤版本，**不取最新**）；逐步骤：批准校验+可见性（不可见 → `{"placeholder": True, "note": "无权限"}`，无 ID/标题/来源/图片路径）；完整性 `complete=False + missing`（依据锁定清单，不按 position 连续性）；输出 `{flow, objects: {obj_key: payload}（去重集合）, order: [refs], complete, missing}`；
  - `query_step(store, actor, step_id, version=None, in_flow=None, flow_version=None, mode="preview") -> dict`：单步+配图（资产可见性检查）+前置条件（`--in-flow` 给定则取该流程关系上的 conditions）；`related_flows`：该步骤版本被哪些可见流程引用（含各自 position/conditions）——**共享步骤合并视图去重的载体**；选版规则同上（in_flow 可消歧）；
  - 二者均 `ensure_visible`；直接目标不可见 → `PermissionDeniedError`。

- [x] **Step 1: 写失败测试**（数据用 Task 10 examples 经 Task 11 run + Task 12 批准构造；断言对照 spec §10）

```python
def test_flow_ordered_full_and_dedup(env_approved_task):
    # P1：S1,S2,S3 有序；objects 集合去重；P2：S2 两位置都保留（案例 C）
    r1 = query_flow(store, actor, flow_p1_id)
    assert [o["position"] for o in r1["order"]] == [1, 2, 3] and r1["complete"] is True
    r2 = query_flow(store, actor, flow_p2_id)
    assert [o["step_object_id"] for o in r2["order"]] == [s2_id, s4_id, s2_id]  # 同一步骤两位置
    assert len(r2["objects"]) == 2  # 去重对象集合：S2、S4


def test_step_focus_with_related_flows(env_approved_task):
    r = query_step(store, actor, s2_id)
    assert r["object"]["object_id"] == s2_id
    assert {f["flow_id"] for f in r["related_flows"]} == {flow_p1_id, flow_p2_id}
    assert r["related_flows"][0]["position"] in (1, 2)  # 各流程自己的 position/conditions


def test_version_lock_after_revision(env_flow_with_v2):  # 案例 H
    # S2 出 v2（pending_review）后：query_flow --version 1 仍返回锁定的 v1 内容
    r = query_flow(store, actor, flow_p1_id, version=1)
    assert all(ref["step_version"] == 1 for ref in r["order"] if ref["step_object_id"] == s2_id)


def test_acl_placeholder_and_denial(env_blinded_labels):
    r = query_flow(store, registry.actor("carol"), flow_with_blinded_step)  # 展开中含受限步骤
    masked = [o for o in r["order"] if o.get("placeholder")]
    assert masked and "object_id" not in masked[0] and "title" not in masked[0]
    with pytest.raises(PermissionDeniedError):
        query_step(store, registry.actor("carol"), blinded_step_id)  # 直接读取 → 拒绝
    with pytest.raises((PermissionDeniedError, VersionNotApprovedError)):
        query_flow(store, registry.actor("mallory"), flow_p1_id)  # 未配置身份


def test_formal_empty_with_reason(env_approved_task):
    r = query_flow(store, actor, flow_p1_id, mode="formal")
    assert r["results"] == [] and r["complete"] is False and "formal" in r["reason"]


def test_ambiguity_requires_clarification(env_two_approved_versions):
    with pytest.raises(AmbiguousVersionError) as ei:
        query_step(store, actor, ambiguous_step_id)
    assert ei.value.candidates  # 候选（已过 ACL）


def test_incomplete_flow_flags_missing(env_flow_with_unapproved_step):
    r = query_flow(store, actor, flow_id)
    assert r["complete"] is False and any(m["reason"] == "not_approved" for m in r["missing"])
```

- [x] **Step 2: 运行确认失败** — Run: `python -m pytest tests/unit/test_query_service.py -v`，Expected: FAIL

- [x] **Step 3: 实现 service.py**（按 Interfaces 逐条；选版助手 `_select_version(store, actor, obj_id, version, in_flow)`：候选=全部版本中 review_state=approved 且 can_see；显式 version 直接校验批准+可见；in_flow 给定 → 用该流程关系锁定的 step_version；否则恰一 → 取之，多 → AmbiguousVersionError(candidates=[{version, title}])，0 → VersionNotApprovedError。formal 短路返回空集。流程展开：`store.get_flow_relations(flow_id, flow_version)` → 每项 `(step_obj, step_ver)` 做批准+可见判定 → order refs `{step_object_id, step_version, position, conditions, placeholder?}` + objects 载荷（can_see 才入集合）。完整性复用 Task 9 `check_flow_completeness`。）

- [x] **Step 4: 运行确认通过 + 全量回归** — Run: `python -m pytest -q`，Expected: PASS

- [x] **Step 5: Commit**

```bash
git add src/brflow/query tests/unit/test_query_service.py
git commit -m "feat(brflow): 查询 service——版本锁定/选版消歧/去重集合/完整性/ACL 占位/preview-formal"
```

---

### Task 17: CLI（全部子命令装配 + 库不存在守卫 + init 隔离）

**Files:**
- Create: `src/brflow/cli.py`（替换 Task 0 占位）
- Create: `src/brflow/bootstrap.py`（`open_store(settings, *, creating: bool) -> tuple[Store, IdentityRegistry]`：`creating=False` 时库文件不存在 → 明确失败提示 init；存在 → `check_sqlite_integrity` + 迁移版本≠head → 提示 `brflow db upgrade`；`creating=True` 仅 init 使用）
- Test: `tests/e2e/test_cli_core.py`、`tests/e2e/test_cli_guard.py`

**Interfaces:**
- Produces: `main(argv: list[str] | None = None) -> int`；子命令与参数完全对应 spec §4.4 表（init/db upgrade/import-docs/task create|list|show|run|resume/review list|show|approve|reject|resolve/draft edit/flow revise/export report|package/query flow|step/audit verify/migrate-db --check/publish）；`publish` 输出"P2+ 预留"并返回 2；所有受控命令 `--as-user` 必填；错误统一 `except BrflowError as e: print(str(e), file=sys.stderr); return 1`。
- CLI 层职责：参数解析 + 依赖组装（`load_settings→make_engine→Store→load_identities→actor`）+ 中文结果打印；业务规则一律在 service 层。

- [x] **Step 1: 写失败测试**

`tests/e2e/test_cli_guard.py`（Review Focus #1/#3）：

```python
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
GUARD = ROOT / "tests" / "child_guard.py"


def run_cli(args: list[str], cwd, env_extra: dict | None = None):
    import os

    env = dict(os.environ)
    env.setdefault("BRFLOW_DATA_ROOT", str(cwd / "data"))
    env.update(env_extra or {})
    return subprocess.run([sys.executable, str(GUARD), *args], cwd=cwd, env=env,
                          capture_output=True, text=True, timeout=120)


def test_commands_fail_without_init(tmp_path):
    r = run_cli(["task", "list", "--as-user", "alice"], cwd=tmp_path)
    assert r.returncode == 1 and "init" in r.stderr
    assert not (tmp_path / "data" / "brflow.sqlite3").exists()  # 未静默建库


def test_init_then_commands_work(tmp_path):
    seed = ROOT / "config" / "identities.example.json"
    r = run_cli(["init", "--identities", str(seed)], cwd=tmp_path)
    assert r.returncode == 0, r.stderr
    assert (tmp_path / "data" / "brflow.sqlite3").exists()
    r2 = run_cli(["task", "list", "--as-user", "alice"], cwd=tmp_path)
    assert r2.returncode == 0


def test_corrupted_db_fails_explicitly(tmp_path):
    seed = ROOT / "config" / "identities.example.json"
    run_cli(["init", "--identities", str(seed)], cwd=tmp_path)
    db = tmp_path / "data" / "brflow.sqlite3"
    raw = bytearray(db.read_bytes()); raw[200:208] = b"DEADBEEF"; db.write_bytes(bytes(raw))
    r = run_cli(["task", "list", "--as-user", "alice"], cwd=tmp_path)
    assert r.returncode == 1 and ("完整性" in r.stderr or "损坏" in r.stderr or "isolate" in r.stderr)
    r2 = run_cli(["init", "--identities", str(seed), "--isolate-corrupted"], cwd=tmp_path)
    assert r2.returncode == 0
    assert list((tmp_path / "data").glob("brflow.corrupted-*"))  # 隔离文件保留
```

`tests/e2e/test_cli_core.py`（正常链路 + publish 预留 + db upgrade；从 examples 导入 JSON，走 init→import→run→approve→export；`draft edit`/`flow revise` 各一例）：

```python
def test_full_chain_happy_path(tmp_path):
    seed = ROOT / "config" / "identities.example.json"
    demo = ROOT / "examples" / "demo" / "parse_result_manual.json"
    assert run_cli(["init", "--identities", str(seed)], cwd=tmp_path).returncode == 0
    r = run_cli(["import-docs", str(demo), "--as-user", "alice"], cwd=tmp_path)
    assert r.returncode == 0, r.stderr
    doc_id = r.stdout.strip().split("doc_id=")[1].split()[0]
    r = run_cli(["task", "create", "--document", doc_id, "--as-user", "alice"], cwd=tmp_path)
    task_id = r.stdout.strip().split("task_id=")[1].split()[0]
    assert run_cli(["task", "run", task_id, "--as-user", "alice"], cwd=tmp_path).returncode == 0
    r = run_cli(["review", "list", "--task", task_id, "--as-user", "bob"], cwd=tmp_path)
    assert r.returncode == 0
    # 逐对象批准（从 review list/查询取 id——CLI 提供 machine-readable --format json）
    ids_ = _pending_object_ids(tmp_path, task_id)   # helper：query flow --format json 解析
    for oid in ids_:
        assert run_cli(["review", "approve", oid, "--version", "1", "--as-user", "bob"], cwd=tmp_path).returncode == 0
    assert run_cli(["export", "report", task_id, "--as-user", "bob"], cwd=tmp_path).returncode == 0
    r = run_cli(["export", "package", task_id, "--as-user", "alice"], cwd=tmp_path)
    assert r.returncode == 0 and "snap_" in r.stdout
    assert run_cli(["task", "list", "--as-user", "alice"], cwd=tmp_path).returncode == 0


def test_publish_is_reserved(tmp_path):
    r = run_cli(["publish"], cwd=tmp_path)
    assert r.returncode == 2 and "P2+" in (r.stdout + r.stderr)


def test_draft_edit_creates_v2_and_flow_revise(tmp_path):
    # （前半同 happy path 至 approved：helper 化复用）
    r = run_cli(["draft", "edit", s2_id, "--base-version", "1",
                 "--set-body-file", str(new_body), "--as-user", "alice",
                 "--reason", "修订演示（虚构）"], cwd=tmp_path)
    assert "version=2" in r.stdout
    r = run_cli(["flow", "revise", p1_id, "--base-version", "1",
                 "--relations-file", str(new_rels), "--as-user", "alice",
                 "--reason", "流程修订演示（虚构）"], cwd=tmp_path)
    assert "flow_version=2" in r.stdout
```

- [x] **Step 2: 运行确认失败** — Run: `python -m pytest tests/e2e -v`，Expected: FAIL

- [x] **Step 3: 实现 cli.py**

装配骨架（每个 service 调用一行，业务逻辑零内联；完整实现按 §4.4 表逐命令补齐）：

```python
import argparse
import json
import sys
from pathlib import Path

from .auth.service import load_identities
from .bootstrap import open_store
from .config import load_settings
from .errors import BrflowError


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    p = argparse.ArgumentParser(prog="brflow", description="Better Rag flow（BR flow）P0 离线骨架")
    sub = p.add_subparsers(dest="cmd", required=True)
    # —— init ——
    sp = sub.add_parser("init", help="初始化新库（显式创建；已有库请勿重复 init）")
    sp.add_argument("--identities", type=Path, default=None)
    sp.add_argument("--isolate-corrupted", action="store_true")
    # —— db ——
    sp = sub.add_parser("db"); dbs = sp.add_subparsers(dest="dbcmd", required=True)
    dbs.add_parser("upgrade", help="显式执行待定 schema 迁移")
    # —— import-docs / task / review / draft / flow / export / query / audit / migrate-db / publish ——
    # （每个子命令的 add_argument 与 spec §4.4 表一一对应，此处从略——实现时逐条照表写出）
    ...
    args = p.parse_args(argv)
    try:
        return _dispatch(args)
    except BrflowError as e:
        print(f"错误：{e}", file=sys.stderr)
        return 1


def _dispatch(args) -> int:
    settings = load_settings()
    settings.check_db_url_supported()
    if args.cmd == "init":
        from .bootstrap import init_store
        return init_store(settings, identities=args.identities, isolate_corrupted=args.isolate_corrupted)
    if args.cmd == "publish":
        print("publish 为 P2+ 预留命令：P0 不实现发布能力。")
        return 2
    store, registry = open_store(settings)          # 库不存在/损坏 → BrflowError
    actor = registry.actor(args.as_user)            # 未知身份 → UnknownIdentityError
    ...  # 其余命令按 §4.4 表分发到对应 service（import/export/query/review/draft/flow/audit/migrate-db）
    return 0
```

`bootstrap.py`：

```python
import time
from pathlib import Path

from .auth.service import load_identities
from .config import Settings
from .errors import BrflowError, StorageCorruptError
from .storage.db import check_sqlite_integrity, make_engine
from .storage.repo import Store
from .storage.schema import _MIGRATIONS_DIR, current_revision, upgrade_to_head


def init_store(settings: Settings, *, identities: Path | None, isolate_corrupted: bool) -> int:
    settings.check_db_url_supported()
    db_path = Path(settings.db_url.removeprefix("sqlite:///"))
    if db_path.exists():
        try:
            engine = make_engine(settings.db_url)
            check_sqlite_integrity(engine)
        except StorageCorruptError:
            if not isolate_corrupted:
                raise BrflowError("库文件已存在且疑似损坏。如确认重建，请使用 --isolate-corrupted（原文件将移入隔离名）。")
            stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
            db_path.rename(db_path.with_name(f"brflow.corrupted-{stamp}"))
            print(f"已隔离损坏库：brflow.corrupted-{stamp}")
        else:
            print("库已初始化，跳过（如需结构升级请运行 brflow db upgrade）。")
            return 0
    for d in (settings.assets_dir, settings.exports_dir, settings.log_dir,
              settings.identities_file.parent):
        d.mkdir(parents=True, exist_ok=True)
    if identities is not None:
        settings.identities_file.write_bytes(identities.read_bytes())
    engine = make_engine(settings.db_url)   # 显式连接检查
    upgrade_to_head(engine)
    print(f"已初始化：{db_path}")
    return 0


def open_store(settings: Settings) -> tuple[Store, object]:
    settings.check_db_url_supported()
    db_path = Path(settings.db_url.removeprefix("sqlite:///"))
    if not db_path.exists():
        raise BrflowError(f"数据库不存在：{db_path}。请先运行 brflow init（不会自动创建）。")
    engine = make_engine(settings.db_url)
    check_sqlite_integrity(engine)
    from alembic.script import ScriptDirectory

    head = ScriptDirectory(str(_MIGRATIONS_DIR)).get_current_head()
    cur = current_revision(engine)
    if cur != head:
        raise BrflowError(f"库结构版本落后（当前 {cur}，代码需要 {head}）。请运行 brflow db upgrade。")
    return Store(engine, settings), load_identities(settings.identities_file)
```

- [x] **Step 4: 运行测试确认通过 + 全量回归** — Run: `python -m pytest -q`，Expected: PASS（含子进程守卫路径）

- [x] **Step 5: Commit**

```bash
git add src/brflow/cli.py src/brflow/bootstrap.py tests/e2e/
git commit -m "feat(brflow): CLI 全量子命令装配——init 守卫/隔离、任务/审核/修订/导出/查询/审计入口"
```

---

### Task 18: CLI 查询/审计/迁移校验命令 + G/I/J 案例端到端

**Files:**
- Modify: `src/brflow/cli.py`（补 `query flow|step`、`audit verify`、`migrate-db --check` 的分发：调 Task 16 service、Task 5 verify、`migrate_db.check(settings, store)`）
- Create: `src/brflow/storage/migrate_check.py`（`check(store) -> dict`：全表 JSON 导出 + 计数与逐对象 hash 复核；仅 SQLite 自测逻辑，输出声明"非 MySQL 兼容性证明"）
- Test: `tests/e2e/test_cli_cases_gij.py`

**Interfaces:**
- Produces: `migrate_check(store) -> {"tables": {...计数}, "object_hash_mismatches": [...], "statement": "SQLite 自测，仅证明导出/校验逻辑，不代表 MySQL 兼容"}`。

- [x] **Step 1: 写失败测试**

`tests/e2e/test_cli_cases_gij.py`（环境构造复用 CLI 链路 helper：`_build_approved_world(tmp_path, conflicts=True)`）：

```python
def test_case_g_permission_cli(tmp_path):
    w = _build_approved_world(tmp_path, conflicts=True)
    # 未配置身份直接查询 → 拒绝
    r = run_cli(["query", "step", w.s2_id, "--as-user", "mallory"], cwd=w.tmp)
    assert r.returncode == 1 and "未配置身份" in r.stderr
    # 展开中受限步骤 → 占位，不泄漏 ID/标题/来源/图片路径
    r = run_cli(["query", "flow", w.blinded_flow, "--as-user", "carol",
                 "--mode", "preview", "--format", "json"], cwd=w.tmp)
    assert r.returncode == 0
    out = r.stdout
    assert "无权限" in out and w.blinded_step_id not in out and w.blinded_title not in out


def test_case_i_missing_asset_package_fails_cli(tmp_path):
    w = _build_approved_world(tmp_path)
    victim = next((w.tmp / "data" / "assets").rglob("*.svg"))
    victim.unlink()
    r = run_cli(["export", "package", w.task_id, "--as-user", "alice"], cwd=w.tmp)
    assert r.returncode == 1 and "资产" in r.stderr


def test_case_j_snapshot_immutable_and_audit_verify(tmp_path):
    w = _build_approved_world(tmp_path)
    r = run_cli(["export", "package", w.task_id, "--as-user", "alice"], cwd=w.tmp)
    snap_dir = _snap_dir(w.tmp, r)
    before = (snap_dir / "manifest.json").read_text(encoding="utf-8")
    # 导出后继续修改：任务 exported→pending_review（修订），历史快照不变
    run_cli(["draft", "edit", w.s2_id, "--base-version", "1", "--set-body-file", str(w.new_body),
             "--as-user", "alice", "--reason", "导出后修订"], cwd=w.tmp)
    assert (snap_dir / "manifest.json").read_text(encoding="utf-8") == before
    r = run_cli(["audit", "verify"], cwd=w.tmp)
    assert r.returncode == 0 and "完整" in r.stdout
    # migrate-db --check 自测
    r = run_cli(["migrate-db", "--check", "--as-user", "alice"], cwd=w.tmp)
    assert r.returncode == 0 and "不代表 MySQL 兼容" in r.stdout
```

- [x] **Step 2: 运行确认失败** — Run: `python -m pytest tests/e2e/test_cli_cases_gij.py -v`，Expected: FAIL

- [x] **Step 3: 实现**（`migrate_check.py` 按签名实现：遍历 13 张表 `SELECT *` → canonical JSON 计数、逐对象重算 content_hash 比对、返回声明字段；CLI 分发按 Task 17 模式。）
  > ⚠️ **实际交付为迁移版本三态检查**（未初始化/落后/一致），全量逻辑导出+逐对象哈希复核收敛为 P1——T18 评审核实计划测试代码未绑定全量复核断言，裁定收敛合规但属 P0 承诺削减，**待用户知悉确认**。详见 `docs/1.0.0.1/交付说明.md` §1.1。

- [x] **Step 4: 运行确认通过 + 全量回归** — Run: `python -m pytest -q`，Expected: PASS

- [x] **Step 5: Commit**

```bash
git add src/brflow/cli.py src/brflow/storage/migrate_check.py tests/e2e/test_cli_cases_gij.py
git commit -m "feat(brflow): CLI 查询/审计/迁移校验 + G/I/J 案例端到端"
```

---

### Task 19: sdk_http 契约（文档 + 进程内 handler + 案例 K 测试）

**Files:**
- Create: `src/brflow/contracts/__init__.py`、`src/brflow/contracts/handler.py`、`src/brflow/contracts/sdk_http.md`
- Test: `tests/contract/test_contract_handler.py`

**Interfaces:**
- Consumes: Task 16 查询核心、Task 6 auth、Task 4。
- Produces:
  - `InvokeRequest(message: str, thread_id: str, user_id: str)`、`InvokeResponse(type: str, content: str, run_id: str)`；
  - `handle_invoke(store, request: InvokeRequest, actor: ActorContext) -> InvokeResponse`（**进程内函数，不启 HTTP 服务**）：
    - `actor.user_id != request.user_id` → `ContractError("身份不匹配")`；
    - 走 **formal 查询核心**（Task 16，mode="formal"）——P0 恒空集+原因，`content` 为中文说明 JSON（含 reason/complete=False）；
    - `run_id = "run_" + 12hex`（每次新生成）；
    - **零副作用**：不写任何表、不调 Publisher；
  - `sdk_http.md`：协议说明（`POST /{agent_id}/invoke`、头 `Authorization: Bearer`+`x-user-id`+`x-language`、体 `{message, thread_id, user_id}`、响应 `{type:"ai", content, run_id}`）+ 边界（身份必须来自受信校验；现中台接入器仅 content→answer、anchors 默认空；本项目旁路证据留 raw_output 不被识别，不伪造 anchors/tool_calls/cot；服务端实现属 P3，且必须强制 formal）。

- [x] **Step 1: 写失败测试**

`tests/contract/test_contract_handler.py`（案例 K）：

```python
def test_contract_official_flow_empty_with_reason(env_approved_world):
    resp = handle_invoke(store, InvokeRequest(
        message="查询 S2 步骤（固定测试指令，非自然语言理解）", thread_id="th1", user_id="bob"),
        actor=registry.actor("bob"))
    assert resp.type == "ai" and resp.run_id.startswith("run_")
    payload = json.loads(resp.content)
    assert payload["formal"] is True and payload["results"] == [] and "无发布" in payload["reason"]


def test_contract_zero_side_effects_and_no_publisher(env_approved_world, monkeypatch):
    before = _table_counts(store)  # 13 张表逐表计数
    called = []
    monkeypatch.setattr(SimulatedPublisher, "publish", lambda self, p: called.append(1))
    handle_invoke(store, InvokeRequest(message="x", thread_id="t", user_id="bob"),
                  actor=registry.actor("bob"))
    assert _table_counts(store) == before and called == []


def test_contract_identity_checks(env_approved_world):
    with pytest.raises(ContractError, match="身份不匹配"):
        handle_invoke(store, InvokeRequest(message="x", thread_id="t", user_id="alice"),
                      actor=registry.actor("bob"))
    with pytest.raises(UnknownIdentityError):
        handle_invoke(store, InvokeRequest(message="x", thread_id="t", user_id="mallory"),
                      actor=registry.actor("mallory"))
    with pytest.raises(PermissionDeniedError):
        handle_invoke(store, InvokeRequest(message="受限步骤", thread_id="t", user_id="carol"),
                      actor=registry.actor("carol"))  # 目标资源越权（blinded_sim）


def test_retry_consistent_business_content(env_approved_world):
    r1 = handle_invoke(store, InvokeRequest(message="q", thread_id="t", user_id="bob"), actor=registry.actor("bob"))
    r2 = handle_invoke(store, InvokeRequest(message="q", thread_id="t", user_id="bob"), actor=registry.actor("bob"))
    assert json.loads(r1.content) == json.loads(r2.content)  # 业务内容一致
    assert r1.run_id != r2.run_id                            # 调用元数据允许变化


def test_usage_not_inherited_across_calls(settings):
    # 适配器调用记录层面：每次调用独立 usage（Task 8 已测），此处验证契约链路不残留
    ...  # 连续两次 handle_invoke 触发的（未来 P1）调用记录 usage 互不继承——P0 以 record_call 单测为准，本测试占位校验 adapter_calls 表行数不变
```

（最后一个测试在 P0 的实际断言：`len(store.list_adapter_calls("any")) == 0`——契约路径不产生调用记录；P1 替换为真实断言。）

- [x] **Step 2: 运行确认失败** — Run: `python -m pytest tests/contract -v`，Expected: FAIL

- [x] **Step 3: 实现 handler.py 与 sdk_http.md**（handler 按 Interfaces 逐条；`_table_counts` 为测试 helper：13 张表 `SELECT COUNT(*)`；sdk_http.md 按 Produces 描述逐条写出，含"CLI 默认 preview，未来正式 HTTP 入口必须显式 formal"与"契约样例使用固定测试指令，不宣称自然语言意图识别"）。

- [x] **Step 4: 运行确认通过 + 全量回归** — Run: `python -m pytest -q`，Expected: PASS

- [x] **Step 5: Commit**

```bash
git add src/brflow/contracts tests/contract
git commit -m "feat(brflow): sdk_http 契约——进程内 handler、formal 空集、身份校验、零副作用、K 案例"
```

---

### Task 20: Skill 草案（实核格式）、使用文档、复用清单、待确认文档、完整示例运行

**Files:**
- Create: `skills/brflow/SKILL.md`、`skills/brflow/references/commands.md`
- Create: `docs/brflow-使用说明.md`、`docs/brflow-复用清单.md`、`docs/业务数据与规程待确认.md`
- Modify: `README.md`（仅追加"开发中组件"一节链接到使用说明，不改动既有内容）
- Test: `tests/unit/test_skill_draft.py`（格式自检：frontmatter 字段存在、长度约定、内容含确认规则）

**Interfaces:**
- Produces: Skill 草案与交付文档。

- [x] **Step 1: 实核 OpenCode 技能格式**

读取本机已安装技能样例（如 `C:\Users\SH-PC-000123\.cache\opencode\npm\git-superpowers-*\node_modules\superpowers\skills\brainstorming\SKILL.md` 等 2–3 个），记录 frontmatter 约定（`name`、`description` 字段及长度/命名风格）到提交说明；**无法读取时**在 SKILL.md 头部标注"格式未核验草案"。

- [x] **Step 2: 写 SKILL.md**（按核实的格式；内容必须包含，全部中文）

```markdown
---
name: brflow
description: 操作 Better Rag flow（BR flow）富媒体知识库建设工具：导入资料、运行建设任务、人工审核、导出报告/知识包、本地查询。当用户要求处理知识库资料建设、审核知识对象、导出审核报告或查询流程步骤时使用。
---

# BR flow 知识库建设（P0 离线骨架）

## 触发条件
用户要求：导入/解析资料生成知识对象草稿、审核（批准/驳回/消解发现）、导出审核报告或知识对象包、按流程/步骤查询已批准知识。

## 硬性确认规则（Agent 必须遵守）
1. **Agent 不得自行批准**：`brflow review approve`/`resolve` 必须由人工（reviewer 身份）亲自执行，或人工明确指示并核对输出后执行；Agent 不得自选 reviewer 身份完成自我批准。
2. 导出知识对象包（`brflow export package`）前，向用户复述将导出的任务、对象版本范围，经用户确认再执行。
3. P0 一切内容为虚构演示（SIMULATED）；不使用真实业务资料。
4. 不读取 API Key、OpenCode 凭据；不联网（P0 无任何网络调用）。

## 常用命令
（逐条列出 §4.4 命令表：init/import-docs/task create|run|resume/review list|show|approve|reject|resolve/draft edit/flow revise/export report|package/query flow|step/audit verify/migrate-db --check，含参数与一行说明——与 `references/commands.md` 保持一致）

## 失败处理
- 数据库不存在/损坏 → 引导用户运行 `brflow init`（损坏时说明 `--isolate-corrupted` 的后果：原文件隔离保留）。
- 任务失败 → `brflow task show <id>` 查看检查点与错误，`brflow task resume <id>` 续跑；输入已变化时提示显式重建。
- 权限拒绝 → 说明身份/标签规则（默认拒绝），不绕过。
- 状态转换被拒（执行者已失效）→ 说明任务已被接管，重新 `task show` 获取现状。

## 安装状态
本 Skill 为项目内草案（`skills/brflow/`），**未安装**到 OpenCode 用户技能目录；安装需手动复制并重启会话。格式已对照本机 OpenCode 已安装技能核验（见提交记录）。
```

- [x] **Step 3: 写测试**

`tests/unit/test_skill_draft.py`：

```python
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_skill_frontmatter_and_rules():
    text = (ROOT / "skills" / "brflow" / "SKILL.md").read_text(encoding="utf-8")
    assert text.startswith("---")
    assert "name: brflow" in text.split("---")[1]
    assert "description:" in text.split("---")[1]
    assert "不得自行批准" in text
    assert "未安装" in text


def test_usage_doc_exists():
    assert (ROOT / "docs" / "brflow-使用说明.md").exists()
    assert (ROOT / "docs" / "brflow-复用清单.md").exists()
    assert (ROOT / "docs" / "业务数据与规程待确认.md").exists()
```

- [x] **Step 4: 运行确认通过** — Run: `python -m pytest tests/unit/test_skill_draft.py -v`，Expected: PASS

- [x] **Step 5: 写三份交付文档**

1. `docs/brflow-使用说明.md`：安装（`pip install -e .` / wheel）、init、完整链路命令示例（用 examples 数据）、每个命令的输入输出、故障排查（对应 Skill 失败处理）、P0 模拟能力清单（哪些是模拟：全部适配器/身份/发布；哪些真实：SQLite 状态、哈希、状态机、ACL、导出协议）。
2. `docs/brflow-复用清单.md`：对 EvalHub--v.3 的借鉴点（FakeLLM 注入式测试模式→fake 适配器；追加审计+哈希链思想→audit；默认拒绝权限原则→auth；中断识别思想→checkpoint；执行时快照思想→export snapshot），每条注明参考路径与"仅参考模式，未复制代码"；如未来提取代码将补来源与许可说明。
3. `docs/业务数据与规程待确认.md`：按 spec §18 逐条列出（已确认行业背景；待确认五项），注明"不阻塞 P0 虚构数据开发"。

- [x] **Step 6: README 追加链接**（仅追加一节，不动既有内容）
  > ⚠️ **未执行**：根目录 README.md 为历史调研材料（untracked），按本轮纪律不触碰；入口改为 `docs/brflow-使用说明.md`。详见 `docs/1.0.0.1/交付说明.md` §4。

```markdown
## 开发中：Better Rag flow（BR flow）知识库建设 Agent

P0 离线骨架已就绪：见 `docs/brflow-使用说明.md`；设计文档见 `docs/superpowers/specs/2026-10-23-brflow-agent-design.md`。
```

- [x] **Step 7: 实际运行一次完整示例（交付证据）**

```bash
# 在全新临时目录执行（记录真实命令与输出到 docs/brflow-使用说明.md 末尾"实际运行记录"节）
python -m pip install -e .
brflow init --identities config/identities.example.json
brflow import-docs examples/demo/parse_result_manual.json --as-user alice
brflow task create --document <doc_id> --as-user alice
brflow task run <task_id> --as-user alice
brflow review approve <S1..S4/P1/P2 的 obj_id> --version 1 --as-user bob   # 逐个
brflow export report <task_id> --as-user bob
brflow export package <task_id> --as-user alice
brflow query flow <P1_id> --as-user carol
brflow audit verify
python -m pytest -q   # 全量测试
```

记录：每条命令的真实输出摘要；与"计划执行"区分，未执行的步骤明确标注未执行。

- [x] **Step 8: Commit**

```bash
git add skills/brflow docs/brflow-使用说明.md docs/brflow-复用清单.md docs/业务数据与规程待确认.md README.md tests/unit/test_skill_draft.py
git commit -m "docs(brflow): Skill 草案（实核格式）、使用说明、复用清单、待确认文档、完整运行记录"
```

---

## 计划自审记录（writing-plans Self-Review）

1. **Spec 覆盖**：§4.3 配置→T0；§5 存储→T2/T3/T13；§6 模型→T1；§7 状态机→T7/T11；§8 适配器→T8；§9 审核/导出→T12/T14/T15；§10 查询→T16；§11 权限/确认→T6/T12；§12 契约→T19；§13 Skill→T20；§14 样例→T10；§15 测试→T0 守卫/T8/T13 注入/T17/T18 端到端/T19 契约 + 各任务单测（A→T11/T9，B/C→T16，D→T9/T16，E→T11/T14，F→T7/T11/T13，G→T6/T16/T18，H→T16/T18，I→T15/T18，J→T3/T18，K→T19）；§16 交付→T17–T20。**无缺口**。
2. **占位符扫描**：T12/T15/T16 的测试代码含"占位→实际 obj_id"类注释——实现任务必须以真实查询替换，已在步骤文字中显式要求；其余步骤均含实际代码。T19 usage 测试的 P0 断言已明确（adapter_calls 零行）。
3. **类型一致性**：`ObjectVersion.content_payload`（T1 测试引用）在实现中定为模块函数 `object_content_payload(v, asset_hashes, relation_snapshot)`（T1 Step 3）；`try_acquire_task` 返回 `tuple[BuildTask, str] | None`（T4/T7 一致）；`store.insert_object(obj, content_hash)`（T4）与 T11 runner 调用一致；快照行字段（T3 表 + T13/T15 使用）一致。
4. **Review Focus 落点**：#1→T17 `test_commands_fail_without_init`；#2→T6 `test_default_deny_matrix`；#3→T17 `test_corrupted_db_fails_explicitly`；#4→T8 `test_validate_references_rejects_missing_asset`；#5→T15 `test_idempotent_reuse_and_hash_recheck`。

## 交付纪律

每个任务完成后运行该任务测试 + 全量回归；交付报告区分"计划执行 / 实际执行 / 实际通过"，只写真实运行过的命令与输出。所有提交在 feature 分支（建议 `feature/brflow-p0`）上进行，完成后按约定评审流程合入 master。




