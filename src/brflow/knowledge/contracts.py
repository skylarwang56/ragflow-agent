"""阶段0冻结的编译/发布共享契约（唯一维护者：主控M）。

契约版本：**knowledge-contracts-v3**（修订史见 .review-work/parallel-delivery/M.md §R2/§R3）。
冻结后 A/B/C 必须使用本文件中的类型与签名；确需变更由 M 统一修改并通知各会话
（执行单 §14.1），任何会话不得自行另建同名类型或兜底接口。

v3 信任边界修订（关闭"原地修改已授权 Bundle 仍通过校验"缺口）：
1. **执行副本冻结**：``KnowledgeBundle`` 及全部内容模型（unit/part/asset/
   approval/objectref/plan/target/authorization/remote-state/result）均
   ``frozen``——构造后任何属性赋值即抛错。bundle 实例本身即本次发布执行副本；
   进度可变的只有 ``BatchState``（经 BatchStore CAS 记账）。
2. **信任边界重算哈希**：``verify_authorization`` / ``verify_plan_matches_bundle`` /
   ``verify_apply_inputs`` 一律按当前 units+assets 内容**重算**业务哈希并与
   plan/authorization 比对，不信任 ``bundle.business_sha256`` 字段——即使经
   ``model_construct`` 绕过校验器伪造字段，内容不符即拒。
3. **apply 统一入口**：``verify_apply_inputs(plan, authorization, bundle, target)``
   校验四方一致 + ``plan.batch_id == authorization.batch_id``，返回重算哈希；
   授权后内容变更任何一项不符即拒，需重新计划+重新授权，无静默续发分支。
4. **验证分层（谁核什么）**：
   - 契约层（发布边界内，C 调）：``verify_apply_inputs`` —— 内容哈希一致性；
   - M 接线层（``PublicationGate``，唯一有库与身份服务处）：按**当前库**核
     (a) 每个对象版本当前 review_state==APPROVED 且批准记录哈希与
     ``bundle.approvals.record_hash`` 一致（批准后修订即失效）；
     (b) operator 受控身份解析与目标发布权限（ACL / local-only 资料不得外发）；
   - bundle.approvals：编译时证据快照，供审计与对账，**不等于当前有效批准**。
5. resume 同样过 gate 与哈希对账（BatchState 持久化恢复输入，见其 docstring）。

v2 复核修正保留（五点，详见 M.md §R2）：来源网址不误拒、图片只走占位符、
恢复输入持久化、批准证据快照、资产受控相对路径。

设计边界（执行单 §0/§14.3，2026-10-30 §15 修正）：
- 只冻结最小入出参与两处逻辑接口（编译入口、发布服务），不搭建新领域模型、
  通用发布框架或大型协议层；
- 复用现有 ``ObjectVersion`` / ``FlowStepRef`` / ``Asset`` / ``SourceRef``；
- 编译为纯函数：无网络、无发布副作用、不猜远端 URL；
- 发布进度是可变状态（``BatchState``），只进 ``BatchStore``，不得写进不可变
  导出快照（执行单 §9/§15.1：远端成功、本地未记账必须可对账恢复）。

实现归属：编译入口实现为 ``brflow.knowledge.compiler.compile_bundle``（会话B）；
发布服务实现位于 ``brflow.adapters.ragflow`` / ``brflow.publish``（会话C）；
``PublicationGate`` 由 M 接线实现（依赖现有 auth/review 服务）。签名以本文件为准。
"""
from __future__ import annotations

import hashlib
import json
import re
from enum import Enum
from pathlib import PurePath
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, field_validator, model_validator

from ..errors import ContractError
from ..models.assets import Asset
from ..models.enums import FindingKind
from ..models.objects import ObjectVersion, SourceRef
from ..models.relations import FlowStepRef

CONTRACT_VERSION = "knowledge-contracts-v3"
BUNDLE_SCHEMA_VERSION = "brflow-knowledge-v1"
# P2 阶段0增量（2026-11-02 冻结）：仅覆盖本文件 §P2 段新增类型（批次输入输出、
# 检查处置映射、单文档布局、统一 MD 规范块标记）。v3 契约语义未改动——已落库的
# v3 bundle/快照仍按原语义加载，不因 P2 增量失效。
# 免批准交付通道增量（2026-11-06，M）：CompileInputs.require_approvals /
# KnowledgeBundle.approval_coverage——均为向后兼容默认值（True/"complete"），
# 不 bump 契约版本；发布侧语义不变（verify_apply_inputs 拒绝非 complete bundle）。
P2_CONTRACTS_VERSION = "p2-contracts-v1"

# 图片占位：编译阶段唯一合法的图片绑定形式；真实 URL 只在发布核验后替换。
# 注意：不能用 str.format 渲染（"{{" 会被转义为单 "{"），必须拼接构造。
ASSET_URL_TOKEN_FMT = "{{asset_url:{asset_id}}}"
ASSET_URL_TOKEN_PREFIX = "{{asset_url:"

_MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\(([^)]*)\)")

# 内容/计划/授权/远端状态一律不可变；进度可变状态仅 BatchState（经 BatchStore CAS）。
_FROZEN = ConfigDict(frozen=True)


def is_asset_url_token(value: str) -> bool:
    """``{{asset_url:<asset_id>}}`` 形式判定（发布侧替换前的占位）。"""
    if not value.startswith(ASSET_URL_TOKEN_PREFIX) or not value.endswith("}}"):
        return False
    return bool(value[len(ASSET_URL_TOKEN_PREFIX):-2].strip())


def asset_url_token(asset_id: str) -> str:
    return "{{asset_url:" + asset_id + "}}"


