# BR flow 复用清单（对测评中台 AI-EvalHub--v.3 的借鉴）

日期：2026-10-26。参考项目路径：`C:\Users\SH-PC-000123\Desktop\代码库\AI-EvalHub--v.3`（只读参考）。

**总原则**（与 AGENTS.md §8.1 一致）：仅参考**模式**，未复制代码；所有落地实现均为本项目独立编写并有独立测试。如未来提取参考项目代码，将补充来源与许可说明并增加对应验证。参考项目的测试存在或生产部署不视为本项目已验证。

| 借鉴点 | 参考位置（相对参考项目根） | 本项目落地 | 差异/边界 |
|---|---|---|---|
| FakeLLM 注入式测试模式 | `evaluation_hub/llm.py`、`tests/test_llm.py` | 模拟适配器（`src/brflow/adapters/simulated/`）+ 测试内 fake（如 `tests/e2e/test_cases_gij.py::CountingParser` 故障注入） | 原客户端只构造文本消息；本项目适配器为五类 Protocol（parse/vision/text/publish/embed），P0 均为模拟实现，调用记录（adapter_calls）含 usage 未知态处理 |
| 追加审计 + 哈希链思想 | `evaluation_hub/compliance/audit_log.py` | `src/brflow/audit/`：追加式 `audit_events` + `prev_hash+hash` 链 + SQL 触发器拒 UPDATE/DELETE + `audit verify` 指名断链 seq | 哈希链是完整性自证手段，**不等于**电子签名或合规认证；不复用中台已废弃的签名流程 |
| 默认拒绝权限原则 | `evaluation_hub/auth/policy.py` | `src/brflow/auth/`：角色门禁（代码强制，不交给模型）+ 资源标签 ACL（标签缺失/为空 → 不可见） | 不复制中台角色矩阵、用户库或管理员引导令牌；身份为本地受控 JSON（模拟身份） |
| 中断识别思想 | `evaluation_hub/orchestrator.py` | `src/brflow/pipeline/`：检查点（Checkpoint）逐项记录 done/pending，`task resume` 只续剩余项；启动/接管用 run_token 条件更新 | 原代码把任务标 interrupted 但不自动断点续跑；本项目同样要求显式 resume，不宣称自动恢复 |
| 执行时快照思想 | `evaluation_hub/orchestrator.py`（快照/原子导出） | `src/brflow/export/`：export snapshot（manifest+business_hash）+ 文件完成协议（preparing→临时→rename→回读校验→ready） | 快照绑定任务与对象版本范围；幂等复用按 business_hash；范围变化先回待审核 |
| 任务/调用记录元数据 | `evaluation_hub/llm.py`（usage 记录） | adapter_calls 记录模型标识状态（known/unknown/not_applicable）、usage、耗时、重试次数；无价格依据不生成费用数字 | P0 模拟链路 usage 多为 unknown；文本整理阶段暂无调用记录（见交付说明 §1.6） |

## 明确不复用/不引入的部分

- 中台 HTTP 服务、MySQL、TX SSO、PDF 导出、Docker 构建依赖（P0 依赖白名单之外）。
- `evaluation_hub` 服务包整体导入或 `sys.path` 拼接；后续测评接入走独立分发的 `evalhub-client` SDK（P0 不安装、不调用线上 SDK）。
- 中台的 Judge 模型端点、Langfuse 部署假设；本项目 P0 无任何模型端点与遥测外发。
- sdk_http 契约参考（`static/sdk_template.md`、`evaluation_hub/agent/unified_sdk_agent.py`）：本项目 P0 仅提供进程内契约样例（`src/brflow/contracts/`）+ Fake/MockTransport 测试，不启动 HTTP 服务；中台对 content→answer 的映射、anchors 默认空等行为在 `src/brflow/contracts/sdk_http.md` 中如实标注，不伪造 anchors/tool_calls/cot。

## sdk_http 契约样例位置

- 契约说明：`src/brflow/contracts/sdk_http.md`
- 契约样例数据：`examples/eval/sdk_http_contract_sample.json`
- 契约测试：`tests/contract/test_contract_handler.py`（进程内 handler + 受信身份 + formal 空集 + 零副作用 + 传输层映射）
