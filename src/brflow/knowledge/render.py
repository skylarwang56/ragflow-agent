"""unit 正文渲染（会话B）。

唯一的图片占位与警示行写入点：
- 图片一律渲染为 ``![图注]({{asset_url:<asset_id>}})`` 占位（契约冻结格式），
  渲染层不出现、不注入任何真实 URL；来源正文原样透传，URL 策略由契约
  ``BundleUnit`` 校验器决定（v2 起源文 URL 保留、内联图目标必须占位）；
- 图注来自资产 source_ref 的原文图注，缺失时用"（无图注）"占位，不编造；
- 警示：source_conflict / pending_confirm 生成 ⚠ 行；unchecked / confirmed 不加
  正文警示行，状态仍在资产清单（BundleAsset.consistency）如实保留；
- 适用条件按归属渲染（M 2026-10-30 指示）：主题条件、章节/步骤/流程成员自身
  条件、流程关系条件分别成行，值为 JSON 原样序列化，不做业务推导或措辞改写；
- 段落格式对齐 M.md 冻结样例（tests/unit/delivery_samples.py 的 body_text）。
"""
from __future__ import annotations

import json
import re

from .contracts import ConsistencyStatus, asset_url_token

WARNING_MARK = "⚠"
_NO_CAPTION = "（无图注）"

# §2a 图文内嵌标记（冻结语法，与 review.workbench._IMAGE_MARKER_RE 同源：
# 一行 trim 后恰为 {{img:<asset_id>}}；asset_id 不含空白与花括号）。
# 两处判定的一致性由 tests/unit/test_p3_m_inline_markdown.py 钉死。
_IMAGE_MARKER_LINE_RE = re.compile(r"^\{\{img:([^{}\s]+)\}\}$")

UNIT_CONDITION_LABEL = "适用条件（主题）"
SECTION_CONDITION_LABEL = "适用条件（章节）"
STEP_CONDITION_LABEL = "适用条件（步骤）"
PROCESS_CONDITION_LABEL = "适用条件（流程）"
FLOW_CONDITION_LABEL = "适用条件（流程关系）"


def _caption(captions: dict[str, str | None], asset_id: str) -> str:
    cap = captions.get(asset_id)
    return cap if cap else _NO_CAPTION


def image_lines(asset_ids: list[str], captions: dict[str, str | None]) -> list[str]:
    """按引用顺序生成图片 Markdown 行（每个资产一行，不重复渲染）。"""
    return [f"![{_caption(captions, aid)}]({asset_url_token(aid)})" for aid in asset_ids]


def is_image_marker_line(line: str) -> str | None:
    """§2a 独立行内嵌标记判定：是则返回引用的 asset_id，否则 None（普通段落）。

    与保存侧 review.workbench.is_image_marker_line 同一冻结语法（本模块是
    唯一图片占位写入点，标记→占位的翻译也收敛在此），一致性由测试钉死。"""
    m = _IMAGE_MARKER_LINE_RE.match(line.strip())
    return m.group(1) if m else None


def image_marker_ids(body: str) -> list[str]:
    """按出现顺序返回独立行内嵌标记引用的 asset_id（不去重，供一图一位校验）。
    非独立标记行一律视为普通段落，不改写、不拒绝。"""
    out: list[str] = []
    for line in body.splitlines():
        aid = is_image_marker_line(line)
        if aid:
            out.append(aid)
    return out


def translate_inline_markers(body: str, captions: dict[str, str | None]) -> str:
    """§2a：body 中独立行 ``{{img:<asset_id>}}`` 原位渲染为
    ``![图注]({{asset_url:<asset_id>}})``（唯一图片占位写入点），其余行
    原样保留。调用方须先校验标记与登记配图一致（缺图阻断在编译侧）。"""
    out: list[str] = []
    for line in body.splitlines():
        aid = is_image_marker_line(line)
        out.append(f"![{_caption(captions, aid)}]({asset_url_token(aid)})"
                   if aid else line)
    return "\n".join(out)


def warning_texts(
    asset_ids: list[str],
    consistency: dict[str, ConsistencyStatus],
    captions: dict[str, str | None],
) -> list[str]:
    """按资产引用顺序生成警示文本（不含 ⚠ 前缀；去重保持顺序）。"""
    out: list[str] = []
    for aid in asset_ids:
        status = consistency.get(aid, ConsistencyStatus.UNCHECKED)
        cap = captions.get(aid)
        where = f"（图注：{cap}）" if cap else ""
        if status is ConsistencyStatus.SOURCE_CONFLICT:
            text = (f"图文警示：图片 {aid}{where}与正文描述存在来源冲突"
                    f"（source_conflict），按人工处置带警示保留，未确认一致。")
        elif status is ConsistencyStatus.PENDING_CONFIRM:
            text = f"图文待确认：图片 {aid} 与正文段落的对应关系待人工确认（pending_confirm）。"
        else:
            continue
        if text not in out:
            out.append(text)
    return out


def condition_line(label: str, data: dict) -> str | None:
    """一条归属化条件行：``标签：{JSON 原样}``；空条件不渲染。"""
    if not data:
        return None
    return f"{label}：{json.dumps(data, ensure_ascii=False, sort_keys=True)}"


def condition_lines(pairs: list[tuple[str | None, dict]]) -> list[str]:
    """按 (标签, 条据) 顺序生成条件行，跳过空标签与空条件。"""
    out = []
    for label, data in pairs:
        line = condition_line(label, data) if label else None
        if line:
            out.append(line)
    return out


def render_body(
    title: str,
    parts: list[tuple[str, str, list[str], list[str]]],
    warnings: list[str],
    *,
    preamble: str = "",
    preamble_images: list[str] | None = None,
    unit_condition: str | None = None,
) -> str:
    """渲染一个 unit 的完整正文。

    ``parts`` 为 (子节标题, 完整正文, 图片行, 条件行) 四元组，顺序即 parts
    position；``preamble``/``preamble_images`` 为流程（process）自身正文与配图
    （主题级内容，位于各子节之前）；``unit_condition`` 为主题归属条件行。
    警言行统一附在正文末尾。仅规范化尾随空行；完整原文以 parts/preamble 为准。
    单 part 且标题与 unit 标题一致、且无主题级前置内容时不重复输出 H2。
    """
    chunks = [f"# {title}"]
    if unit_condition:
        chunks.append(unit_condition)
    pre_images = "\n".join(preamble_images or [])
    if preamble.strip() or pre_images:
        block = preamble.rstrip("\n")
        if pre_images:
            block = (block + "\n\n" if block else "") + pre_images
        chunks.append(block)
    single_self_titled = (
        len(parts) == 1 and parts[0][0] == title and not preamble.strip()
        and not pre_images and not parts[0][3])
    for part_title, part_body, imgs, cond_lines in parts:
        body = part_body.rstrip("\n")
        seg = body if single_self_titled else f"## {part_title}\n{body}"
        if cond_lines:
            seg += "\n" + "\n".join(cond_lines)
        if imgs:
            seg = (seg + "\n\n" if seg else "") + "\n".join(imgs)
        chunks.append(seg)
    text = "\n\n".join(chunks)
    if warnings:
        text += "\n\n" + "\n".join(f"{WARNING_MARK} {w}" for w in warnings)
    return text