def _validate_rel_asset_path(rel_path: str) -> str:
    """受控相对 POSIX 路径校验：正斜杠、无盘符/绝对或根路径/``..``/反斜杠。"""
    if not rel_path:
        raise ContractError("资产路径为空")
    if "\\" in rel_path:
        raise ContractError(f"资产路径必须用正斜杠：{rel_path}")
    p = PurePath(rel_path)
    # Windows 语义下 "/abs" 有 root 无 drive，is_absolute()==False，须一并拒绝
    if p.is_absolute() or p.root or p.drive:
        raise ContractError(f"资产路径必须是相对路径（拒绝绝对/根路径）：{rel_path}")
    parts = p.parts
    if not parts or any(part == ".." for part in parts):
        raise ContractError(f"资产路径非法（为空或含上跳）：{rel_path}")
    return rel_path


def normalize_asset_rel_path(rel_path: str, assets_root: str) -> str:
    """把资产存储中的路径（现有落库为绝对路径）规范为受控相对 POSIX 路径。

    纯字符串/路径运算，不做 IO。绝对路径必须落在 ``assets_root`` 之内；
    相对路径统一分隔符视角后按同一边界处理——带 ``assets_root`` 前缀的剥为
    根相对 POSIX 名（默认相对数据根 data\assets 下 ``str(dst)`` 的存量落盘
    形态，2026-11-09 用户实测缺陷修复），不带前缀的按 POSIX 化原样通过。
    越界一律 ``ContractError``；上跳（``..``）在任何视角下都拒绝。
    """
    if not rel_path:
        raise ContractError("资产路径为空")
    if not assets_root:
        raise ContractError("资产根目录（assets_root）未提供，无法相对化资产路径")
    p = PurePath(rel_path)
    if p.is_absolute() or p.root or p.drive:
        root = PurePath(assets_root)
        if not (root.is_absolute() or root.root) or not p.is_relative_to(root):
            raise ContractError(f"资产路径越界（不在资产根目录内）：{rel_path}")
        rel = p.relative_to(root)
        rel_posix = "/".join(rel.parts)
        return _validate_rel_asset_path(rel_posix)
    norm = rel_path.replace("\\", "/")
    root_norm = PurePath(assets_root.replace("\\", "/"))
    stripped = None
    if not (root_norm.is_absolute() or root_norm.root or root_norm.drive):
        try:
            stripped = PurePath(norm).relative_to(root_norm)
        except ValueError:
            stripped = None
    if stripped is not None and stripped.parts:
        return _validate_rel_asset_path("/".join(stripped.parts))
    return _validate_rel_asset_path(norm)


# ---------------------------------------------------------------------------
# 图文核对状态（执行单 §2：至少区分未核对/待确认/有来源冲突/已确认一致）
# ---------------------------------------------------------------------------


class ConsistencyStatus(str, Enum):
    """图文核对状态。P2 增补 ``check_failed``：检查模型失败/超时（Q04）——
    失败不是通过，页面不得显示绿色。"""

    UNCHECKED = "unchecked"
    PENDING_CONFIRM = "pending_confirm"
    SOURCE_CONFLICT = "source_conflict"
    CONFIRMED_CONSISTENT = "confirmed_consistent"
    CHECK_FAILED = "check_failed"


# ---------------------------------------------------------------------------
# 编译输入（纯数据，无运行时对象）
# ---------------------------------------------------------------------------


class ApprovalRef(BaseModel):
    """已批准记录引用：对象版本级双查中的"记录"一侧 + 决定证据快照。

    model_config = frozen"""

    model_config = _FROZEN

    object_id: str
    version: int
    record_hash: str  # 审核记录内容哈希（接线时由 M 从 store 取出）
    decided_by: str = ""  # 决定操作者（快照留证，AGENTS.md §5）
    decided_at: str = ""


class UnitOverride(BaseModel):
    """人工检查产出的主题边界修正（拆分/合并/重分组），不做自动语义推断。"""

    override_id: str
    action: Literal["merge", "split", "regroup"]
    object_ids: list[str]  # 参与该覆盖的对象（scope 内必须存在）
    unit_title: str | None = None
    note: str = ""


class CompileInputs(BaseModel):
    """编译入口输入：同一任务固定 scope 的对象版本、关系、资产与处置。

    ``objects`` 为固定 scope 闭包（含流程与步骤对象）；``approvals`` 必须覆盖
    全部面向发布的对象版本，缺失即编译拒绝（B 实现，``ContractError``）。
    ``assets_root`` 为资产存储根目录（受控配置），携带非空 assets 时必填——
    B 依赖它把现有绝对 rel_path 相对化（见 ``normalize_asset_rel_path``）。
    """

    task_id: str
    actor: str  # 受控操作者标识（接线时校验，不由编译推断）
    objects: list[ObjectVersion]
    flow_relations: list[FlowStepRef] = []
    assets: list[Asset] = []
    assets_root: str = ""
    asset_consistency: dict[str, ConsistencyStatus] = {}
    approvals: list[ApprovalRef] = []
    # 免批准交付通道（统一 MD 下载，M 2026-11-06）：False=交付语义——跳过批准
    # 双查，bundle 如实标记 approval_coverage="partial"；发布用途由
    # verify_apply_inputs 拒绝非 complete bundle。默认 True=发布语义，既有行为不变。
    require_approvals: bool = True
    unit_overrides: list[UnitOverride] = []
    max_unit_chars: int | None = None  # 超长阻断阈值；None=由发布侧策略决定
    source_sha256: str = ""  # 源文档内容哈希（由 M 接线时传入）

    @model_validator(mode="after")
    def _assets_need_root(self) -> "CompileInputs":
        if self.assets and not self.assets_root:
            raise ContractError("携带资产时必须提供 assets_root（资产路径相对化依据）")
        return self


# ---------------------------------------------------------------------------
# 知识快照与检索单元（一个完整业务主题 → 一个 unit）
# ---------------------------------------------------------------------------


class ObjectRef(BaseModel):
    """model_config = frozen"""

    model_config = _FROZEN

    object_id: str
    version: int
    otype: str  # ObjectType 字符串：process/step/section


