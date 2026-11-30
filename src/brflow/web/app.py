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
            host_header = headers.get(b"host", b"").decode("latin-1")
            host = _host_name(host_header)
            if host not in _LOOPBACK_HOSTS:
                response = JSONResponse(
                    {"detail": "仅允许本机回环访问：工作台不对外网开放（Host 校验失败）"},
                    status_code=403)
                await response(scope, receive, send)
                return
            origin = headers.get(b"origin")
            if origin and not _origin_matches_site(
                    scope.get("scheme") or "http", host_header,
                    origin.decode("latin-1")):
                response = JSONResponse(
                    {"detail": "跨来源请求被拒绝（Origin 与站点不同源）"},
                    status_code=403)
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


def _origin_key(scheme: str, hostname: str, port: int | None) -> tuple[str, str, int]:
    """规范化同源三元组（协议, 主机, 有效端口）：缺省端口按协议补全
    （http=80 / https=443），主机小写。"""
    if port is None:
        port = 443 if scheme.lower() == "https" else 80
    return (scheme.lower(), (hostname or "").strip("[]").lower(), port)


def _origin_matches_site(request_scheme: str, host_header: str,
                         origin_value: str) -> bool:
    """同源判定（OBS-M-021）：按规范化协议、主机、有效端口与请求站点比较——
    只比较主机名会放行同主机不同端口/不同协议的跨来源请求。
    OBS-M-021 补充（M 2026-11-05）：非数字端口、越界端口、损坏 IPv6 等
    不可解析 Origin/Host（urlsplit/.port 抛 ValueError）一律默认拒绝，
    不以 500 冒充访问控制。"""
    try:
        site = urlsplit(f"{request_scheme}://{host_header}")
        site_key = _origin_key(request_scheme, site.hostname, site.port)
        origin = urlsplit(origin_value)
        if not origin.scheme or not origin.hostname:
            return False  # 无法解析为绝对 URL 的 Origin（含 "null"）默认拒绝
        origin_port = origin.port
    except ValueError:
        return False  # 不可解析（坏端口/越界/坏 IPv6）默认拒绝
    return _origin_key(origin.scheme, origin.hostname, origin_port) == site_key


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
    from .p2_checks_routes import router as p2_checks_router

    app.include_router(router)
    # OBS-M-022 挂载闸门解除（2026-11-05）：B 四轮交付收口（§5d 定位补强 +
    # §5e 同字节复用 + §5f 跨文档归并缺口），B 范围 69/69、M 侧哈希与冻结
    # 契约核对一致、M 复核通过后挂载对照检查路由（GET checks / POST
    # disposition / GET review / POST review-run）。
    app.include_router(p2_checks_router)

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
