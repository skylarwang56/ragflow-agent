"""P2 会话 B：可选轻量模型 review 服务测试（唯一写入者：B）。

验收清单 §4：默认关闭且无外部请求；显式配置 model；产出只含带来源的建议、
不改对象/不批准/不发布；复核失败、未运行、失效各自明确，失败≠通过；
只读文字不得声称看过原图；输出绑定对象版本，编辑后失效；用量未知不编造。
"""
from __future__ import annotations

import json

import pytest
from pydantic import ValidationError

from brflow.errors import ContractError
from brflow.hashing import canonical_hash
from brflow.models.enums import ObjectType
from brflow.models.objects import ObjectVersion, SourceRef
from brflow.review.model_review import (
    ReviewConfig,
    JsonReviewReportStore,
    review_payload,
    review_report_staleness,
    run_review,
)

TASK_ID = "task_p2b_review"
NOW = "2026-11-02T12:00:00"


class FakeReviewClient:
    """注入式 Fake：记录调用与载荷；返回固定建议与可配置 usage。

    raw 非 None 时原样返回（模拟任意畸形输出）；model_identifier 模拟
    客户端自声明模型（None=未声明，服务端应拒绝，见 OBS-B-009）。
    """

    def __init__(self, usage=None, suggestions=None, raw=None,
                 model_identifier=None):
        self.calls = 0
        self.payloads = []
        self.model_identifier = model_identifier
        self._raw = raw
        self._usage = usage if usage is not None else {}
        self._suggestions = suggestions if suggestions is not None else [
            {"subject_object_id": "obj_r1", "severity": "info",
             "suggestion": "（虚构建议）核实步骤条件的适用范围",
             "source_refs": [{"document_id": "doc_r", "locator": {"section_id": "s1"}}]}]

    def review(self, payload: dict) -> dict:
        self.calls += 1
        self.payloads.append(payload)
        if self._raw is not None:
            return self._raw
        return {"suggestions": self._suggestions, "usage": self._usage}


class FailingReviewClient:
    def __init__(self, message="review 模型不可用"):
        self._message = message
        self.calls = 0

    def review(self, payload: dict) -> dict:
        self.calls += 1
        raise RuntimeError(self._message)


def _obj(object_id="obj_r1", version=1, body="（虚构）点击进入模板下载页。"):
    return ObjectVersion(
        object_id=object_id, version=version, otype=ObjectType.SECTION,
        title="（虚构）模板下载说明", body=body,
        image_refs=["ast_r1"],
        source_refs=[SourceRef(document_id="doc_r",
                               locator={"section_id": "s1"},
                               excerpt_hash="a" * 64)],
        access_labels=["general"])


def _config(**kw):
    return ReviewConfig(enabled=True, model_identifier="qwen3.8-flash（待确认）",
                        **kw)


# ---- 配置与开关 ------------------------------------------------------------


def test_review_disabled_by_default():
    cfg = ReviewConfig()
    assert cfg.enabled is False
    assert cfg.model_identifier is None


def test_enabled_requires_explicit_model_identifier():
    with pytest.raises(ValidationError):
        ReviewConfig(enabled=True)  # 未显式给 model → 拒绝构造
    with pytest.raises(ValidationError):
        ReviewConfig(enabled=True, model_identifier="   ")  # 空白等同未配置


def test_run_disabled_makes_no_client_call():
    cfg = ReviewConfig()  # 默认关
    fake = FakeReviewClient()
    report = run_review(TASK_ID, [_obj()], fake, cfg, now=NOW)
    assert fake.calls == 0  # 默认关闭时无任何外部请求
    assert report.status == "disabled"
    assert report.passed is False


# ---- 输入边界：纯文字、不声称重看图 ----------------------------------------