class UnitPart(BaseModel):
    """unit 内有序子节：原文顺序保留，不推导业务执行依赖（执行单 §1）。

    ``body`` 保留完整原文（含源文中出现的 URL 等内容，原样保留不裁剪、不按
    512 截断）；图片绑定只经 ``asset_refs`` + 正文 ``{{asset_url:id}}`` 占位。
    """

    model_config = _FROZEN

    position: int  # 1 起连续递增（validator 保证）
    title: str
    body: str  # 完整原文
    asset_refs: list[str] = []
    applicability: dict = {}
    source_refs: list[SourceRef] = []


class BundleUnit(BaseModel):
    """一个完整业务主题的检索单元（默认一主题一 unit，含全部子节与图）。

    正文规则（v2）：
    - 源文正文中的 URL 属原文内容，原样保留（不得误拒）；
    - 图片绑定只允许 ``{{asset_url:<asset_id>}}`` 占位；正文中的 Markdown
      图片目标若非占位符（原文不应携带内联图片语法，图片由解析器提取为资产）
      一律拒绝，防止绕过发布期 URL 核验。
    """

    model_config = _FROZEN

    unit_id: str
    title: str
    object_refs: list[ObjectRef]  # 组成该 unit 的对象版本（来源与去重依据）
    parts: list[UnitPart] = []
    body_text: str  # 完整正文；图片绑定仅经占位符
    applicability: dict = {}
    access_labels: list[str] = []
    warnings: list[str] = []  # 图文冲突等警示，如实保留（§2）
    source_refs: list[SourceRef] = []
    asset_refs: list[str] = []  # unit 级去重资产引用

    @field_validator("body_text")
    @classmethod
    def _image_bindings_must_be_tokens(cls, v: str) -> str:
        for target in _MD_IMAGE_RE.findall(v):
            if not is_asset_url_token(target):
                raise ContractError(
                    f"正文 Markdown 图片目标必须是 {ASSET_URL_TOKEN_FMT} 占位，不得是裸 URL/路径：{target}")
        return v

    @model_validator(mode="after")
    def _parts_ordered(self) -> "BundleUnit":
        positions = [p.position for p in self.parts]
        if positions != list(range(1, len(positions) + 1)):
            raise ContractError(f"unit {self.unit_id} 子节 position 必须从1连续递增")
        return self


class BundleAsset(BaseModel):
    """bundle 内资产清单条目：受控相对路径，无远端地址、无本机绝对路径。"""

    model_config = _FROZEN

    asset_id: str
    rel_path: str  # 相对资产根目录的 POSIX 路径（约定见模块 docstring §5/v2）
    sha256: str
    byte_size: int
    kind: str = "image"
    source_caption: str | None = None  # 原文图注（冲突警示的对照依据）
    consistency: ConsistencyStatus = ConsistencyStatus.UNCHECKED
    access_labels: list[str] = []

    @field_validator("rel_path")
    @classmethod
    def _rel_path_controlled(cls, v: str) -> str:
        return _validate_rel_asset_path(v)


def _canonical(item) -> dict:
    """model / dict 统一规范化（business hash 与 before-validator 共用一份逻辑）。"""
    return item.model_dump(mode="json") if isinstance(item, BaseModel) else item


def business_hash_from_parts(units, assets) -> str:
    """按当前 units+assets 内容重算业务哈希（不读任何已存哈希字段）。"""
    payload = {
        "schema_version": BUNDLE_SCHEMA_VERSION,
        "units": [_canonical(u) for u in units],
        "assets": [_canonical(a) for a in assets],
    }
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def compute_business_hash(units: list[BundleUnit], assets: list[BundleAsset]) -> str:
    """业务内容哈希：仅由 units+assets 规范化 JSON 决定（时间戳等不参与）。"""
    return business_hash_from_parts(units, assets)


