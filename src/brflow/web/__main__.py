"""`python -m brflow.web`：启动浏览器工作台（默认 http://127.0.0.1:8765）。

启动前检查（组合根纪律同 CLI）：库已 init 且迁移到 head（open_store）、
受控操作者已配置。启动**不接管**遗留 processing 任务——任务列表标注"中断"，
由用户显式点击继续。
"""
import sys

from ..bootstrap import open_store
from ..config import load_settings
from ..errors import BrflowError
from ..adapters.qwen import configured_adapters


def main() -> int:
    settings = load_settings()
    try:
        store, registry = open_store(settings)
        registry.actor(settings.web_actor)  # 受控操作者未配置 → 明确失败，不半启动
        configured_adapters(settings)  # Qwen 模式配置不完整时在启动阶段明确报错
    except BrflowError as exc:
        print(f"工作台启动失败：{exc}", file=sys.stderr)
        return 1
    import uvicorn

    from .app import create_app

    app = create_app(store, registry, settings)
    print(f"Better Rag flow 工作台已启动：http://{settings.web_host}:{settings.web_port}"
          "（按 Ctrl+C 停止）")
    uvicorn.run(app, host=settings.web_host, port=settings.web_port,
                log_level="warning")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
