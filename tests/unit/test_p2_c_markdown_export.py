"""P2-C：统一 Markdown 任务导出（一任务一主 MD；write_artifact 协议复用）。

验收依据（P2 计划 §6.1、验收清单 D01/D03/D04）：
- 一个任务默认一个主 ``.md``：可读正文 + 唯一完整规范 JSON 块；
- 走既有文件完成协议（preparing→临时→原子改名→回读校验→ready），登记独立
  kind="knowledge_markdown"，不建第二套协议；
- 不覆盖历史：每次导出独立子目录；同 bundle 字节稳定；
- 导出前置校验失败（含绝对路径注记）不落任何快照行；
- 崩溃恢复沿用 recover_pending，不把缺文件/坏文件补成 ready。
- Word 通道不受影响（本轮不改 export/docx.py，既有 test_export_docx 保持通过）。
"""
from __future__ import annotations

import pytest

from brflow.errors import ContractError
from brflow.export.files import recover_pending
from brflow.knowledge.contracts import CheckDisposition, ConsistencyStatus
from brflow.knowledge.p2_serialization import parse_markdown
from tests.unit.delivery_samples import fictional_bundle

READY = "ready"


@pytest.fixture()
def env(settings):
    from brflow.storage.db import make_engine
    from brflow.storage.repo import Store
    from brflow.storage.schema import upgrade_to_head

    settings.data_root.mkdir(parents=True, exist_ok=True)
    engine = make_engine(settings.db_url)
    upgrade_to_head(engine)
    return Store(engine, settings), engine, settings


def _disposition() -> CheckDisposition:
    return CheckDisposition(
        disposition_id="disp_export_001", subject_type="asset", subject_id="image_01",
        status=ConsistencyStatus.SOURCE_CONFLICT, action="keep_with_note",
        note="人工选择带警示保留（处置与正式批准分开）", decided_by="reviewer-demo-1",
        decided_at="2026-11-02T09:00:00+08:00",
        basis_hashes={"asset:image_01": "a" * 64},
    )


def test_markdown_export_ready_and_content_roundtrips(env):
    from brflow.export.knowledge_markdown import MD_EXPORT_FILENAME, write_knowledge_markdown

    store, engine, settings = env
    bundle = fictional_bundle()
    snap = write_knowledge_markdown(store, engine, bundle, operator="C",
                                    task_id=bundle.task_id, dispositions=[_disposition()])
    assert snap["kind"] == "knowledge_markdown"
    assert snap["artifact_status"] == READY
    f = settings.exports_dir / snap["artifact_root"] / MD_EXPORT_FILENAME
    assert f.is_file()
    payload = parse_markdown(f.read_text(encoding="utf-8"))
    assert payload["bundle"]["business_sha256"] == bundle.business_sha256
    assert len(payload["dispositions"]) == 1


def test_markdown_export_bytes_stable_and_history_preserved(env):
    from brflow.export.knowledge_markdown import MD_EXPORT_FILENAME, write_knowledge_markdown

    store, engine, settings = env
    bundle = fictional_bundle()
    snap1 = write_knowledge_markdown(store, engine, bundle, operator="C")
    snap2 = write_knowledge_markdown(store, engine, bundle, operator="C")
    assert snap1["id"] != snap2["id"]  # 独立子目录，不覆盖历史导出物
    f1 = settings.exports_dir / snap1["artifact_root"] / MD_EXPORT_FILENAME
    f2 = settings.exports_dir / snap2["artifact_root"] / MD_EXPORT_FILENAME
    assert f1.read_bytes() == f2.read_bytes()  # 同 bundle 字节稳定
    assert snap1["artifact_status"] == READY and snap2["artifact_status"] == READY


def test_markdown_export_rejects_unsafe_disposition_before_any_row(env):
    from brflow.export.knowledge_markdown import write_knowledge_markdown

    store, engine, settings = env
    bundle = fictional_bundle()
    bad = CheckDisposition(
        disposition_id="disp_bad_001", subject_type="asset", subject_id="image_01",
        status=ConsistencyStatus.SOURCE_CONFLICT, action="keep_with_note",
        note="依据 C:\\brflow-demo\\assets\\image_01.png（本机绝对路径）",
        decided_by="reviewer-demo-1", decided_at="2026-11-02T09:00:00+08:00",
    )
    with pytest.raises(ContractError, match="绝对路径"):
        write_knowledge_markdown(store, engine, bundle, operator="C",
                                 dispositions=[bad])
    assert store.snapshots_for_task(bundle.task_id, "knowledge_markdown") == []


def test_markdown_export_crash_recovery_never_fakes_ready(env):
    from brflow.export.knowledge_markdown import MD_EXPORT_FILENAME, write_knowledge_markdown

    store, engine, settings = env
    bundle = fictional_bundle()
    with pytest.raises(RuntimeError):
        write_knowledge_markdown(store, engine, bundle, operator="C",
                                 crash_after="write")
    # write 阶段崩溃：只有临时文件 → 保留 preparing 等待重试，不补 ready
    recoverable = recover_pending(store, settings.exports_dir)
    snaps = store.snapshots_for_task(bundle.task_id, "knowledge_markdown")
    assert len(snaps) == 1 and snaps[0]["artifact_status"] == "preparing"
    assert recoverable == [snaps[0]["id"]]
    # 落盘完整后恢复：hash 一致才补 ready
    final = settings.exports_dir / snaps[0]["artifact_root"] / MD_EXPORT_FILENAME
    from brflow.knowledge.p2_serialization import serialize_markdown

    final.write_bytes(serialize_markdown(bundle).encode("utf-8"))
    assert recover_pending(store, settings.exports_dir) == []
    assert store.get_snapshot(snaps[0]["id"])["artifact_status"] == READY