class KnowledgeBundle(BaseModel):
    """规范化知识快照（**冻结的执行副本**）：现有对象库的固定派生物（§3/§8）。

    - frozen：构造后不可原地修改任何字段（含嵌套 unit/asset/ref）；
    - ``business_sha256`` 由 before-validator 按当前内容重算，外部传入值被覆盖；
      信任边界函数仍会独立重算（防 model_construct 伪造，见模块 docstring §2）；
    - ``approvals`` 携带批准记录快照（v2），强制覆盖全部 unit 对象版本；
      **快照 ≠ 当前有效批准**，发布前由 M 接线层 ``PublicationGate`` 按当前库核验。
    """

    model_config = _FROZEN

    schema_version: str = BUNDLE_SCHEMA_VERSION
    contract_version: str = CONTRACT_VERSION
    compiler_strategy_version: str  # 编译策略版本（B 维护）
    task_id: str
    source_sha256: str
    compiled_at: str = ""  # 记录用，不参与 business_sha256
    business_sha256: str = ""  # before-validator 按内容重算，外部值被覆盖
    units: list[BundleUnit]
    assets: list[BundleAsset]
    approvals: list[ApprovalRef] = []  # 批准证据快照（v2，覆盖校验见下）
    # 批准覆盖（M 2026-11-06 免批准交付通道）："complete"=批准证据覆盖全部
    # unit 对象版本（发布用途）；"partial"=交付语义（统一 MD 下载），不要求
    # 批准、也不伪造批准证据，非 complete bundle 被 verify_apply_inputs 拒绝
    # 进入发布。旧快照缺字段按 "complete" 加载（向后兼容，语义不变）。
    approval_coverage: Literal["complete", "partial"] = "complete"

    @field_validator("source_sha256")
    @classmethod
    def _source_hash_required(cls, v: str) -> str:
        if not v:
            raise ContractError("bundle 必须携带源文档哈希（source_sha256）")
        return v

    @field_validator("contract_version")
    @classmethod
    def _contract_current(cls, v: str) -> str:
        if v != CONTRACT_VERSION:
            raise ContractError(
                f"bundle 契约版本过期：{v}，当前 {CONTRACT_VERSION}；请等 M 修订通知后重新编译")
        return v

    @model_validator(mode="before")
    @classmethod
    def _recompute_business_hash(cls, data):
        """frozen 模型不能在 after 阶段赋值，哈希在进入字段校验前按内容重算。"""
        if isinstance(data, dict):
            data = dict(data)
            data["business_sha256"] = business_hash_from_parts(
                data.get("units") or [], data.get("assets") or [])
        return data

    @model_validator(mode="after")
    def _cross_check(self) -> "KnowledgeBundle":
        unit_ids = [u.unit_id for u in self.units]
        if len(unit_ids) != len(set(unit_ids)):
            raise ContractError("unit_id 重复")
        known_assets = {a.asset_id for a in self.assets}
        for u in self.units:
            missing = [r for r in u.asset_refs if r not in known_assets]
            if missing:
                raise ContractError(f"unit {u.unit_id} 引用未登记资产：{missing}")
            for p in u.parts:
                for r in p.asset_refs:
                    if r not in known_assets:
                        raise ContractError(f"unit {u.unit_id} part {p.position} 引用未登记资产：{r}")
            for token_src in (u.body_text, *(p.body for p in u.parts)):
                for seg in token_src.split("{{"):
                    if seg.startswith("asset_url:"):
                        aid = seg.split("}}", 1)[0][len("asset_url:"):].strip()
                        if aid not in known_assets:
                            raise ContractError(f"unit {u.unit_id} 正文占位引用未登记资产：{aid}")
        # v2：批准证据必须覆盖 unit 内全部对象版本（证据快照；有效性由 gate 按库核）。
        # 免批准交付通道（approval_coverage="partial"）不要求覆盖——交付物不作
        # 发布输入，发布用途在 verify_apply_inputs 显式拒绝（契约层双保险之一）。
        if self.approval_coverage == "complete":
            covered = {(a.object_id, a.version) for a in self.approvals}
            for u in self.units:
                for r in u.object_refs:
                    if (r.object_id, r.version) not in covered:
                        raise ContractError(
                            f"unit {u.unit_id} 对象 {r.object_id} v{r.version} 无批准记录快照，拒绝发布用途")
        return self


# ---------------------------------------------------------------------------
# 编译入口（签名冻结；实现归 B：brflow.knowledge.compiler.compile_bundle）
# ---------------------------------------------------------------------------


def compile_bundle(inputs: CompileInputs) -> KnowledgeBundle:
    """固定任务 scope/操作者 → KnowledgeBundle（冻结执行副本）。纯函数。

    签名冻结；v3-R4 起委托真实实现 ``brflow.knowledge.compiler.compile_bundle``
    （会话B，已 READY，惰性导入避免循环依赖）。行为约定（compiler 实现）：
    - 批准双查：任一对象版本无对应 ApprovalRef → ``ContractError``；证据快照
      （record_hash/decided_by/decided_at）复制进 bundle.approvals；输入标记
      ``require_approvals=False``（免批准交付通道，M 2026-11-06）时跳过本查，
      bundle 如实标记 approval_coverage="partial"（非 complete 不可进入发布，
      由 verify_apply_inputs 拒绝）；
    - unit 默认按顶层对象（process/section）一组，步骤经 flow_relations 归入
      父流程 unit；unit_overrides 为人工边界修正；
    - 资产：Asset.rel_path（绝对）经 ``normalize_asset_rel_path(inputs.assets_root)``
      相对化后写入 BundleAsset；
    - 超过 max_unit_chars → ``ContractError``（明确阻断，不静默拆片）。
    """
    from .compiler import compile_bundle as _impl  # 惰性导入：compiler 反向依赖本契约

    return _impl(inputs)


# ---------------------------------------------------------------------------
# 发布侧契约（实现归 C；真实环境操作只由 M 执行）
# ---------------------------------------------------------------------------


class PublishTarget(BaseModel):
    """精确发布目标：基地址 + dataset，不泛化授权（AGENTS.md §6）。"""

    model_config = _FROZEN

    base_url: str
    dataset_id: str

    @property
    def fingerprint(self) -> str:
        return hashlib.sha256(f"{self.base_url}|{self.dataset_id}".encode("utf-8")).hexdigest()


class BatchAuthorization(BaseModel):
    """批次授权：绑定 bundle 业务哈希与目标指纹，批准仅适用于展示的目标和版本。"""

    model_config = _FROZEN

    batch_id: str
    bundle_business_sha256: str
    target_fingerprint: str
    granted_by: str
    granted_at: str
    note: str = ""


def _recomputed(bundle: KnowledgeBundle) -> str:
    """信任边界专用：按当前内容重算，不信任 bundle.business_sha256 字段。"""
    return business_hash_from_parts(bundle.units, bundle.assets)


def verify_authorization(
    authorization: BatchAuthorization, bundle: KnowledgeBundle, target: PublishTarget
) -> str:
    """授权与 (bundle, target) 不匹配即拒绝——防借旧授权泛化到新批次。

    v3：哈希按当前内容重算（v2 只比字段，原地篡改可逃逸——已关闭）。返回重算哈希。
    """
    current = _recomputed(bundle)
    if authorization.bundle_business_sha256 != current:
        raise ContractError("批次授权与 bundle 当前内容不一致：授权后内容已变更，"
                            "需重新生成可审查计划并重新授权，不得静默续发")
    if authorization.target_fingerprint != target.fingerprint:
        raise ContractError("批次授权与发布目标不一致：目标(dataset)变更需重新授权")
    return current


