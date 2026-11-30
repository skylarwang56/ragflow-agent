"""RAGFlow HTTP 适配层错误分类（会话C所有）。

分类原则（执行单 §9）：
- ``RagFlowTransportError``：网络/超时/5xx——写操作后可能"远端已生效"，必须对账，
  不得盲目重发；
- ``RagFlowApiError``：远端明确拒绝（业务 code 非 0 / 4xx）——可判定失败；
- ``RagFlowProtocolError``：响应形状/重定向等协议层异常。

所有错误消息经脱敏，不携带凭据。
"""
from __future__ import annotations

from brflow.errors import ContractError


class RagFlowError(ContractError):
    """RAGFlow 适配错误基类（消息已脱敏）。"""


class RagFlowTransportError(RagFlowError):
    """网络/超时/5xx：写后可能远端已生效——先对账，不盲目重发。"""


class RagFlowApiError(RagFlowError):
    """远端明确拒绝（业务错误码/4xx）。"""

    def __init__(self, message: str, *, status_code: int | None = None, api_code: object = None):
        super().__init__(message)
        self.status_code = status_code
        self.api_code = api_code


class RagFlowProtocolError(RagFlowError):
    """响应形状/重定向等协议层异常。"""