def test_payload_is_text_only_and_advisory():
    payload = review_payload(TASK_ID, [_obj()])
    assert "images" not in payload
    for entry in payload["objects"]:
        assert not any("image" in k for k in entry)  # 不携带图引/图字节
        assert entry["body"] and entry["title"]
    assert payload["instruction"]  # 生成指令存在
    assert "建议" in payload["instruction"]
    assert not any("批准" in payload["instruction"] or "发布" in payload["instruction"]
                   for _ in [0])


def test_completed_report_never_claims_image_review():
    fake = FakeReviewClient()
    report = run_review(TASK_ID, [_obj()], fake, _config(), now=NOW)
    assert report.status == "completed"
    assert report.passed is True
    assert "未重新查看图片" in report.note
    assert fake.payloads and "images" not in fake.payloads[0]


# ---- 建议输出与绑定 --------------------------------------------------------


def test_completed_binds_object_versions_and_content_hashes():
    o1, o2 = _obj(), _obj("obj_r2", body="（虚构）另一节正文。")
    fake = FakeReviewClient()
    report = run_review(TASK_ID, [o1, o2], fake, _config(), now=NOW)
    assert set(report.binding) == {"obj_r1", "obj_r2"}
    assert report.binding["obj_r1"]["version"] == 1
    expected = canonical_hash(review_payload(TASK_ID, [o1, o2])["objects"][0])
    assert report.binding["obj_r1"]["content_sha256"] == expected
    assert report.created_at == NOW
    assert report.model_identifier == _config().model_identifier
    assert report.prompt_version


def test_suggestions_carry_source_and_do_not_mutate_objects():
    o1 = _obj()
    fake = FakeReviewClient()
    report = run_review(TASK_ID, [o1], fake, _config(), now=NOW)
    s = report.suggestions[0]
    assert s["suggestion"] and s["source_refs"]
    # 建议性输出：对象本体未被修改（纯数据进出，无副作用）
    assert o1.body == "（虚构）点击进入模板下载页。"
    assert o1.version == 1


def test_non_list_suggestions_is_failure_not_completion():
    fake = FakeReviewClient(suggestions="恶意字符串输出")
    report = run_review(TASK_ID, [_obj()], fake, _config(), now=NOW)
    assert report.status == "failed"
    assert report.passed is False
    assert report.error


# ---- OBS-B-010：畸形输出明确记失败，不冒充完成 ------------------------------


def test_missing_suggestions_key_is_failure_not_completion():
    """缺 suggestions 字段的输出（如 {}）→ 失败，不是完成。"""
    fake = FakeReviewClient(raw={"usage": {}})
    report = run_review(TASK_ID, [_obj()], fake, _config(), now=NOW)
    assert report.status == "failed"
    assert report.passed is False
    assert "suggestions" in report.error


def test_suggestion_items_missing_required_fields_are_failure():
    """每条建议必须带对象标识、建议内容、来源；缺任一 → 失败，不冒充完成。"""
    bad_shapes = [
        [{}],
        [{"subject_object_id": "o1"}],
        [{"subject_object_id": "o1", "suggestion": "s"}],
        [{"suggestion": "s", "source_refs": [{"document_id": "d"}]}],
        [{"subject_object_id": "o1", "suggestion": "   ",
          "source_refs": [{"document_id": "d"}]}],
        [{"subject_object_id": "o1", "suggestion": "s", "source_refs": []}],
        [{"subject_object_id": "o1", "suggestion": "s",
          "source_refs": ["不是对象"]}],
        # OBS-B-010 补强：来源条目须可定位（按输出契约含 document_id + locator）
        [{"subject_object_id": "o1", "suggestion": "s", "source_refs": [{}]}],
        [{"subject_object_id": "o1", "suggestion": "s",
          "source_refs": [{"locator": {"page": 1}}]}],
        [{"subject_object_id": "o1", "suggestion": "s",
          "source_refs": [{"document_id": "   ", "locator": {"page": 1}}]}],
        [{"subject_object_id": "o1", "suggestion": "s",
          "source_refs": [{"document_id": "d"}]}],
        [{"subject_object_id": "o1", "suggestion": "s",
          "source_refs": [{"document_id": "d", "locator": {}}]}],
    ]
    for bad in bad_shapes:
        fake = FakeReviewClient(suggestions=bad)
        report = run_review(TASK_ID, [_obj()], fake, _config(), now=NOW)
        assert report.status == "failed", bad
        assert report.passed is False, bad
        assert report.error, bad
        assert report.suggestions == []


