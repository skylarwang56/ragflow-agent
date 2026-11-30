"""finding 主体资源标签解析与可见性（P1 PR-2，交付说明 §1.2/F1 断链长期方案）。

统一"持久化映射优先、历史行回退"的读取规则，供两处消费：
- ``review.service.resolve`` → :func:`ensure_participants_visible`（写闸门，默认拒绝）；
- ``export.report`` → :func:`participant_labels` + ``can_see``（展示过滤为占位，
  计数与类型保持透明）。

无任何放行分支（AGENTS §11.1）：主体不可解析/资源不存在/映射畸形/标签为空，
一律按不可见处理——消解路径抛 PermissionDeniedError，展示路径输出占位。
"""
import re

from ..auth.service import ensure_visible
from ..errors import PermissionDeniedError

# draft 配对 finding 的 subject_id 形如 draft[i]~draft[j]（checks 阶段全量草稿下标）
_DRAFT_PAIR_RE = re.compile(r"^draft\[(\d+)\]~draft\[(\d+)\]$")


def _labels_ok(mapping) -> bool:
    """持久化映射形态：两元素、每项为标签列表（draft 配对恰引用两个草稿）。"""
    return (isinstance(mapping, list) and len(mapping) == 2
            and all(isinstance(x, list) for x in mapping))


def _draft_pair_labels_from_stage_results(store, finding) -> list | None:
    """历史行回退（F1 修复的 P0 形态）：从 stage_results 现场解析配对草稿标签。

    任一步不可解析（任务/stage_results 缺失、无草稿、索引越界、标签缺失/畸形）
    → None（语义=主体不可解析，由调用方默认拒绝或占位）。
    """
    match = _DRAFT_PAIR_RE.match(finding.subject_id or "")
    if match is None:
        return None
    task = store.get_task(finding.task_id) if finding.task_id else None
    entries = None
    if task is not None and isinstance(task.stage_results, dict):
        text_stage = task.stage_results.get("text:drafts")
        if isinstance(text_stage, dict):
            entries = text_stage.get("drafts")
    labels = []
    for idx in (int(match.group(1)), int(match.group(2))):
        try:
            draft = entries[idx].get("draft")  # type: ignore[index]
            pair = draft.get("access_labels")
        except (TypeError, IndexError, AttributeError, KeyError):
            return None
        if not isinstance(pair, list):
            return None
        labels.append(pair)
    return labels


def participant_labels(store, finding) -> list | None:
    """finding 引用资源的标签映射（每个被引用资源一项）；None=不可解析。

    - draft 配对：持久化 ``subject_labels`` 优先（畸形 → None，不回退
      stage_results——写入方异常时宁可拒绝，不做猜测性解析）；
      历史行（NULL，迁移 0003 前落库）→ stage_results 回退；
    - source（批次级聚合异常，OBS-M-006）：主体=任务文档来源内容，标签以
      写入方落库时持久化的逐项 ``subject_labels`` 为准（每项=一个参与来源块
      的独立标签集合）；缺失/畸形 → None；
    - asset / object / flow：资源行 access_labels（缺失版本取最新版本）；
      资源不存在 → None；
    - 未知主体类型 → None。
    """
    if finding.subject_type == "draft":
        if finding.subject_labels is not None:
            return finding.subject_labels if _labels_ok(finding.subject_labels) else None
        return _draft_pair_labels_from_stage_results(store, finding)
    if finding.subject_type == "source":
        # 受控解析（OBS-M-006，复审修正）：每项 = 一个参与来源块的独立标签
        # 集合，调用方对每项分别 ensure_visible（全部可见才放行）——与
        # "各参与资源均须可见"同口径；空集/畸形/缺失 → None（默认拒绝/占位），
        # 不用整文档并集替代。不读现场、不猜测。
        mapping = finding.subject_labels
        if (isinstance(mapping, list) and mapping
                and all(isinstance(item, list) and item
                        and all(isinstance(x, str) and x for x in item)
                        for item in mapping)):
            return [list(item) for item in mapping]
        return None
    if finding.subject_type == "asset":
        asset = store.get_asset(finding.subject_id)
        return [list(asset.access_labels)] if asset is not None else None
    if finding.subject_type in ("object", "flow"):
        obj = (store.get_object(finding.subject_id, finding.subject_version)
               if finding.subject_version is not None
               else store.latest_versions([finding.subject_id]).get(finding.subject_id))
        return [list(obj.access_labels)] if obj is not None else None
    return None


def ensure_participants_visible(store, actor, finding) -> None:
    """消解闸门：任一被引用资源不可解析或标签对操作者不可见 → PermissionDenied。"""
    labels = participant_labels(store, finding)
    if labels is None:
        raise PermissionDeniedError(
            f"发现主体不可解析，默认拒绝消解：{finding.subject_type}:{finding.subject_id}")
    for i, item in enumerate(labels):
        ensure_visible(actor, list(item),
                       f"发现主体资源 {finding.subject_id}#{i}")
