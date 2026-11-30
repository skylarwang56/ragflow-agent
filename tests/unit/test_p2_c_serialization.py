"""P2-C：统一 Markdown 序列化（可读正文 + 唯一完整规范 JSON 块）。

验收依据（P2 计划 §6、验收清单 D01–D05）：
- 一个任务一个主 .md：可读正文 + 恰一个 ``json brflow-knowledge`` 规范块；
- 两部分由同一规范快照派生；正文与规范块不一致必须明确报错，不静默信任任一侧；
- 回读/再序列化业务哈希稳定（字节稳定）；
- 载荷覆盖对象/版本/正文/来源/关系/条件/图引/检查与处置，无 Key、无本机绝对路径。
"""
from __future__ import annotations

import json

import pytest

from brflow.errors import ContractError
from brflow.knowledge.contracts import (
    MD_JSON_FENCE_INFO,
    CheckDisposition,
    ConsistencyStatus,
)
from brflow.knowledge.p2_serialization import (
    MarkdownConsistencyError,
    MarkdownFormatError,
    canonical_payload,
    payload_digest,
    parse_markdown,
    readable_body,
    serialize_markdown,
)
from tests.unit.delivery_samples import fictional_bundle

FENCE_OPENER = "```" + MD_JSON_FENCE_INFO


# ---------------------------------------------------------------------------
# 序列化形态：可读正文 + 恰一个规范块（D01）
# ---------------------------------------------------------------------------


def test_serialize_contains_body_and_exactly_one_canonical_block():
    text = serialize_markdown(fictional_bundle())
    assert text.count(FENCE_OPENER) == 1
    body, _, block_part = text.partition(FENCE_OPENER + "\n")
    assert "账号申请" in body  # 可读正文包含知识内容
    assert "```" in block_part  # 围栏闭合
    payload_text = block_part.rpartition("\n```")[0]
    json.loads(payload_text)  # 标准解析器可读


def test_body_image_reference_keeps_controlled_token_and_caption():
    text = serialize_markdown(fictional_bundle())
    assert "{{asset_url:image_01}}" in text
    assert "（虚构图注）演示系统模板下载页" in text


# ---------------------------------------------------------------------------
# 回读与哈希稳定（D03）
# ---------------------------------------------------------------------------


def test_roundtrip_payload_identical_and_bytes_stable():
    bundle = fictional_bundle()
    text = serialize_markdown(bundle)
    payload = parse_markdown(text)
    assert payload["bundle"]["business_sha256"] == bundle.business_sha256
    assert payload_digest(payload) == payload_digest(canonical_payload(bundle))
    # 再序列化字节稳定（同一 bundle 与同一解析载荷均得同一文件）
    assert serialize_markdown(bundle) == text
    from brflow.knowledge.contracts import KnowledgeBundle

    rebuilt = KnowledgeBundle.model_validate(payload["bundle"])
    assert rebuilt.business_sha256 == bundle.business_sha256
    assert serialize_markdown(rebuilt) == text


def test_parse_returns_dispositions_roundtrip():
    d = CheckDisposition(
        disposition_id="disp_demo_001", subject_type="asset", subject_id="image_01",
        status=ConsistencyStatus.SOURCE_CONFLICT, finding_ids=["f_1"],
        action="keep_with_note", note="人工选择带警示保留", decided_by="reviewer-demo-1",
        decided_at="2026-11-02T09:00:00+08:00",
        basis_hashes={"asset:image_01": "a" * 64},
    )
    text = serialize_markdown(fictional_bundle(), dispositions=[d])
    payload = parse_markdown(text)
    assert payload["dispositions"] == [d.model_dump(mode="json")]


# ---------------------------------------------------------------------------
# 格式与一致性失败（D03：不一致必须明确报错）
# ---------------------------------------------------------------------------


def test_parse_rejects_markdown_without_canonical_block():
    with pytest.raises(MarkdownFormatError, match="规范"):
        parse_markdown("# 只有正文，没有规范块\n")


