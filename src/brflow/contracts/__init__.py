"""sdk_http 契约（计划 Task 19）：进程内 handler + 协议文档，不启 HTTP 服务。"""
from .handler import InvokeRequest, InvokeResponse, handle_invoke

__all__ = ["InvokeRequest", "InvokeResponse", "handle_invoke"]
