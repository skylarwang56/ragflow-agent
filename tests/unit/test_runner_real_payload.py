"""真实 DOCX 载荷全管线测试（W1）：导入 → task run → 草稿对象带类型化 locator。

对应计划批次 W1 Task 1.4；验证解析阶段透传真实载荷（simulated=False）且
管线其余阶段（模拟视觉/文本）不改形——批次 3 才替换真实模型。
"""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import docxkit  # noqa: E402

from brflow.cli import main  # noqa: E402
from brflow.models.enums import TaskStatus  # noqa: E402
from brflow.models.tasks import BuildTask  # noqa: E402
from brflow.pipeline.ingest import register_document  # noqa: E402
from brflow.pipeline.runner import run_task  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture()
def env(settings):
    from brflow.auth.service import load_identities
    from brflow.storage.db import make_engine
    from brflow.storage.repo import Store
    from brflow.storage.schema import upgrade_to_head

    settings.data_root.mkdir(parents=True, exist_ok=True)
    engine = make_engine(settings.db_url)
    upgrade_to_head(engine)
    store = Store(engine, settings)
    settings.identities_file.parent.mkdir(parents=True, exist_ok=True)
    seed = json.loads((ROOT / "config" / "identities.example.json").read_text(encoding="utf-8"))
    settings.identities_file.write_text(json.dumps(seed, ensure_ascii=False), encoding="utf-8")
    registry = load_identities(settings.identities_file)
    return store, engine, settings, registry


def test_real_docx_pipeline_produces_located_drafts(env, tmp_path):
    store, engine, settings, registry = env
    src = docxkit.build_manual(tmp_path / "manual.docx")
    doc_id = register_document(store, settings, src, fictional=True)
    store.create_task(BuildTask(task_id="t_real", status=TaskStatus.NEW,
                                created_by="alice", document_ids=[doc_id]))
    task = run_task(store, engine, "t_real", registry.actor("alice"))
    assert task.status == TaskStatus.PENDING_REVIEW
    assert task.scope["object_versions"], "真实载荷应产出草稿对象"
    located = 0
    for oid, ver in task.scope["object_versions"].items():
        obj = store.get_object(oid, ver)
        assert obj.source_refs, f"对象 {oid} 缺少来源引用"
        for ref in obj.source_refs:
            assert ref.locator.get("type") == "docx_paragraph"
            assert isinstance(ref.locator.get("paragraph_index"), int)
            assert ref.excerpt_hash
            located += 1
    assert located >= 7  # 2 流程 + 1 附录章节 + 5 步骤（含附录章节合并前）的来源
    # 流程关系随真实载荷建立
    procs = [oid for oid, ver in task.scope["object_versions"].items()
             if store.get_object(oid, ver).otype.value == "process"]
    assert len(procs) == 2
    steps_of_p1 = store.get_flow_relations(procs[0], task.scope["relations"][procs[0]])
    assert [r.position for r in steps_of_p1] == [1, 2, 3]
    # 真实文档不冒充模拟：文档登记 simulated=False，载荷透传保持 False
    assert store.get_document(doc_id).simulated is False


def test_cli_import_docx_requires_fictional_flag(env, tmp_path, capsys):
    store, _engine, settings, _registry = env
    src = docxkit.build_manual(tmp_path / "manual.docx")
    argv_base = ["import-docs", str(src), "--as-user", "alice"]
    assert main(argv_base) == 1
    assert "虚构" in capsys.readouterr().err
    assert main([*argv_base, "--fictional"]) == 0
    capsys.readouterr()
    assert store.list_assets(), "导入后应有资产登记"


def test_authorized_real_task_refuses_custom_adapter_before_processing(env, tmp_path):
    from brflow.errors import BrflowError

    store, engine, settings, registry = env
    settings.allow_real_local_test = True
    source = docxkit.build_manual(tmp_path / "authorized.docx")
    doc_id = register_document(store, settings, source, authorized_real=True)
    store.create_task(BuildTask(task_id="t_local_only", status=TaskStatus.NEW,
                                created_by="alice", document_ids=[doc_id]))

    class ExternalVision:
        def understand(self, *args):
            pytest.fail("真实资料不应传入自定义或外部适配器")

    with pytest.raises(BrflowError, match="本机"):
        run_task(store, engine, "t_local_only", registry.actor("alice"),
                 adapters={"vision": ExternalVision()})
    assert store.get_task("t_local_only").status == TaskStatus.NEW
    assert store.list_adapter_calls("t_local_only") == []


def test_multi_document_task_keeps_each_documents_picture(env, tmp_path):
    from docx import Document
    from PIL import Image

    store, engine, settings, registry = env
    docs = []
    for color in ("red", "blue"):
        image = tmp_path / f"{color}.png"
        Image.new("RGB", (20, 20), color).save(image)
        source = tmp_path / f"{color}.docx"
        word = Document()
        word.add_heading(f"Fictional {color}", level=1)
        word.add_paragraph(f"步骤1：Fictional {color}").add_run().add_picture(str(image))
        word.save(source)
        docs.append(register_document(store, settings, source, fictional=True))
    store.create_task(BuildTask(task_id="t_multi_pics", status=TaskStatus.NEW,
                                created_by="alice", document_ids=docs))
    task = run_task(store, engine, "t_multi_pics", registry.actor("alice"))
    assert task.status == TaskStatus.PENDING_REVIEW
    expected = {did: store.get_document(did).parse_payload["asset_bindings"]["img_01.png"]
                for did in docs}
    seen = set()
    for oid, version in task.scope["object_versions"].items():
        obj = store.get_object(oid, version)
        if obj.image_refs:
            did = obj.source_refs[0].document_id
            assert obj.image_refs == [expected[did]]
            seen.add(did)
    assert seen == set(docs)
