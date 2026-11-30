"""统一 Markdown 序列化（P2 会话C；计划 §6，验收 D01–D05）。

一个任务一个主 ``.md``：**可读正文 + 恰一个完整规范 JSON 块**，两部分由同一
规范快照派生（本模块是唯一派生点，正文不允许由模型或人工另行生成两套）。

职责边界：
- 本模块只做纯序列化/回读/校验，不做文件落盘（落盘走
  ``brflow.export.knowledge_markdown`` 的既有文件完成协议）；
- 规范块标记与围栏规则冻结于契约（``MD_JSON_FENCE_INFO`` /
  ``canonical_md_json_block``），本模块不另造第二套标记；
- 载荷以 ``KnowledgeBundle``（bundle 全量）+ 可选 ``CheckDisposition``（检查
  处置）为唯一来源；业务哈希沿契约由 units+assets 决定；处置等注记由
  ``payload_sha256`` 覆盖完整性（业务哈希不覆盖注记，注记篡改也必须被拦下）；
- 安全边界（D04）：载荷不含凭据/认证原文/本机绝对路径——序列化与回读两侧都
  做深度扫描（疑似敏感键、盘符路径），命中即拒绝，不静默清洗；
- 一致性边界（D03）：正文与规范快照不一致、规范块被篡改、非规范化序列化，
  一律明确报错，不静默信任任一侧。
"""
from __future__ import annotations

import json
import re

from ..errors import ContractError
from ..hashing import canonical_json, sha256_hex
from .contracts import (
    MD_JSON_FENCE_INFO,
    P2_CONTRACTS_VERSION,
    CheckDisposition,
    KnowledgeBundle,
    canonical_md_json_block,
)

MD_SNAPSHOT_VERSION = "p2-md-canonical-v1"
_SNAPSHOT_KIND = "brflow-unified-md"

# 疑似敏感键名（大小写不敏感）：凭据/认证原文绝不入规范载荷（AGENTS.md §6/D04）
_FORBIDDEN_KEY_RE = re.compile(r"api[_-]?key|secret|password|token|authorization", re.IGNORECASE)
# 本机绝对路径形态：盘符 + 冒号 + 反斜杠，或 + 非双斜杠的正斜杠（URL 的
# D04：载荷不得含本机绝对路径。覆盖四类形态（scheme://、日期/分数类斜杠不误伤）：
# - 盘符：``C:\x`` / ``C:/x``（``scheme://`` 因斜杠后紧跟斜杠而不误伤）；
# - UNC：值中任意连续反斜杠（``\\host\share`` 必含；正文极少出现连续反斜杠）；
# - POSIX 绝对路径段：``/home/user/``（前导/中缀皆命中；前一字符为字母数字、
#   ``:`` 或 ``/`` 时不命中——排除 ``scheme://``、``2026/11``、``24/7``、``和/或``
#   与 URL 主机段等误伤）；
# - 前向 UNC：``//host``（无 scheme 的协议相对引用；``scheme://`` 不误伤）。
_UNSAFE_PATH_RES = (
    re.compile(r"[A-Za-z]:(\\|/(?![/]))"),
    re.compile(r"\\\\"),
    re.compile(r"(?<![A-Za-z0-9:/])/[A-Za-z0-9][A-Za-z0-9_.\-]*/"),
    re.compile(r"(?<![A-Za-z0-9:])//"),
)

_OPENER_RE = re.compile(r"(?m)^```" + re.escape(MD_JSON_FENCE_INFO) + r"[ \t]*$")

_BODY_NOTE = (
    "本文件由 BR flow 生成：可读正文与唯一规范 JSON 块由同一规范快照派生；"
    "图片为受控资产引用占位（{{asset_url:<asset_id>}}），未提供公网可访问地址；"
    "规范块是程序可校验数据，正文中其他代码示例均不是规范数据。"
)


class MarkdownFormatError(ContractError):
    """统一 MD 的结构/格式不合法（缺规范块、多规范块、围栏不闭合、非规范化 JSON）。"""


