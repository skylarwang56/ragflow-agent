"""P2-A 预处理脚本：本地分块预览清单；不调用模型、不产出知识对象/用户文档。

约束（P2 计划 §4.2）：脚本与运行时**同一分块实现**（直接调用
``brflow.pipeline.longtext``）；单 JSON 输出；``--target-chars`` 默认 6000；
纯文本输入为明确传入的本地预览数据，权限标签显式标注 general 并在输出中
如实标记来源模式，不冒充解析器结果。
"""
import importlib.util
import json
from pathlib import Path

import pytest

from brflow.pipeline.longtext import (
    LongtextBudget,
    build_source_blocks,
    plan_batches,
)
from tests.unit.delivery_samples import fictional_p2_longtext_sections

_SCRIPT = (Path(__file__).resolve().parents[2] / "scripts"
           / "preprocess_longtext.py")
_spec = importlib.util.spec_from_file_location("preprocess_longtext", _SCRIPT)
script = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(script)


def _write_text(tmp_path, n_lines=120):
    lines = [f"（虚构演示·行{i:03d}）操作者核对演示数据后继续。" for i in range(n_lines)]
    path = tmp_path / "fictional_long.txt"
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def _coverage_of(plan):
    spans = sorted((r["start_block"], r["end_block"])
                   for b in plan["batches"] for r in b["ranges"])
    expected = 0
    for start, end in spans:
        assert start == expected, "清单级无漏块无重叠（冻结不变量）"
        expected = end + 1
    assert expected == plan["block_count"]


def test_text_input_plans_batches_with_runtime_same_implementation(tmp_path):
    path = _write_text(tmp_path)
    out = tmp_path / "plan.json"
    rc = script.main(["--text", str(path), "--target-chars", "2000",
                      "--output", str(out)])
    assert rc == 0
    plan = json.loads(out.read_text(encoding="utf-8"))
    assert plan["schema"] == "p2-preprocess-plan-v1"
    assert plan["source"]["mode"] == "text"
    assert plan["block_count"] > 0
    assert len(plan["batches"]) >= 2, "小目标字符数应产生多批（长文分批生效）"
    _coverage_of(plan)
    for batch in plan["batches"]:
        assert batch["input_sha256"] and len(batch["input_sha256"]) == 64
        assert batch["evidence_chars"] > 0

    # 与运行时同一实现：测试内直接调用管线，逐批 input_sha256 一致
    payload = script.text_payload(path, document_id=plan["document_id"])
    blocks = build_source_blocks(payload)
    budget = LongtextBudget(target_chars=2000)
    manifest = plan_batches(blocks, task_id=plan["batches"][0]["task_id"],
                            document_id=plan["document_id"],
                            model_identifier=plan["batches"][0]["model_identifier"],
                            budget=budget,
                            source_sha256=plan["source"]["sha256"])
    assert [b["input_sha256"] for b in plan["batches"]] == \
        [b.input_sha256 for b in manifest["batches"]], \
        "脚本与运行时必须产出同一分块与同一输入指纹"


def test_docx_input_parses_and_plans(tmp_path):
    from docx import Document

    sections = fictional_p2_longtext_sections(target_chars=3000)
    document = Document()
    document.add_heading("虚构长文演示（仅供测试）", level=1)
    for section in sections:
        document.add_heading(section["heading_path"][-1], level=2)
        for para in section["blocks"]:
            document.add_paragraph(para)
    path = tmp_path / "fictional_long.docx"
    document.save(str(path))

    out = tmp_path / "plan.json"
    rc = script.main(["--docx", str(path), "--target-chars", "2000",
                      "--output", str(out)])
    assert rc == 0
    plan = json.loads(out.read_text(encoding="utf-8"))
    assert plan["source"]["mode"] == "docx"
    assert plan["document_id"].startswith("docx_")
    assert plan["block_count"] > 0
    _coverage_of(plan)
    # 载荷保留边界警示与来源结构（如有），不因分块丢失
    assert "blocks" in plan and plan["blocks"][0]["block_id"] == "blk_00000"


def test_small_text_defaults_to_single_batch_target_6000(tmp_path):
    path = tmp_path / "short.txt"
    path.write_text("（虚构演示）短文一段。", encoding="utf-8")
    out = tmp_path / "plan.json"
    rc = script.main(["--text", str(path), "--output", str(out)])
    assert rc == 0
    plan = json.loads(out.read_text(encoding="utf-8"))
    assert len(plan["batches"]) == 1, "小文档单批（计划 §4.2）"
    assert plan["budget"]["target_chars"] == 6000, "默认目标字符数 6000"


def test_empty_text_rejected(tmp_path):
    path = tmp_path / "empty.txt"
    path.write_text("", encoding="utf-8")
    rc = script.main(["--text", str(path)])
    assert rc == 2


def test_docx_and_text_mutually_exclusive(tmp_path):
    path = _write_text(tmp_path)
    with pytest.raises(SystemExit) as exc:
        script.main(["--text", str(path), "--docx", str(path)])
    assert exc.value.code != 0


def test_stdout_output_when_no_output_path(tmp_path, capsys):
    path = _write_text(tmp_path, n_lines=10)
    rc = script.main(["--text", str(path)])
    assert rc == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["block_count"] == 10
