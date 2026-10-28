"""sdk_http 契约测试（计划 Task 19 / 案例 K）：进程内 handler、formal 空集、
身份校验、零副作用、重试一致、契约样例自校验。

环境复用 test_query_service 的 env/_import 模式：真实跑通 demo_conflicts 任务并
批准受限步骤 S5（blinded_sim），为"formal 空集不泄漏受限内容"提供可断言对象。

与计划测试代码的偏离（以落地代码为准，均已在实现记录注明）：
- 计划第 3 用例预期 carol 查询受限步骤 raise PermissionDeniedError；落地 Task 16
  的 formal 曾在任何对象读取之前短路返回空集，且契约层明确不做自然语言意图解析
  （计划自身声明"固定测试指令，非自然语言理解"），无法从 message="受限步骤"
  定位目标资源 → 改为断言：carol 同样得到 formal 空集，且响应不含受限步骤
  ID/标题。P1 PR-4 起 formal 为按对象资源级过滤视图（不可见已发布内容 →
  空集+计数）：契约占位空串目标无已发布版本，仍解析为空集形态，断言不变。
  按资源 ACL：preview 由案例 G 的查询服务测试钉住；formal 过滤由
  tests/unit/test_query_service.py 用例 5b 钉住。
- mallory 用例：UnknownIdentityError 实际由 registry.actor("mallory") 在参数构造
  处抛出（auth T6 默认拒绝），handle_invoke 收到的 actor 恒为已解析身份。
- MockTransport：依赖白名单无 httpx/respx（也不新增网络依赖）→ 自造 stdlib
  FakeEvalTransport 支架，直接测适配器函数层（进程内映射 受信头/请求体 →
  handle_invoke），不引入任何网络栈；错误状态码为支架示意映射，非中台契约。
- 计划占位的 usage 测试：按计划注记落地为真实断言——契约路径不产生 adapter_calls
  记录（行数为 0、list_adapter_calls 为空）；P1 替换为真实调用记录断言。
"""
import json
import re
from pathlib import Path

import pytest
import sqlalchemy as sa

from brflow.adapters.simulated.adapters import SimulatedPublisher
from brflow.auth.service import load_identities
from brflow.contracts.handler import InvokeRequest, handle_invoke
from brflow.errors import BrflowError, ContractError, UnknownIdentityError
from brflow.review.service import approve
from brflow.storage import ids
from brflow.storage.db import make_engine
from brflow.storage.repo import Store
from brflow.storage.schema import upgrade_to_head
from brflow.models.enums import TaskStatus
from brflow.models.tasks import BuildTask
from brflow.pipeline.runner import run_task

ROOT = Path(__file__).resolve().parents[2]
EXAMPLES = ROOT / "examples"

RUN_ID_RE = r"run_[0-9a-f]{12}"
FIXED_INSTRUCTION = "查询 S2 步骤（固定测试指令，非自然语言理解）"


@pytest.fixture()
def env(settings, tmp_path):
    settings.data_root.mkdir(parents=True, exist_ok=True)  # 前序约定：测试建库先 mkdir data_root
    engine = make_engine(f"sqlite:///{settings.data_root / 'contract.sqlite3'}")
    upgrade_to_head(engine)
    store = Store(engine, settings)
    seed = tmp_path / "identities.json"
    seed.write_text((ROOT / "config" / "identities.example.json").read_text(encoding="utf-8"),
                    encoding="utf-8")
    registry = load_identities(seed)
    return store, engine, registry


def _import(store, payload_path: Path, assets_dir: Path) -> str:
    import hashlib

    from brflow.models.assets import Asset
    from brflow.models.documents import ImportedDocument
    from brflow.models.enums import AssetOrigin

    payload = json.loads(payload_path.read_text(encoding="utf-8"))
    doc_id = ids.new_doc_id()
    raw = payload_path.read_bytes()
    doc = ImportedDocument(doc_id=doc_id, filename=payload["document"]["filename"],
                           format=payload["document"]["format"], parse_payload=payload,
                           payload_sha256=hashlib.sha256(raw).hexdigest(), simulated=True)
    store.insert_document(doc)
    for img in payload["images"]:
        svg = assets_dir / img["asset_ref"]
        data = svg.read_bytes()
        store.insert_asset(Asset(asset_id="ast_" + img["asset_ref"].replace(".svg", "").replace("-", "_"),
                                 rel_path=str(svg), sha256=hashlib.sha256(data).hexdigest(),
                                 byte_size=len(data), origin=AssetOrigin.SIMULATED,
                                 access_labels=img.get("access_labels", ["general"])))
    return doc_id


def _run_to_pending(store, engine, registry, example: str, payload_name: str):
    doc_id = _import(store, EXAMPLES / example / payload_name, EXAMPLES / example / "assets")
    task_id = ids.new_task_id()
    store.create_task(BuildTask(task_id=task_id, status=TaskStatus.NEW,
                                created_by="alice", document_ids=[doc_id]))
    run_task(store, engine, task_id, registry.actor("alice"))
    return store.get_task(task_id)


