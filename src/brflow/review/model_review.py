"""可选轻量模型 review 服务（P2 会话 B；唯一写入者：B）。

定位（P2 计划 §9 + 验收清单 §4，优先级最低）：
- 主链产物完成后，以独立配置的 review 模型对**对象草稿与文字来源证据**做一次
  建议性检查；默认关闭，启用必须显式配置 model_identifier（候选型号未经账户
  实测前不得设为默认值）；
- 只输出带来源的疑点/建议：不改对象、不合并内容、不消解冲突、不赋予批准或
  发布状态；复核失败、未运行、依据失效分别呈现，失败≠通过；
- 输入为纯文字（对象标题/正文/条件/来源定位），**不含图片字节与图引**——
  只读文字的 review 不得声称重新看过图片（报告 note 固定声明）；
- 报告绑定对象版本与"被复核文字"的内容哈希：对象修订（版本或同版本内容
  变化）或 scope 变化 → 报告失效（staleness 判定）；
- 用量如实记录：服务未返回 token 时 usage_unknown=True，不编造数字
  （AGENTS.md §5）；
- 模型调用经注入的 ReviewClient 端口完成，本模块不构造真实网络客户端，
  不调用真实模型（真实探针由 M 统一执行）。

报告持久化与处置存储同一纪律：文件存在但结构无效 → 拒绝读取
（ContractError），不按空历史处理、不静默重置（OBS-B-002 同型教训前置）。
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, ValidationError, model_validator

from ..errors import ContractError
from ..hashing import canonical_hash
from ..models.objects import ObjectVersion

TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")

_REVIEW_INSTRUCTION = (
    "你是知识库建设的建议性复核员。以下为知识对象草稿与其来源定位（纯文字证据）。"
    "仅输出带来源的疑点与建议：指出正文与来源可能的出入、条件表述疑点、"
    "顺序或引用疑点；每条建议注明涉及对象与来源。缺失之处明确提示缺失，"
    "不补写业务步骤或结论；不改写对象内容、不消解冲突、不输出任何结论性判定。"
)


class ReviewConfig(BaseModel):
    """review 运行配置（frozen）：默认关闭；启用必须显式给 model_identifier。"""

    model_config = ConfigDict(frozen=True)

    enabled: bool = False
    model_identifier: str | None = None
    prompt_version: str = "p2-review-prompt-v1"

    @model_validator(mode="after")
    def _enabled_needs_model(self) -> "ReviewConfig":
        if self.enabled and not (self.model_identifier or "").strip():
            raise ValueError(
                "启用轻量 review 必须显式配置 model_identifier（默认关闭；"
                "候选型号未经账户实测不得设为默认值）")
        return self


class ReviewClient(Protocol):
    """复核模型端口（M 接线时注入；测试注入 Fake；本模块不做网络调用）。"""

    def review(self, payload: dict) -> dict: ...


def _object_entries(objects: list[ObjectVersion]) -> list[dict]:
    """被复核的文字条目（纯文字白名单：无图片字节、无图引、无凭据）。"""
    return [{"object_id": o.object_id, "version": o.version,
             "otype": o.otype.value, "title": o.title, "body": o.body,
             "applicability": o.applicability,
             "source_refs": [{"document_id": s.document_id, "locator": s.locator}
                             for s in o.source_refs]}
            for o in objects]


def review_payload(task_id: str, objects: list[ObjectVersion]) -> dict:
    """构造纯文字复核载荷（不含 images / image_refs / 任何图字节）。"""
    return {"task_id": task_id,
            "instruction": _REVIEW_INSTRUCTION,
            "objects": _object_entries(objects),
            "output_contract": "suggestions: [{subject_object_id, severity, "
                               "suggestion, source_refs: [{document_id, locator}]}], "
                               "usage: {prompt_tokens?, completion_tokens?}"}


class ReviewReport(BaseModel):
    """一次轻量复核的报告（frozen）：建议性输出，绑定对象版本与内容哈希。

    passed 明确区分完成与未完成：failed/disabled 恒为 False——复核失败
    不是通过，页面不得当作绿色依据（验收清单 §4）。
    """

    model_config = ConfigDict(frozen=True)

    task_id: str
    status: Literal["completed", "failed", "disabled"]
    passed: bool = False
    error: str | None = None
    suggestions: list[dict] = []
    binding: dict[str, dict] = {}  # object_id → {version, content_sha256}
    model_identifier: str | None = None
    prompt_version: str | None = None
    created_at: str = ""
    usage: dict = {}
    usage_unknown: bool = False
    note: str = ""

    @property
    def stale_note(self) -> str:  # 读取侧便利字段，不参与序列化契约
        return self.note


def run_review(task_id: str, objects: list[ObjectVersion], client: ReviewClient,
               config: ReviewConfig, *, now: str | None = None) -> ReviewReport:
    """执行一次复核（或如实报告未执行/失败）。纯数据进出，无副作用。"""
    if not config.enabled:
        return ReviewReport(
            task_id=task_id, status="disabled", passed=False,
            model_identifier=config.model_identifier,
            prompt_version=config.prompt_version, created_at=now or "",
            note="轻量 review 默认关闭；由服务端显式配置后可用。")
    entries = _object_entries(objects)
    binding = {e["object_id"]: {"version": e["version"],
                                "content_sha256": canonical_hash(e)}
               for e in entries}
    payload = review_payload(task_id, objects)
    base = dict(task_id=task_id, model_identifier=config.model_identifier,
                prompt_version=config.prompt_version, created_at=now or "",
                binding=binding,
                note="本复核仅基于文字证据与草稿，未重新查看图片；建议不改变对象、"
                     "审批或发布状态；复核失败或依据内容修订后本报告即失效。")
    try:
        out = client.review(payload)
    except Exception as e:  # 任何客户端异常都如实记失败，不包装为通过
        return ReviewReport(status="failed", passed=False,
                            error=f"复核调用失败：{e}", suggestions=[], **base)
    if not isinstance(out, dict):
        return ReviewReport(status="failed", passed=False,
                            error="复核输出结构不符（非对象）", suggestions=[], **base)
    if "suggestions" not in out:  # OBS-B-010：缺字段不默认空列表、不冒充完成
        return ReviewReport(status="failed", passed=False,
                            error="复核输出结构不符（缺少 suggestions 字段）",
                            suggestions=[], **base)
    suggestions = out["suggestions"]
    if not isinstance(suggestions, list) or any(
            not isinstance(s, dict) for s in suggestions):
        return ReviewReport(status="failed", passed=False,
                            error="复核输出结构不符（suggestions 须为对象列表）",
                            suggestions=[], **base)
    for s in suggestions:  # OBS-B-010：逐条校验必需字段（对象/建议/来源）
        subject = s.get("subject_object_id")
        text = s.get("suggestion")
        refs = s.get("source_refs")
        if (not isinstance(subject, str) or not subject.strip()
                or not isinstance(text, str) or not text.strip()):
            return ReviewReport(
                status="failed", passed=False,
                error="复核输出结构不符（建议缺 subject_object_id 或 suggestion、"
                      "或为空白）", suggestions=[], **base)
        if (not isinstance(refs, list) or not refs
                or any(not isinstance(r, dict) for r in refs)):
            return ReviewReport(status="failed", passed=False,
                                error="复核输出结构不符（建议缺来源 source_refs）",
                                suggestions=[], **base)
        for r in refs:
            # OBS-B-010 补强：按输出契约 source_refs: [{document_id, locator}]，
            # 来源条目必须可定位——缺 document_id / locator 或空定位即畸形，
            # 明确记失败，不得以"有字典"冒充有来源。
            did = r.get("document_id")
            loc = r.get("locator")
            if (not isinstance(did, str) or not did.strip()
                    or not isinstance(loc, dict) or not loc):
                return ReviewReport(
                    status="failed", passed=False,
                    error="复核输出结构不符（来源条目缺 document_id 或 locator）",
                    suggestions=[], **base)
    raw_usage = out.get("usage")
    usage_record: dict = {"model": config.model_identifier}
    if isinstance(raw_usage, dict):
        usage_record.update(raw_usage)
    usage_unknown = not (usage_record.get("prompt_tokens")
                         or usage_record.get("completion_tokens"))
    return ReviewReport(status="completed", passed=True,
                        suggestions=[dict(s) for s in suggestions],
                        usage=usage_record, usage_unknown=usage_unknown, **base)


def review_report_staleness(
        report: ReviewReport,
        objects: list[ObjectVersion]) -> tuple[bool, str | None]:
    """按当前对象核对报告依据：缺失/版本变化/同版本内容变化/未纳入复核的对象
    任一成立 → 失效（读取侧判定，不静默沿用旧报告）。"""
    current = {o.object_id: o for o in objects}
    for oid, b in report.binding.items():
        o = current.get(oid)
        if o is None:
            return True, f"对象 {oid} 已不在当前范围，复核依据缺失，报告失效"
        if o.version != b["version"]:
            return True, (f"对象 {oid} 版本已由 v{b['version']} 变为 "
                          f"v{o.version}，报告失效（需重新复核）")
        entry = _object_entries([o])[0]
        if canonical_hash(entry) != b["content_sha256"]:
            return True, (f"对象 {oid} 同版本内容已被改写，报告失效（需重新复核）")
    added = sorted(set(current) - set(report.binding))
    if added:
        return True, f"存在未纳入复核的对象 {added[0]}（共 {len(added)} 项），报告不完整"
    return False, None


class JsonReviewReportStore:
    """任务级复核报告文件存储（原子写；结构无效拒绝读取，不静默重置）。"""

    def __init__(self, root: Path | str):
        self._root = Path(root)
        self._root.mkdir(parents=True, exist_ok=True)

    def _path(self, task_id: str) -> Path:
        if not TASK_ID_RE.match(task_id or ""):
            raise ValueError(f"非法任务标识：{task_id!r}")
        return self._root / f"{task_id}.review.json"

    def save(self, task_id: str, report: ReviewReport) -> None:
        path = self._path(task_id)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps({"report": report.model_dump()},
                                  ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)

    def load(self, task_id: str) -> ReviewReport | None:
        path = self._path(task_id)
        if not path.exists():
            return None
        text = path.read_text(encoding="utf-8")
        try:
            raw = json.loads(text)
        except ValueError as e:
            raise ContractError(
                f"任务 {task_id} 的复核报告不是合法 JSON，拒绝读取"
                f"（请人工核查 {path}）：{e}")
        if not isinstance(raw, dict) or not isinstance(raw.get("report"), dict):
            raise ContractError(
                f"任务 {task_id} 的复核报告结构无效（须为含 report 对象的文件），"
                f"拒绝读取、不按未复核处理（请人工核查 {path}）")
        try:
            return ReviewReport(**raw["report"])
        except (TypeError, ValueError) as e:
            raise ContractError(
                f"任务 {task_id} 的复核报告字段无效，拒绝读取"
                f"（请人工核查 {path}）：{e}")
