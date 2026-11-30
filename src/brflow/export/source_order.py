"""整理文档来源排序（交付A；执行单 §7/§14.4——顺序不得依赖随机对象 ID）。

规则（确定性）：
1. 有用户保存的显式顺序（explicit_order）→ 完全遵循；顺序与对象集不一致
   （缺失/未知/重复）指名拒绝，不按残缺顺序产出文档；
2. 否则按来源定位升序：paragraph_index → heading_path → 标题（稳定排序）；
3. 对象缺少来源定位（旧数据/演示载荷）：归入 unordered 由调用方以可见方式
   提示"顺序不代表原文顺序"，本模块不静默编造位置，也不中断导出。

流程内部步骤顺序属流程关系（position），由导出主流程按关系渲染，不在本模块处理。
"""
from __future__ import annotations

from ..errors import ExportInconsistentError


def source_position(obj) -> tuple | None:
    """→ (paragraph_index, heading_path 元组, 标题)；无可用的段落定位 → None。"""
    for ref in getattr(obj, "source_refs", []) or []:
        locator = ref.locator if isinstance(ref.locator, dict) else {}
        index = locator.get("paragraph_index")
        if isinstance(index, bool) or not isinstance(index, int):
            continue
        heading_path = locator.get("heading_path")
        path_tuple = tuple(heading_path) if isinstance(heading_path, list) else ()
        return (index, path_tuple, obj.title)
    return None


def order_objects(objects, *, explicit_order=None) -> tuple[list, list[str]]:
    """确定性排序。返回 (ordered_objects, unordered_ids)。

    - explicit_order：用户保存的显式顺序（对象 ID 列表）。给定后必须是结果
      对象集的一个恰好覆盖（不多、不少、不重复），否则 ExportInconsistentError。
    - unordered_ids：无来源定位且未落入显式顺序的对象 ID（保持输入顺序），
      由调用方在产出物中如实提示。
    """
    ids = [o.object_id for o in objects]
    if explicit_order is not None:
        given = list(explicit_order)
        unknown = sorted(set(given) - set(ids))
        missing = sorted(set(ids) - set(given))
        duplicated = sorted({i for i in given if given.count(i) > 1})
        if unknown or missing or duplicated:
            raise ExportInconsistentError(
                "显式顺序与结果对象集不一致"
                f"（缺失={missing or '无'} 未知={unknown or '无'} 重复={duplicated or '无'}），"
                "拒绝按残缺的显式顺序导出")
        by_id = {o.object_id: o for o in objects}
        return [by_id[i] for i in given], []

    keyed: list[tuple[tuple, str, object]] = []
    unpositioned: list = []
    for obj in objects:
        position = source_position(obj)
        if position is None:
            unpositioned.append(obj)
        else:
            keyed.append((position, obj.object_id, obj))
    keyed.sort(key=lambda item: (item[0], item[1]))
    # 每个输入对象必须恰好出现在输出中一次：有定位者按来源序在前，
    # 无定位者保持输入顺序稳定排后（调用方以可见提示说明顺序不可靠）
    ordered = [item[2] for item in keyed] + list(unpositioned)
    return ordered, [o.object_id for o in unpositioned]
