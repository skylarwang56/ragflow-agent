import json
from pathlib import Path

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"


def test_demo_payload_structure():
    p = EXAMPLES / "demo" / "parse_result_manual.json"
    payload = json.loads(p.read_text(encoding="utf-8"))
    assert payload["simulated"] is True
    keys = {o["key"] for o in payload["proposed_objects"]}
    assert {"S1", "S2", "S3", "S4", "P1", "P2"} <= keys
    p2 = next(o for o in payload["proposed_objects"] if o["key"] == "P2")
    positions = [r["position"] for r in p2["relations"]]
    step_keys = [r["step_key"] for r in p2["relations"]]
    assert step_keys == ["S2", "S4", "S2"]  # 同一步骤出现两次（案例 C）
    assert positions == [1, 2, 3]
    for o in payload["proposed_objects"]:
        assert o["access_labels"] == ["general"]  # 默认拒绝下显式标注


def test_conflicts_payload_covers_cases():
    p = EXAMPLES / "demo_conflicts" / "parse_result_blinding.json"
    payload = json.loads(p.read_text(encoding="utf-8"))
    images = {i["asset_ref"]: i for i in payload["images"]}
    assert images["btn_add_subject.svg"]["conflict_with_context"] is True      # A
    assert images["unknown_context.svg"]["section_id"] is None                  # E
    draft_titles = [o["title"] for o in payload["proposed_objects"] if o["otype"] == "step"]
    assert sum("系统备份" in t for t in draft_titles) == 2                      # D
    blinded = [o for o in payload["proposed_objects"] if "blinded_sim" in o.get("access_labels", [])]
    assert blinded, "必须存在受限标签步骤（G）"


def test_identities_seed():
    p = Path(__file__).resolve().parents[2] / "config" / "identities.example.json"
    data = json.loads(p.read_text(encoding="utf-8"))
    ids_ = {u["user_id"] for u in data["users"]}
    assert ids_ == {"alice", "bob", "carol"}  # mallory 不存在 → 未配置身份
    carol = next(u for u in data["users"] if u["user_id"] == "carol")
    assert carol["allowed_labels"] == ["general"]


def test_svgs_carry_simulated_mark():
    for svg in (EXAMPLES / "demo" / "assets").glob("*.svg"):
        assert "SIMULATED" in svg.read_text(encoding="utf-8")