def test_explicit_empty_suggestions_list_completes():
    """显式 suggestions=[]（复核未发现疑点）→ 正常完成。"""
    fake = FakeReviewClient(suggestions=[])
    report = run_review(TASK_ID, [_obj()], fake, _config(), now=NOW)
    assert report.status == "completed"
    assert report.passed is True
    assert report.suggestions == []


# ---- 用量：未知不编造 ------------------------------------------------------


def test_usage_unknown_when_service_returns_nothing():
    fake = FakeReviewClient(usage={})
    report = run_review(TASK_ID, [_obj()], fake, _config(), now=NOW)
    assert report.usage_unknown is True
    assert report.usage.get("model") == _config().model_identifier
    assert "prompt_tokens" not in report.usage  # 不编造数字


def test_usage_recorded_when_service_returns_it():
    fake = FakeReviewClient(usage={"model": "m", "prompt_tokens": 10,
                                   "completion_tokens": 5})
    report = run_review(TASK_ID, [_obj()], fake, _config(), now=NOW)
    assert report.usage_unknown is False
    assert report.usage["prompt_tokens"] == 10


# ---- 失败≠通过 -------------------------------------------------------------


def test_client_failure_is_failed_never_pass():
    fake = FailingReviewClient("review 模型 404")
    report = run_review(TASK_ID, [_obj()], fake, _config(), now=NOW)
    assert fake.calls == 1
    assert report.status == "failed"
    assert report.passed is False
    assert "404" in report.error
    assert report.suggestions == []


# ---- 版本绑定失效 ----------------------------------------------------------


def test_stale_after_object_revision_valid_when_unchanged():
    o1 = _obj()
    report = run_review(TASK_ID, [o1], FakeReviewClient(), _config(), now=NOW)
    stale, reason = review_report_staleness(report, [o1])
    assert stale is False and reason is None

    o2 = _obj(version=2, body="（修订后正文）用户列表说明（虚构）。")
    stale2, reason2 = review_report_staleness(report, [o2])
    assert stale2 is True and reason2
    # 版本回到 v1 但正文改了（同版本不同内容）→ 也失效
    o3 = _obj(body="（改写正文）模板下载入口（虚构）。")
    stale3, _ = review_report_staleness(report, [o3])
    assert stale3 is True
    # 对象被移出 scope → 同样失效（绑定不完整）
    stale4, reason4 = review_report_staleness(report, [])
    assert stale4 is True and reason4


# ---- 报告存储（与处置存储同一纪律：结构无效拒绝，不静默重置） --------------


def test_report_store_roundtrip_and_missing(tmp_path):
    store = JsonReviewReportStore(tmp_path)
    report = run_review(TASK_ID, [_obj()], FakeReviewClient(), _config(), now=NOW)
    store.save(TASK_ID, report)
    loaded = store.load(TASK_ID)
    assert loaded is not None and loaded.status == "completed"
    assert store.load("task_never") is None


def test_report_store_rejects_corrupted_existing_file(tmp_path):
    store = JsonReviewReportStore(tmp_path)
    p = tmp_path / f"{TASK_ID}.review.json"
    p.write_text('{"something_else": 1}', encoding="utf-8")
    with pytest.raises(ContractError):
        store.load(TASK_ID)
    p.write_text('not json at all', encoding="utf-8")
    with pytest.raises(ContractError):
        store.load(TASK_ID)