def verify_plan_matches_bundle(plan: "PublishPlan", bundle: KnowledgeBundle) -> str:
    """plan 与 bundle 当前内容一致性（v3：按内容重算哈希比对）。返回重算哈希。"""
    current = _recomputed(bundle)
    if plan.bundle_business_sha256 != current:
        raise ContractError(
            "发布计划与 bundle 当前内容不一致：计划不是为当前内容生成，禁止 apply")
    return current


def verify_apply_inputs(
    plan: "PublishPlan",
    authorization: BatchAuthorization,
    bundle: KnowledgeBundle,
    target: PublishTarget,
) -> str:
    """apply/resume 信任边界统一校验（v3 新增）。返回按当前内容重算的业务哈希。

    依次核验，任一不符抛 ``ContractError``：
    1. bundle.approval_coverage == "complete"（免批准交付物——统一 MD 下载
       等交付语义快照——不得作为发布输入；发布先经修订/批准流程取得全部
       对象版本批准后重新编译）；
    2. bundle 哈希字段 == 重算值（防 model_construct 绕过校验器的伪造实例）；
    3. plan.bundle_business_sha256 == 重算值（计划为当前内容生成）；
    4. authorization.bundle_business_sha256 == 重算值（授权未被内容变更逃逸）；
    5. authorization.target_fingerprint == target.fingerprint（目标未变）；
    6. plan.target == target（计划目标与执行目标一致）；
    7. plan.batch_id == authorization.batch_id（计划与授权属同一批次）。
    """
    current = _recomputed(bundle)
    if bundle.approval_coverage != "complete":
        raise ContractError(
            "bundle 批准覆盖不完整（免批准交付物，approval_coverage="
            f"{bundle.approval_coverage}）：不得作为发布输入；发布请先经检查/修订"
            "与审核批准流程取得全部对象版本批准后重新编译")
    if bundle.business_sha256 != current:
        raise ContractError("bundle 业务哈希字段与当前内容不符（内容在编译后被改动）：拒绝发布")
    if plan.bundle_business_sha256 != current:
        raise ContractError("发布计划与 bundle 当前内容不一致：计划不是为当前内容生成，禁止 apply")
    if authorization.bundle_business_sha256 != current:
        raise ContractError("批次授权与 bundle 当前内容不一致：授权后内容已变更，"
                            "需重新生成可审查计划并重新授权，不得静默续发")
    if authorization.target_fingerprint != target.fingerprint:
        raise ContractError("批次授权与发布目标不一致：目标(dataset)变更需重新授权")
    if plan.target != target:
        raise ContractError("发布计划目标与执行目标不一致：禁止 apply")
    if plan.batch_id != authorization.batch_id:
        raise ContractError(
            f"发布计划与授权的批次不一致：plan={plan.batch_id}，authorization={authorization.batch_id}")
    return current


class PublicationGate(Protocol):
    """发布闸门（M 接线层实现；apply/resume 必经）。

    bundle.approvals 快照与 ``verify_apply_inputs`` 的哈希一致性**不等于**当前
    有效批准与权限通过。本协议是唯一按"当前状态"完成发布资格核验的层，实现
    依赖现有 auth/review 服务与库（因此归 M，C 不实现、不发库查询）：

    - 批准有效性：每个 (object_id, version) 当前 review_state==APPROVED，且现行
      批准记录哈希 == bundle.approvals 中对应 record_hash（批准后修订即失效）；
    - 受控身份与权限：operator 经受控身份配置解析（不接受客户端自报身份），
      具备该目标 dataset 的发布权限；local-only/受限资料模式直接拒绝外发。
    """

    def verify_publishable(self, bundle: KnowledgeBundle, operator: str) -> None: ...


class CredentialsProvider(Protocol):
    """显式凭据提供者：由 M 接线注入（受控环境配置），C 不得自读环境密钥。"""

    def auth_headers(self) -> dict[str, str]: ...


class UnitPublishStatus(str, Enum):
    PENDING = "pending"
    UPLOADING_ASSETS = "uploading_assets"
    WAITING_PARSE = "waiting_parse"
    VERIFYING_IMAGE = "verifying_image"
    ISOLATING_CARRIER = "isolating_carrier"
    WRITING_CHUNK = "writing_chunk"
    READBACK = "readback"
    ACTIVE = "active"
    FAILED = "failed"
    UNRESOLVED = "unresolved"  # 远端成功、本地未记账等歧义态：停下对账，不盲目重发


class AssetRemoteState(BaseModel):
    """远端资产进度（可变记账，v3-R4：validate_assignment 保护类型）。

    进度更新属发布簿记，不属于授权内容边界；整体替换或原地更新均需过类型
    校验。授权内容（bundle/plan/authorization）保持 frozen。

    P2 增量 ``via``：图片承载路线（阶段0冻结，探针验证对象）——
    - ``asset_interface``：受控资产接口保留原图，正文容器只写引用（路线1）；
    - ``native_parse``：原生多图单文档解析后按 image_id 映射（路线2）；
    - ``carrier_document``：P1 历史路线（一图一载体 document），P2 默认停用，
      仅历史记录按此值如实保留。禁止为赶进度在 Mock 中假造前两条路线。
    """

    model_config = ConfigDict(validate_assignment=True)

    asset_id: str
    carrier_document_id: str | None = None  # 图片原生载体文档（历史路线）
    image_id: str | None = None
    url: str | None = None  # 仅记录已核验 URL
    url_verified: bool = False
    carrier_isolated: bool | None = None  # OCR chunk 检索隔离已确认（历史路线）
    via: Literal["asset_interface", "native_parse", "carrier_document"] = "carrier_document"
    error: str | None = None


class UnitRemoteState(BaseModel):
    """远端 unit 进度（可变记账，v3-R4：validate_assignment 保护类型）。"""

    model_config = ConfigDict(validate_assignment=True)

    unit_id: str
    status: UnitPublishStatus = UnitPublishStatus.PENDING
    document_id: str | None = None  # 主题 chunk 所在容器/文档
    chunk_id: str | None = None
    payload_sha256: str | None = None  # 提交正文哈希（重复保护比对依据）
    readback_sha256: str | None = None
    retrievable: bool | None = None  # 激活后检索可见性读回结果
    assets: dict[str, AssetRemoteState] = {}
    error: str | None = None


