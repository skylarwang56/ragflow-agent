"""测试用 fake 适配器：确定性输出 + 构造参数注入故障（fail_on / fail_after）。"""
from ...models.assets import VisionUnderstanding
from ...storage import ids


class FakeParser:
    name, version, simulated = "fake-parser", "0.1.0", True

    def __init__(self, payload: dict | None = None, fail_on: str | None = None):
        self.payload = payload or {}
        self.fail_on = fail_on

    def parse(self, document) -> dict:
        if self.fail_on == "parse":
            raise RuntimeError("注入故障：parse 失败")
        return self.payload


class FakeVision:
    name, version, simulated = "fake-vision", "0.1.0", True

    def __init__(self, results: list | None = None, fail_after: int | None = None):
        self.results = list(results or [])
        self.fail_after = fail_after
        self.calls = 0

    def understand(self, asset, context: dict, preset: dict):
        self.calls += 1
        if self.fail_after is not None and self.calls > self.fail_after:
            raise RuntimeError("注入故障：vision 次数超限")
        return self.results.pop(0) if self.results else _empty_understanding(asset, context)


def _empty_understanding(asset, context):
    # 计划测试以 understand(None, {}, {}) 调用（asset=None），故此处用 getattr 容忍缺参。
    return VisionUnderstanding(und_id=ids.new_und_id(), asset_id=getattr(asset, "asset_id", ""),
                               task_id=context.get("task_id", ""), description="（fake 空描述）",
                               adapter="fake-vision", adapter_version="0.1.0")
