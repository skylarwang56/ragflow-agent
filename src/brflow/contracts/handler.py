"""sdk_http 契约进程内 handler（计划 Task 19）。

形态：``handle_invoke(store, request, actor) -> InvokeResponse``——进程内函数，
**不启 HTTP 服务**（服务端实现属 P3，且必须强制 formal）。协议形态见同目录
``sdk_http.md`` 与 ``examples/eval/sdk_http_contract_sample.json``（本地样例，
由 tests/contract/test_contract_handler.py 对活代码自校验）。

语义（AGENTS.md §8.2、计划 Global Constraints）：
- 身份一致性：actor 必须来自调用方经 load_identities().actor() 的受信解析；
  actor.user_id != request.user_id → ContractError（身份不匹配）。未配置身份
  在解析处即拒（UnknownIdentityError，auth T6 默认拒绝）。
- 只走 formal 查询核心（mode="formal"）：formal 为按对象资源级过滤视图（P1
  钩子，query/service.py::_formal_object_view）——当前无发布通道，库内无
  PUBLISHED 行，实际仍空集 + 中文原因。content 为中文说明 JSON（含
  formal/complete/results/reason/note）。flow_id 占位空串无任何版本 → 空集
  形态；P2+ 意图解析落地后将以结构化目标调用查询核心。
- 零副作用：不写任何表、不调 Publisher、不产生 adapter_calls 记录——中台会对
  超时/429/部分 5xx 重试，只读契约保证重试安全（同问题业务内容一致、零写入；
  run_id 每次调用新生成，属调用元数据不属业务内容）。
- 不伪造证据：content 只含查询结果文本说明；不设 anchors/tool_calls/cot 字段
  （现中台接入器仅 content→answer、anchors 默认空，旁路证据留 raw_output）。
- store 参数：P1 起 formal 过滤读取对象版本与标签（只读——契约零副作用对全部
  读路径成立，同问题业务内容一致）；占位空串目标解析为空集，不触达任何对象。
- 错误以 BrflowError 子类抛出（计划测试以 pytest.raises 断言，故不在 P0 追求
  "错误进 content 不抛穿"）；HTTP 状态码映射属 P3 服务端工作。
"""
import json

from pydantic import BaseModel

from ..errors import ContractError
from ..models.actor import ActorContext
from ..query.service import query_flow
from ..storage import ids

_FORMAL_NOTE = ("P0 契约说明：formal 通道仅返回已发布内容；当前无发布通道（发布属 P2+）。"
                "预览检索请使用本地 CLI：brflow query --mode preview。")

# formal 按对象过滤（P1）：占位空串无任何版本 → 空集+原因（形态与恒空集时代一致）
_FORMAL_PLACEHOLDER_TARGET = ""


class InvokeRequest(BaseModel):
    """sdk_http 请求体（POST /{agent_id}/invoke 的 body）。"""

    message: str
    thread_id: str  # 不透明关联 ID：P0 不持久化、不回显，仅日志层可关联
    user_id: str


class InvokeResponse(BaseModel):
    """sdk_http 响应体：{"type": "ai", "content": <JSON 字符串>, "run_id": "run_<12hex>"}。"""

    type: str
    content: str
    run_id: str


def handle_invoke(store, request: InvokeRequest, actor: ActorContext) -> InvokeResponse:
    """测评/HTTP 适配器进程内入口：只读、formal、零副作用。"""
    if actor.user_id != request.user_id:
        raise ContractError(
            f"身份不匹配：受信身份 {actor.user_id} 与请求 user_id {request.user_id} 不一致"
            "（身份必须来自受信校验，不信任请求体自声明）")
    result = query_flow(store, actor, _FORMAL_PLACEHOLDER_TARGET, mode="formal")
    payload = {"formal": True, **result, "note": _FORMAL_NOTE}
    content = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return InvokeResponse(type="ai", content=content, run_id=ids.new_run_id())
