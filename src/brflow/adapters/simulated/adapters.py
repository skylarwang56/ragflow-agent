"""P0 模拟适配器：确定性透传 / preset 构造，不联网、不调用模型。"""
import secrets

from ...models.assets import VisionUnderstanding
from ...storage import ids


class SimulatedParser:
    name, version, simulated = "sim-parser", "0.1.0", True

    def parse(self, document) -> dict:
        # P1 决策 D2：载荷溯源（simulated 标记）按文档登记值透传，不再强制注入
        # True——真实 DOCX 导入登记 simulated=False，管线不得把真实资料标成模拟。
        payload = dict(document.parse_payload)
        payload["simulated"] = bool(getattr(document, "simulated", True))
        return payload


class SimulatedVision:
    name, version, simulated = "sim-vision", "0.1.0", True

    def understand(self, asset, context: dict, preset: dict) -> VisionUnderstanding:
        return VisionUnderstanding(
            und_id=ids.new_und_id(), asset_id=asset.asset_id, task_id=context.get("task_id", ""),
            source_locator=preset.get("source_locator", {}),
            context_ref={"section_id": preset.get("section_id")},
            description=preset.get("vision_description", ""),
            ocr_text=preset.get("ocr_text"),
            conflict_detected=bool(preset.get("conflict_with_context", False)),
            adapter=self.name, adapter_version=self.version)


class SimulatedText:
    name, version, simulated = "sim-text", "0.1.0", True

    def draft_objects(self, parsed: dict, understandings: list) -> list:
        return list(parsed.get("proposed_objects", []))


class SimulatedPublisher:
    name, version, simulated = "sim-publisher", "0.1.0", True

    def publish(self, package: dict) -> dict:
        return {"simulated": True, "receipt_id": "rcpt_" + secrets.token_hex(4),
                "note": "P0 模拟发布：不联网、不进入真实 published 状态"}