def test_parse_rejects_two_canonical_blocks():
    text = serialize_markdown(fictional_bundle())
    duplicated = text + "\n\n" + text
    with pytest.raises(MarkdownFormatError, match="多个"):
        parse_markdown(duplicated)


def test_parse_rejects_body_modified_without_json():
    bundle = fictional_bundle()
    text = serialize_markdown(bundle)
    tampered = text.replace("从演示系统的下载路径获取模板",
                            "（人工改写后的正文）", 1)
    assert tampered != text
    with pytest.raises(MarkdownConsistencyError, match="正文"):
        parse_markdown(tampered)


def test_parse_rejects_json_content_tampering():
    bundle = fictional_bundle()
    text = serialize_markdown(bundle)
    payload = parse_markdown(text)
    payload["bundle"]["units"][0]["title"] += "（规范块被篡改）"
    reserialized = (
        readable_body(payload) + "\n\n```" + MD_JSON_FENCE_INFO + "\n"
        + json.dumps(payload, ensure_ascii=False, sort_keys=True,
                     separators=(",", ":")) + "\n```\n"
    )
    with pytest.raises(ContractError):
        parse_markdown(reserialized)


def test_parse_rejects_payload_digest_tampering_alone():
    """只改处置注记（不动 units/assets）也必须被载荷完整性哈希拦下。"""
    d = CheckDisposition(
        disposition_id="disp_demo_002", subject_type="asset", subject_id="image_01",
        status=ConsistencyStatus.SOURCE_CONFLICT, action="pending_manual",
        decided_by="reviewer-demo-1", decided_at="2026-11-02T09:00:00+08:00",
    )
    text = serialize_markdown(fictional_bundle(), dispositions=[d])
    payload = parse_markdown(text)
    payload["dispositions"][0]["note"] = "（注记被暗中改写）"
    reserialized = (
        readable_body(payload) + "\n\n```" + MD_JSON_FENCE_INFO + "\n"
        + json.dumps(payload, ensure_ascii=False, sort_keys=True,
                     separators=(",", ":")) + "\n```\n"
    )
    with pytest.raises(ContractError):
        parse_markdown(reserialized)


# ---------------------------------------------------------------------------
# 载荷完整性：域覆盖（D02）与安全边界（D04）
# ---------------------------------------------------------------------------


def test_payload_covers_required_domains():
    payload = canonical_payload(fictional_bundle())
    bundle_section = payload["bundle"]
    assert bundle_section["task_id"] == "task_demo_001"
    assert bundle_section["source_sha256"]
    assert bundle_section["schema_version"] and bundle_section["contract_version"]
    unit = bundle_section["units"][0]
    assert unit["object_refs"][0]["object_id"] == "sec_demo_001"
    assert unit["object_refs"][0]["version"] == 1
    assert unit["body_text"]  # 完整正文
    assert unit["parts"][0]["source_refs"]  # 来源定位
    assert unit["parts"][0]["applicability"] is not None  # 条件
    assert unit["asset_refs"] == ["image_01"]  # 图引
    assert unit["warnings"]  # 检查警示
    asset = bundle_section["assets"][0]
    assert asset["consistency"] == ConsistencyStatus.SOURCE_CONFLICT.value
    assert bundle_section["approvals"]  # 批准证据快照
    assert bundle_section["assets"][0]["rel_path"] == "demo/image_01.png"


def test_serialize_rejects_local_absolute_path_in_dispositions():
    d = CheckDisposition(
        disposition_id="disp_demo_003", subject_type="asset", subject_id="image_01",
        status=ConsistencyStatus.SOURCE_CONFLICT, action="keep_with_note",
        note="依据文件 C:\\brflow-demo\\data\\assets\\image_01.png（本机绝对路径）",
        decided_by="reviewer-demo-1", decided_at="2026-11-02T09:00:00+08:00",
    )
    with pytest.raises(ContractError, match="绝对路径"):
        serialize_markdown(fictional_bundle(), dispositions=[d])


