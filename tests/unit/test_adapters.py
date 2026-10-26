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
    settings.data_root.mkdir(parents=True, exist_ok=True)  # 测试自备目录；make_engine 不得静默建库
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


# 计划外补充（偏离注明）：验证 timed 异常路径的最小正确形态——
# 计划代码在 except 分支重复传 attempts（kw 已含 attempts 时 TypeError），
# 该测试先钉住修复后行为：error 路径记录 status/error/input_fingerprint/attempts/耗时。
def test_timed_error_path_records_error_and_duration(settings):
    from brflow.adapters.base import timed
    from brflow.storage.db import make_engine
    from brflow.storage.schema import upgrade_to_head

    settings.data_root.mkdir(parents=True, exist_ok=True)  # 测试自备目录；make_engine 不得静默建库
    engine = make_engine(f"sqlite:///{settings.data_root / 'timed.sqlite3'}")
    upgrade_to_head(engine)
    store = Store(engine, settings)

    def boom():
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        timed(boom, store=store, task_id="task_t", stage="vision",
              adapter=SimulatedVision(), input_fingerprint="fp123", attempts=2)
    rows = store.list_adapter_calls("task_t")
    assert len(rows) == 1
    assert rows[0].status == "error" and rows[0].error == "boom"
    assert rows[0].input_fingerprint == "fp123" and rows[0].attempts == 2
    assert rows[0].duration_ms >= 0