class PlanAction(BaseModel):
    """model_config = frozen"""

    model_config = _FROZEN

    seq: int
    kind: Literal[
        "upload_image", "wait_parse", "verify_image", "isolate_carrier",
        "write_unit_chunk", "readback", "activate",
    ]
    unit_id: str | None = None
    asset_id: str | None = None
    detail: dict = {}


class PublishPlan(BaseModel):
    """可审查的批次计划（frozen）：apply 前必须整体展示并取得匹配授权（§6）。

    P2 增量 ``layout``：远端布局版本。``per_unit_carriers_v1`` 为 P1 历史
    布局（图片载体+容器按 unit 增生）——作为默认值仅为让历史计划 JSON 按其
    真实布局加载，**不冒充新布局**；P2 新计划必须显式携带
    ``single_document_v1``（一源文档版本恰一个远端 document，多 chunk 承载，
    不随 Object/图片数增长），由发布服务在 plan 阶段写入并以不变量测试锁定。
    """

    model_config = _FROZEN

    batch_id: str
    bundle_business_sha256: str
    target: PublishTarget
    operator: str
    created_at: str
    actions: list[PlanAction]
    warnings: list[str] = []
    layout: Literal["single_document_v1", "per_unit_carriers_v1"] = "per_unit_carriers_v1"


class PublishResult(BaseModel):
    """model_config = frozen（C 每阶段构造新实例返回）"""

    model_config = _FROZEN

    batch_id: str
    finished: bool
    units: dict[str, UnitRemoteState] = {}
    errors: list[str] = []
    readback_evidence: list[dict] = []  # 读回正文哈希/检索状态/图片端点证据
    resumed_from: str | None = None


class BatchState(BaseModel):
    """发布进度持久化状态（**唯一可变契约模型**）：只进 BatchStore，不写不可变
    导出快照。进度更新以整体替换 ``units[unit_id]`` 的方式记账。
    恢复输入持久化（v2 复核点3）：``resume(batch_id, credentials, gate)`` 必须自足——
    本状态随批次持久化全部恢复所需输入：``target``、``authorization``、
    ``bundle_ref``（不可变 knowledge 快照的受控相对引用）、
    ``bundle_snapshot_sha256``（快照完整性）与逐 unit 远端进度。
    resume 语义（C 实现）：读 BatchState → 载入 bundle_ref 快照 → 核对
    bundle_snapshot_sha256 → ``verify_apply_inputs(plan 等价物, authorization,
    bundle, target)`` 重算对账 → ``gate.verify_publishable(bundle, operator)``
    → 从已完成阶段继续；任一对不上即置 UNRESOLVED 停下记录，
    **先对账再续跑，禁止盲目重发**（覆盖"远端成功、本地未记账"）。
    """

    model_config = ConfigDict(validate_assignment=True)

    batch_id: str
    bundle_business_sha256: str
    target_fingerprint: str
    operator: str
    revision: int = 0  # CAS 乐观锁版本
    status: Literal["planned", "running", "unresolved", "done", "failed"] = "planned"
    target: PublishTarget | None = None  # 恢复所需：精确目标
    authorization: BatchAuthorization | None = None  # 恢复所需：批次授权
    bundle_ref: str = ""  # 恢复所需：不可变知识快照受控相对引用（POSIX 相对路径）
    bundle_snapshot_sha256: str = ""  # 恢复所需：快照文件完整性哈希
    units: dict[str, UnitRemoteState] = {}
    updated_at: str = ""


class BatchCheck(BaseModel):
    """model_config = frozen"""

    model_config = _FROZEN

    batch_id: str
    exists: bool
    finished: bool = False
    consistent: bool | None = None  # 远端读回与本地映射一致
    details: dict = {}


class BatchConflictError(ContractError):
    """BatchStore CAS 冲突：并发写入，调用方重读后再试。"""


class BatchStore(Protocol):
    """发布进度持久化端口（C 实现存储，M 接线；跨进程有效，非内存锁）。

    实现形态（SQLite 表 或 任务数据目录内文件日志）由 C 提出证据、M 确认；
    见 M.md 迁移预留。save 必须以 expected_revision 做 CAS，冲突抛
    ``BatchConflictError``。
    """

    def load(self, batch_id: str) -> BatchState | None: ...

    def save(self, state: BatchState, expected_revision: int | None) -> None:
        """expected_revision=None 表示新建（已存在则冲突）；否则版本必须匹配。"""
        ...

    def try_lock(self, batch_id: str, owner: str, ttl_seconds: int) -> bool:
        """跨进程同批次互斥；持有过期或被释放后方可再次获取。"""
        ...


class PublishService(Protocol):
    """受控 RAGFlow 发布服务（C 实现；签名冻结）。

    plan：生成可审查批次计划，无网络写入；
    apply：按计划执行。进入任何网络写入前必须依次：
      1) ``verify_apply_inputs(plan, authorization, bundle, target)``（内容哈希
         一致性 + 批次一致性，v3）；
      2) ``gate.verify_publishable(bundle, plan.operator)``（当前批准状态与
         受控身份/权限，M 接线层）；
      3) 逐阶段"先记意图再发请求"，经 batch_store 记账；
    resume：从 BatchState 恢复（自足，见 BatchState docstring）：先对账
      （verify_apply_inputs 等价校验 + gate）再续跑，不符即 UNRESOLVED；
    check：只读核对远端与本地映射的一致性。
    """

    def __init__(self, batch_store: BatchStore, *, http_timeout: float = 30.0): ...

    def plan(
        self,
        bundle: KnowledgeBundle,
        target: PublishTarget,
        operator: str,
    ) -> PublishPlan: ...

    def apply(
        self,
        plan: PublishPlan,
        authorization: BatchAuthorization,
        bundle: KnowledgeBundle,
        credentials: CredentialsProvider,
        gate: PublicationGate,
    ) -> PublishResult: ...

    def resume(
        self,
        batch_id: str,
        credentials: CredentialsProvider,
        gate: PublicationGate,
    ) -> PublishResult: ...

    def check(self, batch_id: str) -> BatchCheck: ...


