"""C：主题 chunk payload 组装测试。

边界（执行单 §9/§14.6）：
- {{asset_url:<id>}} 只能用已核验 URL 替换；未核验图片必须报失败，禁止降级纯文字；
- 溯源块带 unit_id/对象版本/来源定位/警示，不编造角色与依赖；
- payload 哈希稳定（重复保护比对依据）。
"""
from __future__ import annotations

import hashlib

import pytest

from brflow.knowledge.contracts import asset_url_token
from brflow.publish import build_unit_payload, render_unit_body
from tests.unit.delivery_samples import fictional_bundle


def test_render_replaces_verified_tokens():
    bundle = fictional_bundle()
    unit = bundle.units[0]
    body = render_unit_body(unit, {"image_01": "https://ragflow.example.invalid/v1/document/image/img_9"})
    assert "{{asset_url:" not in body
    assert "https://ragflow.example.invalid/v1/document/image/img_9" in body


def test_render_fails_hard_when_asset_unverified():
    """缺核验 URL 不得降级为纯文字成功（执行单 §9）。"""
    bundle = fictional_bundle()
    unit = bundle.units[0]
    with pytest.raises(Exception) as ei:
        render_unit_body(unit, {})
    assert "image_01" in str(ei.value)


def test_payload_contains_provenance_and_keywords():
    bundle = fictional_bundle()
    unit = bundle.units[0]
    urls = {"image_01": "https://ragflow.example.invalid/v1/document/image/img_9"}
    content, meta = build_unit_payload(unit, urls)
    assert unit.unit_id in content
    assert "sec_demo_001" in content and "v1" in content  # 对象与版本
    assert "doc_demo" in content  # 来源定位
    assert meta["important_keywords"], "关键词不得为空"
    assert "image_01" in meta["important_keywords"]
    # 正文含全部子节与图文警示
    assert "统一收集用户信息并申请账户" in content
    assert "中心和用户新增用模板获取" in content
    assert "来源冲突" in content


def test_payload_hash_stable_and_url_breaks_hash():
    bundle = fictional_bundle()
    unit = bundle.units[0]
    urls = {"image_01": "https://ragflow.example.invalid/v1/document/image/img_9"}
    c1, _ = build_unit_payload(unit, urls)
    c2, _ = build_unit_payload(unit, dict(urls))
    assert hashlib.sha256(c1.encode()).hexdigest() == hashlib.sha256(c2.encode()).hexdigest()
    other = dict(urls, image_01="https://ragflow.example.invalid/v1/document/image/img_OTHER")
    c3, _ = build_unit_payload(unit, other)
    assert c1 != c3  # URL 属于业务内容，进入哈希


def test_no_real_urls_leak_for_imageless_unit_without_verified():
    bundle = fictional_bundle()
    unit = bundle.units[1]  # 无图主题
    content, meta = build_unit_payload(unit, {})
    assert "附录A" in content
    assert "{{asset_url:" not in content
