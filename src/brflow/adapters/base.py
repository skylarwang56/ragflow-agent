"""适配器 Protocol 与调用记录/引用校验工具。

P0 仅提供 simulated（透传/preset 构造，不联网）与 fake（确定性输出 + 故障注入）实现；
P1 真实实现（真实解析、视觉模型、整理、发布、检索）在各适配器实现类中替换，
本文件 Protocol 签名即替换点，签名不变。
"""
import time
from typing import Protocol, runtime_checkable

from ..errors import ReferenceValidationError
from ..models.tasks import AdapterCall
from ..storage import ids


@runtime_checkable
class ParserAdapter(Protocol):
    name: str
    version: str
    simulated: bool

    def parse(self, document) -> dict: ...


@runtime_checkable
class VisionAdapter(Protocol):
    name: str
    version: str
    simulated: bool

    def understand(self, asset, context: dict, preset: dict): ...


@runtime_checkable
class TextAdapter(Protocol):
    name: str
    version: str
    simulated: bool

    def draft_objects(self, parsed: dict, understandings: list) -> list: ...


@runtime_checkable
class PublisherAdapter(Protocol):
    name: str
    version: str
    simulated: bool

    def publish(self, package: dict) -> dict: ...


@runtime_checkable
class RetrieverAdapter(Protocol):
    name: str
    version: str
    simulated: bool

    def search(self, query: str, scope: dict) -> list: ...


def record_call(store, task_id, stage, adapter, *, model=None, usage=None,
                duration_ms=0, attempts=1, status="ok", error=None,
                input_fingerprint="", checkpoint_item_key=None, prompt_version=None) -> AdapterCall:
    """新建一条适配器调用记录并独立小事务落库（观测数据，与业务结果分事务）。

    usage 规则：每次调用独立记录、不继承——usage 缺失记 {"status": "unknown"}；
    传入 model 视为模型调用 → model_id_status="known"，否则 "not_applicable"。
    未调用的适配器不产生记录（由调用方保证）。
    """
    call = AdapterCall(
        call_id=ids.new_call_id(), task_id=task_id, stage=stage,
        checkpoint_item_key=checkpoint_item_key, adapter=adapter.name,
        adapter_version=adapter.version,
        model_identifier=model, model_id_status="known" if model else "not_applicable",
        prompt_version=prompt_version, input_fingerprint=input_fingerprint,
        usage=usage if usage is not None else {"status": "unknown"},
        duration_ms=duration_ms, attempts=attempts, status=status, error=error)
    store.insert_adapter_call(call)
    return call


def timed(func, **kw):
    """执行 func 并记一条调用记录（计时）。

    成功 → 返回 (结果, AdapterCall)，status="ok"；
    异常 → 记录 status="error" + error 文本与耗时后原样 re-raise。
    偏离注明：计划代码 except 分支经 **kw 与显式 attempts= 双重传参，
    kw 含 attempts 时触发 TypeError（重复关键字）；修正为仅经 **kw 透传
    （缺省由 record_call 默认 1），保持"异常路径记录含 error 与耗时"。
    """
    t0 = time.perf_counter()
    def metadata():
        method = getattr(kw.get("adapter"), "call_metadata", None)
        return {**kw, **(method() if method else {}),
                "duration_ms": int((time.perf_counter() - t0) * 1000)}
    try:
        result = func()
        return result, record_call(**metadata())
    except Exception as exc:
        record_call(**{**metadata(), "status": "error", "error": str(exc)})
        raise


def validate_references(parsed: dict, *, existing_assets: set[str], existing_sections: set[str]) -> None:
    """校验解析结果引用的 asset_ref / section_id 存在；坏引用聚合进一条 ReferenceValidationError。

    偏离注明：计划代码带 `existing_assets and` 前置条件，existing_assets 为空集时
    任何 asset_ref 都跳过校验——与计划自带测试（空集 + ast_404 必须拒绝）矛盾，
    也违背"程序引用校验拒绝入库"的 Review Focus #4。修正为：出现 asset_ref 即须命中。
    """
    bad = []
    section_ids = {s["id"] for s in parsed.get("sections", [])} | existing_sections
    for img in parsed.get("images", []):
        if img.get("asset_ref") and img["asset_ref"] not in existing_assets:
            bad.append(img["asset_ref"])
        if img.get("section_id") and img["section_id"] not in section_ids:
            bad.append(img["section_id"])
    if bad:
        raise ReferenceValidationError("解析结果引用了不存在的对象: " + ", ".join(sorted(set(bad))))
