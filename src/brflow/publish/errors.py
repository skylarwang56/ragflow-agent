"""发布域错误（会话C所有）。"""
from __future__ import annotations

from brflow.errors import ContractError


class PublishError(ContractError):
    """受控发布错误基类。"""


class PublishLockError(PublishError):
    """批次被其他进程持有（跨进程互斥），不重复执行。"""


class PublishPayloadError(PublishError):
    """主题 chunk 载荷组装失败（如图片未核验——禁止降级为纯文字）。"""