def _one(store, task, title: str):
    matches = [store.get_object(oid, ver)
               for oid, ver in task.scope["object_versions"].items()]
    matches = [o for o in matches if o.title == title]
    assert len(matches) == 1, (title, len(matches))
    return matches[0]


@pytest.fixture()
def env_contract_world(env):
    """案例 K 世界：demo_conflicts 跑到 pending，受限步骤 S5（blinded_sim）单独批准——
    库内存在"已批准但受限"内容，用于断言 formal 空集对其零泄漏。"""
    store, engine, registry = env
    task = _run_to_pending(store, engine, registry, "demo_conflicts",
                           "parse_result_blinding.json")
    s5 = _one(store, task, "执行揭盲操作（虚构）")
    # 阻断 finding 只挡任务级推进，不挡对象批准（与查询服务测试同口径）
    approve(store, engine, registry.actor("bob"), s5.object_id, 1)
    return store, engine, registry, task, s5


def _table_counts(engine) -> dict:
    """测试 helper：metadata 全部业务表逐表 COUNT(*)（计划要求 13 张表）。"""
    from brflow.storage.tables import metadata

    with engine.connect() as conn:
        return {name: conn.execute(sa.text(f"SELECT COUNT(*) FROM [{name}]")).scalar()
                for name in metadata.tables}


# ---- 案例 K：sdk 场景走 formal → 恒空集 + 中文原因，如实呈现 ----

def test_contract_official_flow_empty_with_reason(env_contract_world):
    store, engine, registry, task, s5 = env_contract_world
    resp = handle_invoke(store, InvokeRequest(
        message=FIXED_INSTRUCTION, thread_id="th1", user_id="bob"),
        actor=registry.actor("bob"))
    assert resp.type == "ai"
    assert re.fullmatch(RUN_ID_RE, resp.run_id)
    payload = json.loads(resp.content)
    assert payload["formal"] is True and payload["results"] == []
    assert payload["complete"] is False and "无发布" in payload["reason"]
    # 不伪造证据：content 中不出现 anchors/tool_calls/cot 等证据字段
    assert not ({"anchors", "tool_calls", "cot"} & payload.keys())
    # formal 空集不因问题不同而变化：受限措辞同样零泄漏
    assert s5.object_id not in resp.content and "执行揭盲操作" not in resp.content


# ---- 零副作用：13 张表逐表计数不变、不调 Publisher ----

def test_contract_zero_side_effects_and_no_publisher(env_contract_world, monkeypatch):
    store, engine, registry, task, s5 = env_contract_world
    before = _table_counts(engine)
    called = []
    monkeypatch.setattr(SimulatedPublisher, "publish",
                        lambda self, package: called.append(1))
    handle_invoke(store, InvokeRequest(message="x", thread_id="t", user_id="bob"),
                  actor=registry.actor("bob"))
    assert _table_counts(engine) == before
    assert called == []


# ---- 身份：受信 actor 与请求 user_id 一致性、未配置身份、受限内容零泄漏 ----

def test_contract_identity_checks(env_contract_world):
    store, engine, registry, task, s5 = env_contract_world
    with pytest.raises(ContractError, match="身份不匹配"):
        handle_invoke(store, InvokeRequest(message="x", thread_id="t", user_id="alice"),
                      actor=registry.actor("bob"))
    # mallory 未配置身份：身份解析即拒（发生在 registry.actor()，先于 handle_invoke）
    with pytest.raises(UnknownIdentityError, match="未配置身份"):
        handle_invoke(store, InvokeRequest(message="x", thread_id="t", user_id="mallory"),
                      actor=registry.actor("mallory"))
    # formal 按对象过滤（P1 PR-4）：占位空串目标无已发布版本 → 空集+原因；
    # 契约层保证受限内容零泄漏（preview ACL 见案例 G，formal 过滤见用例 5b）
    resp = handle_invoke(store, InvokeRequest(message="受限步骤", thread_id="t", user_id="carol"),
                         actor=registry.actor("carol"))
    payload = json.loads(resp.content)
    assert payload["formal"] is True and payload["results"] == []
    assert s5.object_id not in resp.content and "执行揭盲操作" not in resp.content


# ---- 重试/线程幂等：同 thread_id 重复提问 → 业务内容一致、run_id 每次新生成 ----

def test_retry_consistent_business_content(env_contract_world):
    store, engine, registry, task, s5 = env_contract_world
    r1 = handle_invoke(store, InvokeRequest(message="q", thread_id="th-case-k", user_id="bob"),
                       actor=registry.actor("bob"))
    r2 = handle_invoke(store, InvokeRequest(message="q", thread_id="th-case-k", user_id="bob"),
                       actor=registry.actor("bob"))
    assert json.loads(r1.content) == json.loads(r2.content)  # 业务内容一致
    assert r1.run_id != r2.run_id                            # 调用元数据允许变化


# ---- 计划占位测试落地：契约路径不产生调用记录（P1 替换为真实调用记录断言） ----

