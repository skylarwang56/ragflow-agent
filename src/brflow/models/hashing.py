def object_content_payload(v, asset_hashes: dict[str, str], relation_snapshot: list[dict] | None = None) -> dict:
    """内容白名单：排除 review_state/时间戳/创建者；图片引用落为资产哈希。"""
    payload = {
        "otype": v.otype.value,
        "title": v.title,
        "body": v.body,
        "applicability": v.applicability,
        "source_refs": [s.model_dump() for s in v.source_refs],
        "image_assets": [{"asset_id": a, "sha256": asset_hashes.get(a, "MISSING")} for a in v.image_refs],
        "revision_of": v.revision_of,
    }
    if relation_snapshot is not None:
        payload["relation_snapshot"] = relation_snapshot
    return payload
