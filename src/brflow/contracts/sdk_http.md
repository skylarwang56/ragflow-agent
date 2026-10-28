# sdk_http 契约（BR flow ↔ 测评中台接入形态）

状态：**P0 本地契约**——进程内 handler（`brflow.contracts.handler.handle_invoke`）+ 本文档 + 本地样例（`examples/eval/sdk_http_contract_sample.json`，由 `tests/contract/test_contract_handler.py` 对活代码自校验）。**P0 不安装 SDK、不联网、不启 HTTP 服务**；服务端实现属 P3，且必须强制 formal。

参考协议形态：测评中台 `sdk_http` 被测协议（AGENTS.md §8.2）。实现时以实际版本核对，不仅信任客户端声明。

## 1. 请求

```
POST /{agent_id}/invoke
Authorization: Bearer <凭据>     # 由网关/服务端受信校验；P0 契约层不处理凭据
x-user-id: <user_id>             # 受信身份头：服务端据此经 load_identities 解析 actor
x-language: zh-CN

{"message": "...", "thread_id": "...", "user_id": "..."}
```

- `message`：问题文本。**P0 契约样例使用固定测试指令，不宣称自然语言意图识别**；结构化意图解析属 P1+。
- `thread_id`：不透明关联 ID。P0 不持久化、不回显（零副作用），仅可作日志层关联。
- `user_id`：仅作与受信身份的一致性校验。**身份必须来自受信校验（`x-user-id` 头 → `load_identities`），不得仅信任请求体自声明**。

## 2. 响应（成功）

```json
{
  "type": "ai",
  "content": "{\"complete\": false, \"formal\": true, \"note\": \"...\", \"reason\": \"...\", \"results\": []}",
  "run_id": "run_<12hex>"
}
```

- `content` 是**JSON 字符串**，解析后为中文说明。formal 为按对象资源级过滤视图（P1 钩子：只服务已发布且可见内容；已发布但不可见 → 空集+过滤计数，不泄漏对象信息）。当前无发布通道，实际恒为空集形态：`formal=true`、`results=[]`、`complete=false`、`reason`（含"无发布"原因）、`note`（指引：预览检索走本地 CLI `brflow query --mode preview`）。
- `run_id`：每次调用新生成（调用元数据）。同 `thread_id` 重复提问 → 业务内容（content）一致、零写入——中台对超时/429/部分 5xx 的重试因此安全。

## 3. 错误语义（P0 进程内抛 `BrflowError` 子类）

| 错误 | 触发 | 备注 |
|---|---|---|
| `ContractError` | 受信 `actor.user_id` ≠ 请求体 `user_id`（"身份不匹配"） | HTTP 状态码映射属 P3，P0 不规定 |
| `UnknownIdentityError` | 请求身份未在 identities 配置（默认拒绝） | 发生在身份解析处，先于任何读取 |
| `PermissionDeniedError` | 目标资源越权 | formal 通道按对象过滤：不可见已发布内容 → 空集+计数（不抛错、零泄漏）；preview 通道的直接目标越权 → 抛错（案例 G 钉住，含流程对象整体不可见） |

P0 按计划以抛错表达错误（测试以 `pytest.raises` 断言），不做"错误进 content 不抛穿"的信封；tests 内 `FakeEvalTransport` 支架的状态码（401/403）为示意映射，非中台契约。

## 4. 边界（硬约束）

- **零副作用**：契约路径不写任何表、不调 Publisher、不产生 adapter_calls 记录；测评入口不得因一次提问改变审核状态或产生重复写入。
- **只走 formal**：CLI 默认 preview；未来正式 HTTP 入口必须显式 formal（`handle_invoke` 恒走 formal；formal 按对象只服务已发布且可见内容，当前无发布通道 → 实际空集 + 原因，如实呈现，不伪装成有结果）。
- **不伪造证据**：content 只含查询结果文本；不设 anchors/tool_calls/cot 字段（无则不设）。现中台接入器仅 `content→answer`、anchors 默认空；本项目旁路证据（object/image/version/step ID）留 raw_output，不被中台自动识别，也不为此伪造中台可读字段。
- **服务端（P3）必须**：强制 formal；凭据受信校验；错误映射不泄露内部细节；重试语义依赖本契约只读性。
