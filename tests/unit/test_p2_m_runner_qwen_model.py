"""OBS-M-007：真实 QwenText + MockTransport 的 runner 批次组合——模型身份留痕一致。

关闭条件（monitor OBS-M-007）：批次清单 ``model_identifier``、AdapterCall 记录
与实际请求 ``body["model"]`` 三处一致，均等于 ``settings.qwen_text_model``；
runner 不得用 Fake 专属字段（``model_identifier``）替代真实适配器接口（``model``）。

全程虚构 DOCX + MockTransport，无真实网络、无真实密钥；视觉链路保持模拟。
"""
from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from pydantic import SecretStr

from brflow.adapters.qwen import QwenClient, QwenText
from brflow.auth.service import load_identities
from brflow.models.enums import TaskStatus
from brflow.models.tasks import BuildTask
from brflow.pipeline.ingest import register_document
from brflow.pipeline.runner import run_task
from brflow.storage.db import make_engine
from brflow.storage.repo import Store
from brflow.storage.schema import upgrade_to_head
from tests.unit.test_delivery_a_parser import build_delivery_a_manual

_IDENTITIES = Path(__file__).resolve().parents[2] / "config" / "identities.example.json"
_MODEL = "qwen3.8-max-0902-fixture"


def test_runner_records_real_qwen_model_identity(settings, tmp_path):
    settings.data_root.mkdir(parents=True, exist_ok=True)
    engine = make_engine(f"sqlite:///{settings.data_root / 'm007_model.sqlite3'}")
    upgrade_to_head(engine)
    store = Store(engine, settings)
    settings.qwen_max_input_chars = 5000
    settings.longtext_target_chars = 2500
    settings.qwen_text_model = _MODEL
    settings.qwen_api_key = SecretStr("fictional-key-for-tests")

    docx_path = tmp_path / "m007.docx"
    build_delivery_a_manual(docx_path)
    doc_id = register_document(store, settings, docx_path, fictional=True)
    task_id = "task_m007_model_identity"
    store.create_task(BuildTask(task_id=task_id, status=TaskStatus.NEW,
                                created_by="bob", document_ids=[doc_id]))

    requests: list[dict] = []

    def handler(request):
        body = json.loads(request.content)
        requests.append(body)
        content = json.loads(body["messages"][1]["content"])
        keys = [e["key"] for e in content["source_evidence"]]
        images = [i["asset_ref"] for i in content.get("images", [])]
        result = {"objects": [{
            "key": f"s_{content['batch']['batch_id'][-4:]}",
            "otype": "step", "title": "（虚构）步骤",
            "body": "（虚构）批次正文。", "source_keys": keys,
            "image_refs": images, "relations": []}]}
        return httpx.Response(200, json={"choices": [{"finish_reason": "stop",
            "message": {"content": json.dumps(result),
                        "reasoning_content": "DO NOT STORE"}}],
            "usage": {"prompt_tokens": 9, "completion_tokens": 4, "total_tokens": 13}})

    text = QwenText(QwenClient(settings, transport=httpx.MockTransport(handler),
                               sleep=lambda _: None), settings)
    bob = load_identities(_IDENTITIES).actor("bob")
    task = run_task(store, engine, task_id, bob, adapters={"text": text})
    assert task.status == TaskStatus.PENDING_REVIEW, \
        "真实 QwenText 批次链路必须完成任务（严格校验全部通过）"
    assert requests, "前提：批次路径确实调用了真实适配器"

    # 三处模型身份一致：清单条目 / 实际请求 / AdapterCall 记录
    manifest = store.get_task(task_id).stage_results[f"text:{doc_id}:batches"]
    assert manifest["model_identifier"] == _MODEL, \
        "批次清单 model_identifier 必须来自真实适配器的 model 属性"
    assert all(r["model"] == _MODEL for r in requests), \
        f"实际请求 model 必须等于 settings.qwen_text_model：{sorted({r['model'] for r in requests})}"

    entries = {b["batch_id"]: b for b in manifest["batches"]}
    calls = [c for c in store.list_adapter_calls(task_id) if c.stage == "text"]
    assert calls and len(calls) == len(entries), "每批恰好一条调用记录"
    for c in calls:
        bid = c.checkpoint_item_key.rsplit(":", 1)[-1]
        assert bid in entries
        assert c.model_identifier == _MODEL, \
            f"AdapterCall 模型身份不得记成 unspecified：{bid}"
        assert c.model_id_status == "known"
        assert c.usage.get("model") == _MODEL, \
            f"调用 usage.model 必须携带真实请求模型：{bid}"
        assert c.prompt_version == "p2-prompt-v1"
        assert c.input_fingerprint == entries[bid]["input_sha256"]
    assert "DO NOT STORE" not in json.dumps(store.get_task(task_id).model_dump()), \
        "思维链与源文不得进入任何持久化记录"