def test_usage_not_inherited_across_calls(env_contract_world):
    store, engine, registry, task, s5 = env_contract_world
    # world 构造（run_task）已合法写入 adapter_calls → 断言"契约路径零新增"（差量），
    # 而非全表绝对零；list_adapter_calls("any") 恒空（无该 task 的调用记录）
    before = _table_counts(engine)
    for _ in range(2):
        handle_invoke(store, InvokeRequest(message="q", thread_id="t", user_id="bob"),
                      actor=registry.actor("bob"))
    assert store.list_adapter_calls("any") == []
    assert _table_counts(engine) == before


# ---- MockTransport 支架（stdlib 自造，无 httpx/respx）：受信头/请求体 → handler 映射 ----

class FakeEvalTransport:
    """进程内支架：模拟 HTTP 层把 头/体 映射到 handle_invoke（无网络、无新依赖）。

    契约要点：身份只取自受信头 x-user-id（经 load_identities 解析），body.user_id
    仅作一致性校验；Bearer 凭据 P0 只查存在性（真实校验属网关/服务端，P3）。
    错误状态码为支架示意映射，非中台契约；P0 契约函数层以抛 BrflowError 子类为准。
    """

    def __init__(self, store, registry):
        self._store = store
        self._registry = registry

    def invoke(self, headers: dict, body: dict) -> tuple[int, dict]:
        if not str(headers.get("Authorization", "")).startswith("Bearer "):
            return 401, {"type": "error", "content": "缺少 Bearer 凭据（凭据校验属网关/服务端）"}
        try:
            actor = self._registry.actor(headers.get("x-user-id", ""))
            resp = handle_invoke(self._store, InvokeRequest(**body), actor)
        except BrflowError as e:  # UnknownIdentity/Contract/Permission → 示意 403
            return 403, {"type": "error", "content": str(e)}
        return 200, {"type": resp.type, "content": resp.content, "run_id": resp.run_id}


def test_transport_maps_trusted_header_and_body(env_contract_world):
    store, engine, registry, task, s5 = env_contract_world
    tp = FakeEvalTransport(store, registry)
    status, body = tp.invoke(
        {"Authorization": "Bearer demo-token", "x-user-id": "bob", "x-language": "zh-CN"},
        {"message": FIXED_INSTRUCTION, "thread_id": "th1", "user_id": "bob"})
    assert status == 200 and body["type"] == "ai"
    payload = json.loads(body["content"])
    assert payload["formal"] is True and payload["results"] == []
    assert re.fullmatch(RUN_ID_RE, body["run_id"])


def test_transport_rejects_mismatch_unknown_and_missing_credentials(env_contract_world):
    store, engine, registry, task, s5 = env_contract_world
    tp = FakeEvalTransport(store, registry)
    # 受信头身份 ≠ body.user_id → 身份不匹配（服务端不得仅信任 body 声明）
    status, body = tp.invoke(
        {"Authorization": "Bearer demo-token", "x-user-id": "bob"},
        {"message": "x", "thread_id": "t", "user_id": "alice"})
    assert status == 403 and "身份不匹配" in body["content"]
    # 未配置身份（受信头给出 mallory）→ 默认拒绝
    status, body = tp.invoke(
        {"Authorization": "Bearer demo-token", "x-user-id": "mallory"},
        {"message": "x", "thread_id": "t", "user_id": "mallory"})
    assert status == 403 and "未配置身份" in body["content"]
    # 缺少 Bearer 凭据 → 示意 401（凭据校验属网关/服务端）
    status, body = tp.invoke(
        {"x-user-id": "bob"},
        {"message": "x", "thread_id": "t", "user_id": "bob"})
    assert status == 401 and body["type"] == "error"
    # 支架全路径零写入
    before = _table_counts(engine)
    tp.invoke({"Authorization": "Bearer demo-token", "x-user-id": "bob"},
              {"message": "x", "thread_id": "t", "user_id": "bob"})
    assert _table_counts(engine) == before


# ---- 契约样例（examples/eval/）与落地 handler 行为自校验 ----

def test_contract_sample_matches_live_handler(env_contract_world):
    store, engine, registry, task, s5 = env_contract_world
    sample_path = EXAMPLES / "eval" / "sdk_http_contract_sample.json"
    sample = json.loads(sample_path.read_text(encoding="utf-8"))
    assert sample["simulated"] is True
    tp = FakeEvalTransport(store, registry)
    for pair in sample["pairs"]:
        status, body = tp.invoke(pair["request"]["headers"], pair["request"]["body"])
        expected = pair["response"]
        assert status == expected["status"], pair["name"]
        expected_body = expected["body"]
        assert body["type"] == expected_body["type"], pair["name"]
        if "content" in expected_body:  # 成功对：content 解析后逐键相等
            assert json.loads(body["content"]) == json.loads(expected_body["content"])
        if "content_contains" in expected_body:  # 错误对：错误信息含关键字
            assert expected_body["content_contains"] in body["content"]
        if "run_id_pattern" in expected_body:
            assert re.fullmatch(expected_body["run_id_pattern"], body["run_id"])