# ---------------------------------------------------------------------------
# P2 阶段0契约增量（p2-contracts-v1；2026-11-02 冻结，唯一维护者：主控M）
#
# 冻结范围（P2 计划 §11 阶段0）：
# 1. 模型输入批次 ≠ Object ≠ 知识chunk ≠ 远端document（计划 §4.1）：
#    批次只是调用预算内的临时组合，不是知识对象，也不产生远端文件。
# 2. 检查处置映射：五态 + 各状态合法处置；机器一致≠人工一致。
# 3. 单文档布局差异：一源文档版本 → 恰一个远端 document。
# 4. 统一 MD：可读正文 + 唯一完整规范 JSON 块，两部分同一快照派生；
#    发布直接消费规范快照，不把 MD 正文/JSON 当普通长文重复解析（计划 §6.2）。
# ---------------------------------------------------------------------------


# --- 检查处置映射 -----------------------------------------------------------


class CheckDisposition(BaseModel):
    """检查结果的人工处置记录（frozen）：绑定具体对象/资产与检查依据哈希。

    规则（P2 计划 §5，B 实现展示与写入，M 接线进快照）：
    - 处置与正式批准分开；内容修订使 ``basis_hashes`` 不再匹配 → 处置作废、
      状态回 ``UNCHECKED``（读取侧按哈希判定，不静默沿用旧行）；
    - ``CONFIRMED_CONSISTENT`` / ``UNCHECKED`` 无处置入口：机器提示一致不等于
      人工确认一致（人工确认走既有 approve 路径）；未检查无从处置；
    - ``CHECK_FAILED`` 不得"保留来源并备注"了事：必须重查、修订后重查或
      留待人工确认（模型失败不显示绿色通过，Q04）。
    """

    model_config = _FROZEN

    disposition_id: str
    subject_type: Literal["asset", "object", "flow"]
    subject_id: str
    status: ConsistencyStatus
    finding_ids: list[str] = []
    action: str
    note: str = ""
    decided_by: str
    decided_at: str
    basis_hashes: dict[str, str] = {}  # 键形如 "object:<id>:v<n>" / "vision:<und_id>"

    @model_validator(mode="after")
    def _action_allowed_for_status(self) -> "CheckDisposition":
        allowed = ALLOWED_DISPOSITIONS.get(self.status)
        if allowed is None:
            raise ContractError(
                f"状态 {self.status.value} 无处置入口（未检查无从处置；机器一致走人工确认）")
        if self.action not in allowed:
            raise ContractError(
                f"状态 {self.status.value} 不允许处置动作 {self.action}；"
                f"允许：{sorted(allowed)}")
        return self


# 各检查状态允许的处置动作集合（处置映射的冻结部分；B 的服务按此校验）。
ALLOWED_DISPOSITIONS: dict[ConsistencyStatus, set[str]] = {
    ConsistencyStatus.SOURCE_CONFLICT: {"keep_with_note", "revise_and_recheck", "pending_manual"},
    ConsistencyStatus.PENDING_CONFIRM: {"keep_with_note", "revise_and_recheck", "pending_manual"},
    ConsistencyStatus.CHECK_FAILED: {"recheck", "revise_and_recheck", "pending_manual"},
}

# FindingKind → 资产核对状态的确定性映射（检查调用异常→CHECK_FAILED 由
# 调用侧产生，不经本表——没有 finding 就没有映射条目）。
CONSISTENCY_STATUS_BY_FINDING_KIND: dict[FindingKind, ConsistencyStatus] = {
    FindingKind.OCR_VISION_CONFLICT: ConsistencyStatus.SOURCE_CONFLICT,
    FindingKind.MISSING_CONTEXT: ConsistencyStatus.PENDING_CONFIRM,
}


# --- 模型输入批次（检查点与恢复端口：复用既有 JSON 字段，无新迁移） --------


class BatchRange(BaseModel):
    """来源块闭区间 [start_block, end_block]（解析器确定的文档内块序，0 起）。

    model_config = frozen。端点语义（2026-11-02 评审修正后冻结）：
    - **闭区间**：``start_block == end_block`` 是合法的**单块**批次（超长单段
      子切的最小形态），不是空范围；``end_block < start_block`` 逆序拒绝；
    - 相邻批次边界：无漏块无重叠要求 ``next.start == prev.end + 1``；
      批次清单（``text:{doc_id}:batches``）按此覆盖检查；
    - heading_path 是切分时的标题路径快照，供批次上下文与覆盖检查使用。
    """

    model_config = _FROZEN

    start_block: int
    end_block: int
    heading_path: list[str] = []
    note: str = ""

    @model_validator(mode="after")
    def _ordered_closed_interval(self) -> "BatchRange":
        if self.end_block < self.start_block:
            raise ContractError(
                f"批次来源范围逆序（闭区间须 end>=start）："
                f"[{self.start_block}, {self.end_block}]")
        return self