def test_payload_guard_rejects_sensitive_keys():
    from brflow.knowledge.p2_serialization import _reject_unsafe_payload

    with pytest.raises(ContractError, match="api_key"):
        _reject_unsafe_payload({"meta": {"api_key": "x"}})
    with pytest.raises(ContractError, match="(?i)token"):
        _reject_unsafe_payload({"list": [{"accessToken": "x"}]})
    with pytest.raises(ContractError, match="绝对路径"):
        _reject_unsafe_payload({"note": "path C:/Users/x/y.png"})


# ---------------------------------------------------------------------------
# OBS-C-003：UNC / POSIX 绝对路径同盘符一样拒绝；合法引用放行
# ---------------------------------------------------------------------------


def test_serialize_rejects_unc_path_in_dispositions():
    d = CheckDisposition(
        disposition_id="disp_demo_004", subject_type="asset", subject_id="image_01",
        status=ConsistencyStatus.SOURCE_CONFLICT, action="keep_with_note",
        note="共享目录 \\\\host\\share\\file.docx 上的原件（UNC 绝对路径）",
        decided_by="reviewer-demo-1", decided_at="2026-11-02T09:00:00+08:00",
    )
    with pytest.raises(ContractError, match="绝对路径"):
        serialize_markdown(fictional_bundle(), dispositions=[d])


def test_serialize_rejects_posix_absolute_path_in_dispositions():
    d = CheckDisposition(
        disposition_id="disp_demo_005", subject_type="asset", subject_id="image_01",
        status=ConsistencyStatus.SOURCE_CONFLICT, action="keep_with_note",
        note="原件位于 /home/user/file.docx（POSIX 绝对路径）",
        decided_by="reviewer-demo-1", decided_at="2026-11-02T09:00:00+08:00",
    )
    with pytest.raises(ContractError, match="绝对路径"):
        serialize_markdown(fictional_bundle(), dispositions=[d])


def test_payload_guard_rejects_unc_and_posix_forms():
    from brflow.knowledge.p2_serialization import _reject_unsafe_payload

    unsafe = [
        {"note": "UNC \\\\host\\share\\file.docx"},          # 中缀 UNC
        {"note": "POSIX /home/user/file.docx"},              # 中缀 POSIX
        {"note": "/etc/passwd 清单"},                        # 前导 POSIX
        {"note": "见 //host/share/manual.docx"},             # 前向 UNC（无 scheme）
        {"note": "C:\\brflow-demo\\x.png"},                  # 盘符（回归保持）
    ]
    for payload in unsafe:
        with pytest.raises(ContractError, match="绝对路径"):
            _reject_unsafe_payload(payload)


def test_payload_guard_allows_urls_and_controlled_relative_refs():
    from brflow.knowledge.p2_serialization import _reject_unsafe_payload

    _reject_unsafe_payload({
        "note": "外部地址 https://demo.example.invalid/manual；"
                "受控引用 demo/image_01.png；日常写法和/或 24/7 值班",
        "body": "下载地址：https://demo.example.invalid/manual（源文原文含 URL，必须保留）",
        "rel": "demo/assets/image_01.png",
        "placeholder": "{{asset_url:image_01}}",
    })


def test_parse_rejects_unc_and_posix_paths_tampered_into_block():
    """回读侧同样拒绝：把 UNC/POSIX 路径手工塞进规范块，守卫先于完整性哈希拦截。"""
    d = CheckDisposition(
        disposition_id="disp_demo_006", subject_type="asset", subject_id="image_01",
        status=ConsistencyStatus.SOURCE_CONFLICT, action="keep_with_note",
        note="（原始合法注记）",
        decided_by="reviewer-demo-1", decided_at="2026-11-02T09:00:00+08:00",
    )
    text = serialize_markdown(fictional_bundle(), dispositions=[d])
    payload = parse_markdown(text)
    for tampered_note in ("共享 \\\\host\\share\\f.docx", "位于 /home/user/f.docx"):
        payload["dispositions"][0]["note"] = tampered_note
        reserialized = (
            readable_body(payload) + "\n\n```" + MD_JSON_FENCE_INFO + "\n"
            + json.dumps(payload, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":")) + "\n```\n"
        )
        with pytest.raises(ContractError, match="绝对路径"):
            parse_markdown(reserialized)