class MarkdownConsistencyError(ContractError):
    """统一 MD 的内容不一致（正文与规范快照漂移、载荷/业务哈希校验失败）。"""


def _reject_unsafe_payload(data) -> None:
    """深度扫描载荷：疑似敏感键与本机绝对路径（盘符/UNC/POSIX）一律拒绝（双侧）。"""

    def _walk(node, origin: str) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                key_text = str(key)
                if _FORBIDDEN_KEY_RE.search(key_text):
                    raise ContractError(
                        f"载荷含疑似敏感键，拒绝导出（{origin}）：{key_text}")
                _walk(value, origin)
        elif isinstance(node, list):
            for item in node:
                _walk(item, origin)
        elif isinstance(node, str):
            for pattern in _UNSAFE_PATH_RES:
                if pattern.search(node):
                    raise ContractError(
                        f"载荷含本机绝对路径（盘符/UNC/POSIX 形态），拒绝导出（{origin}）；"
                        "资产一律用受控相对路径")

    _walk(data, "载荷")


def payload_digest(payload: dict) -> str:
    """载荷完整性摘要：覆盖除 ``payload_sha256`` 外的全部字段（含处置注记）。"""
    rest = {k: v for k, v in payload.items() if k != "payload_sha256"}
    return sha256_hex(canonical_json(rest))


def canonical_payload(
    bundle: KnowledgeBundle, *, dispositions: list[CheckDisposition] | None = None
) -> dict:
    """规范快照载荷（纯函数）：bundle 全量 + 处置 + 版本标识 + 完整性摘要。"""
    data: dict = {
        "snapshot_kind": _SNAPSHOT_KIND,
        "md_snapshot_version": MD_SNAPSHOT_VERSION,
        "p2_contracts_version": P2_CONTRACTS_VERSION,
        "bundle": bundle.model_dump(mode="json"),
        "dispositions": [d.model_dump(mode="json") for d in (dispositions or [])],
    }
    _reject_unsafe_payload(data)
    data["payload_sha256"] = payload_digest(data)
    return data


def readable_body(payload: dict) -> str:
    """由规范快照派生的可读正文（纯函数；派生规则是冻结契约的一部分）。

    图片保持受控资产引用占位与图注原样（不编造可访问地址——计划 §6.2）；
    正文内容即各 unit 的 ``body_text``（编译时已按来源顺序渲染）。
    """
    bundle = payload["bundle"]
    header = f"# BR flow 知识交付（任务 {bundle['task_id']}）"
    unit_bodies = [u["body_text"] for u in bundle["units"]]
    return "\n\n".join([header, _BODY_NOTE, *unit_bodies])


def serialize_markdown(
    bundle: KnowledgeBundle, *, dispositions: list[CheckDisposition] | None = None
) -> str:
    """统一 MD 全文：可读正文 + 唯一规范 JSON 块（同快照派生；字节确定性）。"""
    payload = canonical_payload(bundle, dispositions=dispositions)
    payload_text = canonical_json(payload).decode("utf-8")
    body = readable_body(payload)
    return body + "\n\n" + canonical_md_json_block(payload_text) + "\n"


def _split_canonical_block(text: str) -> tuple[str, str]:
    """切出 (正文部分, 规范块载荷文本)；格式不合法即 ``MarkdownFormatError``。"""
    openers = list(_OPENER_RE.finditer(text))
    if not openers:
        raise MarkdownFormatError(
            "未找到唯一规范 JSON 块（```" + MD_JSON_FENCE_INFO + "）；规范数据缺失，拒绝解析")
    if len(openers) > 1:
        raise MarkdownFormatError(
            "存在多个规范 JSON 块（" + MD_JSON_FENCE_INFO + "）；"
            "无法判定规范数据边界，拒绝解析")
    opener = openers[0]
    lines = text[opener.end():].split("\n")
    closing_idx: int | None = None
    for i, line in enumerate(lines):
        if line.rstrip("\r") == "```":
            closing_idx = i
            break
    if closing_idx is None:
        raise MarkdownFormatError("规范 JSON 块未闭合（缺结束围栏）")
    payload_text = "\n".join(lines[1:closing_idx])
    tail = "\n".join(lines[closing_idx + 1:])
    if tail.strip():
        raise MarkdownFormatError("规范 JSON 块之后存在非空白内容，结构不合法")
    return text[:opener.start()], payload_text