class ModelBatchInput(BaseModel):
    """一次模型调用的输入批次（纯数据，frozen）：批次ID+源范围+策略/提示词/
    模型/输入哈希确定后可恢复；已完成批次不重跑（计划 §4.2 步骤6）。

    ``input_sha256`` 为组装后实际输入**内容**（来源证据/只读上下文/章节/图片
    条目元数据/视觉上下文，附 hash_scope 标记）的内容哈希；系统提示与 schema
    文本不入哈希，其身份由 ``prompt_version`` 承载并参与清单级版本比对。恢复时
    按当前配置重算比对，输入内容或任一版本字段不匹配即拒绝复用检查点（L10/L11）。
    ``context_refs`` 只登记仅供参考的重叠上下文引用，不属于本批来源范围。
    """

    model_config = _FROZEN

    batch_id: str
    task_id: str
    document_id: str
    ranges: list[BatchRange]
    context_refs: list[str] = []
    asset_refs: list[str] = []  # 本批涉及的资产（vision 理解按引用携带，不重传原图）
    strategy_version: str
    prompt_version: str
    model_identifier: str
    input_sha256: str
    parent_batch_id: str | None = None  # 输出截断子批重切时的父批次（L09）

    @field_validator("ranges")
    @classmethod
    def _ranges_nonempty(cls, v: list[BatchRange]) -> list[BatchRange]:
        if not v:
            raise ContractError("模型输入批次必须携带至少一个来源范围")
        return v

    @field_validator("input_sha256")
    @classmethod
    def _sha_present(cls, v: str) -> str:
        if len(v) < 64:
            raise ContractError("批次输入哈希缺失或过短（须为内容 sha256）")
        return v


class ModelBatchOutput(BaseModel):
    """一次批次调用的产出与调用记录（frozen）：随批次检查点持久化。

    ``usage`` 每次真实子调用独立记录（模型名必填；服务未返回用量时 tokens
    置 None 且 ``usage_unknown=True``，不编造数字，AGENTS.md §5）。
    ``drafts`` 与 text 适配器现有严格校验后的草稿同形（list[dict]）。
    ``status=truncated/failed`` 必须携带非空 ``error``，不得伪装完成（L09）。
    """

    model_config = _FROZEN

    batch_id: str
    status: Literal["done", "failed", "truncated"]
    drafts: list[dict] = []
    result_sha256: str
    usage: dict
    duration_ms: int
    attempts: int = 1
    error: str | None = None

    @model_validator(mode="after")
    def _failure_carries_error(self) -> "ModelBatchOutput":
        if self.status in ("truncated", "failed") and not (self.error or "").strip():
            raise ContractError(f"批次 {self.batch_id} 状态为 {self.status}，必须记录失败原因")
        if not (self.usage.get("model") or "").strip():
            raise ContractError("批次调用记录必须携带模型名（usage.model）")
        return self


def batch_manifest_key(document_id: str) -> str:
    """批次清单检查点键（tasks.stage_results / checkpoint.items 共用命名空间）。"""
    return f"text:{document_id}:batches"


def batch_result_key(document_id: str, batch_id: str) -> str:
    """单批次结果检查点键；每次真实模型调用另有独立 AdapterCall 行。"""
    return f"text:{document_id}:batch:{batch_id}"


# --- 单文档布局常量 ---------------------------------------------------------


REMOTE_LAYOUT_SINGLE_DOCUMENT = "single_document_v1"
REMOTE_LAYOUT_LEGACY = "per_unit_carriers_v1"
# 不变量（P2 计划 §7.1，验收 P01/P02）：一份来源文档的一个发布版本，远端默认
# 只增加一个业务 document，内部承载多个受控知识 chunk；10图/50图样例不得随图
# 片数线性增加 document；不以隐藏/禁用载体伪装文件数减少。


# --- 统一 MD 规范块标记 ------------------------------------------------------

MD_JSON_FENCE_INFO = "json brflow-knowledge"


def canonical_md_json_block(payload_json: str) -> str:
    """统一 MD 的唯一规范 JSON 块（C 实现序列化；标记在此冻结）。

    规则：每任务主 ``.md`` = 可读正文（由规范快照派生）+ 恰一个本标记围栏块；
    正文中其他代码示例一律不是规范数据。含 ````` ```` ```` 的载荷拒绝（防嵌套
    围栏歧义）。发布服务直接消费规范快照 JSON，不解析 MD、不重复索引。
    """
    if "```" in payload_json:
        raise ContractError("规范 JSON 载荷含围栏标记，会破坏唯一规范块边界")
    return "```" + MD_JSON_FENCE_INFO + "\n" + payload_json + "\n```"


__all__ = [
    "CONTRACT_VERSION",
    "BUNDLE_SCHEMA_VERSION",
    "ASSET_URL_TOKEN_FMT",
    "ConsistencyStatus",
    "ApprovalRef",
    "UnitOverride",
    "CompileInputs",
    "ObjectRef",
    "UnitPart",
    "BundleUnit",
    "BundleAsset",
    "compute_business_hash",
    "business_hash_from_parts",
    "KnowledgeBundle",
    "compile_bundle",
    "PublishTarget",
    "BatchAuthorization",
    "verify_authorization",
    "verify_plan_matches_bundle",
    "verify_apply_inputs",
    "PublicationGate",
    "normalize_asset_rel_path",
    "CredentialsProvider",
    "UnitPublishStatus",
    "AssetRemoteState",
    "UnitRemoteState",
    "PlanAction",
    "PublishPlan",
    "PublishResult",
    "BatchState",
    "BatchCheck",
    "BatchConflictError",
    "BatchStore",
    "PublishService",
    "asset_url_token",
    "is_asset_url_token",
    # P2 阶段0增量（p2-contracts-v1）
    "P2_CONTRACTS_VERSION",
    "CheckDisposition",
    "ALLOWED_DISPOSITIONS",
    "CONSISTENCY_STATUS_BY_FINDING_KIND",
    "BatchRange",
    "ModelBatchInput",
    "ModelBatchOutput",
    "batch_manifest_key",
    "batch_result_key",
    "REMOTE_LAYOUT_SINGLE_DOCUMENT",
    "REMOTE_LAYOUT_LEGACY",
    "MD_JSON_FENCE_INFO",
    "canonical_md_json_block",
]
