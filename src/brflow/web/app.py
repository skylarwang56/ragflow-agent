"""工作台应用工厂（W4）：回环/同源防护、错误映射、静态前端挂载。

安全（用户启动 Prompt §二：本机监听、DNS rebinding 防护）：
- Host 必须为回环名（127.0.0.1 / localhost / ::1），否则 403；
- Origin 存在时必须与 Host 同源（跨站写防护）；写操作身份恒为服务端受控配置，
  客户端身份声明一律忽略；
- 错误统一中文 JSON；未知异常 500 不泄漏栈信息（详情在服务日志）。
"""
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from urllib.parse import urlsplit

from .. import __version__
from ..errors import (AmbiguousVersionError, BlockedByFindingsError, BrflowError,
                      ExportInconsistentError, PermissionDeniedError,
                      StateTransitionError, UnknownIdentityError,
                      VersionNotApprovedError)
from .tasks import TaskAlreadyRunningError, TaskManager

_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


def _host_name(raw: str) -> str:
    """Host 头取主机名：剥端口（IPv6 形如 [::1]:8765）并归一。"""
    name = raw.rsplit(":", 1)[0] if raw else ""
    return name.strip("[]").lower()


class LoopbackGuardMiddleware:
    """纯 ASGI 中间件：Host 回环校验 + Origin 同源校验（全部路由统一生效）。"""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            headers = dict(scope.get("headers") or [])
            host = _host_name(
                headers.get(b"host", b"").decode("latin-1"))
            if host not in _LOOPBACK_HOSTS:
                response = JSONResponse(
                    {"detail": "仅允许本机回环访问：工作台不对外网开放（Host 校验失败）"},
                    status_code=403)
                await response(scope, receive, send)
                return
            origin = headers.get(b"origin")
            if origin:
                parts = urlsplit(origin.decode("latin-1"))
                origin_host = (parts.hostname or "").strip("[]").lower()
                if origin_host != host:
                    response = JSONResponse(
                        {"detail": "跨来源请求被拒绝（Origin 与站点不同源）"},
                        status_code=403)
                    await response(scope, receive, send)
                    return
        await self.app(scope, receive, send)


def _status_for(exc: BrflowError) -> int:
    if isinstance(exc, TaskAlreadyRunningError):
        return 409
    if isinstance(exc, (PermissionDeniedError, UnknownIdentityError)):
        return 403
    if isinstance(exc, (StateTransitionError, ExportInconsistentError,
                        VersionNotApprovedError, BlockedByFindingsError,
                        AmbiguousVersionError)):
        return 409
    return 400


def create_app(store, registry, settings, manager: TaskManager | None = None) -> FastAPI:
    app = FastAPI(title="Better Rag flow 工作台", version=__version__,
                  docs_url=None, redoc_url=None, openapi_url=None)
    app.state.store = store
    app.state.registry = registry
    app.state.settings = settings
    app.state.manager = manager or TaskManager(store, registry, settings)
    app.add_middleware(LoopbackGuardMiddleware)

    from .routes import router

    app.include_router(router)

    @app.exception_handler(BrflowError)
    async def _brflow_error_handler(_request: Request, exc: BrflowError):
        return JSONResponse({"detail": str(exc)}, status_code=_status_for(exc))

    @app.exception_handler(Exception)
    async def _unknown_error_handler(_request: Request, exc: Exception):
        return JSONResponse(
            {"detail": "服务器内部错误（详情见服务日志，不向前端泄漏堆栈）"},
            status_code=500)

    static_dir = Path(__file__).resolve().parent / "static"
    if static_dir.is_dir():
        from fastapi.staticfiles import StaticFiles

        app.mount("/static", StaticFiles(directory=static_dir), name="static")

        @app.get("/", include_in_schema=False)
        def index():
            return FileResponse(static_dir / "index.html")
    return app