def parse_markdown(text: str) -> dict:
    """回读统一 MD：解析唯一规范块并逐层校验，返回规范载荷 dict。

    校验顺序（任一不过即明确报错，不静默信任任一侧）：
      1. 结构：恰一个标记围栏块、围栏闭合、块后无杂内容、载荷是合法 JSON；
      2. 规范化：载荷文本必须与规范化 JSON 逐字节一致（回读/哈希稳定的前提）；
      3. 安全：敏感键/盘符绝对路径深度扫描（防手工构造的载荷绕过序列化口）；
      4. 载荷完整性：``payload_sha256`` 覆盖 bundle+处置注记（注记篡改也拦截）；
      5. 业务哈希：bundle 按当前内容重算，与载荷记录值比对（units/assets 篡改拦截）；
      6. 处置形状：``CheckDisposition`` 逐条校验；
      7. 正文一致性：正文部分必须与按规范快照派生的正文逐字节一致（D03）。
    """
    body_part, payload_text = _split_canonical_block(text)
    try:
        payload = json.loads(payload_text)
    except ValueError as exc:
        raise MarkdownFormatError(f"规范 JSON 块不是合法 JSON：{exc}") from exc
    if not isinstance(payload, dict):
        raise MarkdownFormatError("规范 JSON 块必须是 JSON 对象")
    if (payload.get("snapshot_kind") != _SNAPSHOT_KIND
            or payload.get("md_snapshot_version") != MD_SNAPSHOT_VERSION):
        raise ContractError(
            f"未知统一 MD 快照版本：kind={payload.get('snapshot_kind')!r} "
            f"version={payload.get('md_snapshot_version')!r}（本实现支持 {_SNAPSHOT_KIND}/"
            f"{MD_SNAPSHOT_VERSION}）")
    canonical_text = canonical_json(payload).decode("utf-8")
    if canonical_text != payload_text:
        raise MarkdownFormatError(
            "规范 JSON 块不是规范化序列化（sort_keys 紧凑形式）；回读/哈希稳定性以规范化为准")
    _reject_unsafe_payload(payload)
    if payload.get("payload_sha256") != payload_digest(payload):
        raise MarkdownConsistencyError(
            "规范块完整性校验失败：载荷内容与 payload_sha256 不一致（规范块被篡改）；"
            "不静默信任任一侧")
    bundle_data = payload.get("bundle")
    if not isinstance(bundle_data, dict):
        raise MarkdownConsistencyError("载荷缺 bundle 段，规范快照不完整")
    stored_business = bundle_data.get("business_sha256")
    rebuilt = KnowledgeBundle.model_validate(bundle_data)
    if rebuilt.business_sha256 != stored_business:
        raise MarkdownConsistencyError(
            "规范块业务哈希校验失败：units/assets 内容与 business_sha256 不一致（内容被篡改）；"
            "不静默信任任一侧")
    for item in payload.get("dispositions", []):
        CheckDisposition.model_validate(item)
    expected_body = readable_body(payload) + "\n\n"
    if body_part != expected_body:
        raise MarkdownConsistencyError(
            "可读正文与规范快照不一致：正文与按规范 JSON 派生的正文不匹配"
            "（正文可能被人工修改，或规范块与正文非同一快照派生）；不静默信任任一侧")
    return payload


__all__ = [
    "MD_SNAPSHOT_VERSION",
    "MarkdownFormatError",
    "MarkdownConsistencyError",
    "canonical_payload",
    "payload_digest",
    "readable_body",
    "serialize_markdown",
    "parse_markdown",
]
