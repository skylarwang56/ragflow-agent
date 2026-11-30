"""主题 chunk 载荷组装（会话C所有）。

边界（执行单 §1/§9）：
- ``{{asset_url:<asset_id>}}`` 只能用**已核验** URL 替换；任何未核验图片一律
  报失败，禁止降级为纯文字成功；
- 源文正文中的 URL 属原文内容原样保留（v2 契约）；替换只针对占位符；
- 溯源块携带 unit_id、对象版本、来源定位、图文警示——不编造角色与先后依赖；
- 载荷内容哈希是重复保护与读回比对的依据（URL 属业务内容，参与哈希）。
"""
from __future__ import annotations

import hashlib
import re

from brflow.knowledge.contracts import BundleUnit

from .errors import PublishPayloadError

_ASSET_TOKEN_RE = re.compile(r"\{\{asset_url:([^{}]+)\}\}")
_MAX_KEYWORDS = 12


def render_unit_body(unit: BundleUnit, verified_urls: dict[str, str]) -> str:
    """用已核验 URL 替换正文占位符；缺核验即失败，不静默留占位或删图。"""

    def _sub(match: re.Match[str]) -> str:
        asset_id = match.group(1).strip()
        url = verified_urls.get(asset_id)
        if not url:
            raise PublishPayloadError(
                f"资产 {asset_id} 尚无已核验 URL，禁止降级为纯文字（unit {unit.unit_id}）")
        return url

    rendered = _ASSET_TOKEN_RE.sub(_sub, unit.body_text)
    if "{{asset_url:" in rendered:
        raise PublishPayloadError(f"正文仍残留图片占位符（unit {unit.unit_id}）")
    return rendered


def _source_lines(unit: BundleUnit) -> list[str]:
    lines: list[str] = []
    for ref in unit.source_refs:
        locator = ref.locator or {}
        heading = ">".join(locator.get("heading_path", []) or [])
        para = locator.get("paragraph_index")
        piece = f"来源：{ref.document_id} | {locator.get('type', '')}"
        if heading:
            piece += f" | {heading}"
        if para is not None:
            piece += f" | 段{para}"
        piece += f" | 摘要:{(ref.excerpt_hash or '')[:8]}"
        lines.append(piece)
    return lines


def keywords_for(unit: BundleUnit) -> list[str]:
    ordered: list[str] = []
    candidates = [
        unit.title[:24],
        unit.unit_id,
        *(f"{r.object_id}v{r.version}" for r in unit.object_refs),
        *unit.asset_refs,
    ]
    for item in candidates:
        if item and item not in ordered:
            ordered.append(item)
        if len(ordered) >= _MAX_KEYWORDS:
            break
    return ordered


def build_unit_payload(unit: BundleUnit, verified_urls: dict[str, str]) -> tuple[str, dict]:
    """返回 (完整载荷正文, 写入元数据)。确定性：同输入同输出（重复保护前提）。"""
    body = render_unit_body(unit, verified_urls)
    lines = [body, "", "—— BR flow 知识对象溯源 ——",
             f"知识对象：{unit.unit_id}",
             "对象版本：" + "；".join(
                 f"{r.object_id} v{r.version}（{r.otype}）" for r in unit.object_refs)]
    lines.extend(_source_lines(unit))
    for warning in unit.warnings:
        lines.append(f"警示：{warning}")
    content = "\n".join(lines)
    return content, {"important_keywords": keywords_for(unit)}


def payload_sha256(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()
