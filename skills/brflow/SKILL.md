---
name: brflow
description: 操作 Better Rag flow（BR flow）富媒体知识库建设工具（P0 离线骨架）：导入资料、运行建设任务、人工审核、导出报告/知识包、本地查询。当用户要求处理知识库资料建设、审核知识对象、导出审核报告或查询流程步骤时使用。
---

# BR flow 知识库建设（P0 离线骨架）

## 触发条件

用户要求：导入/解析资料生成知识对象草稿、审核（批准/驳回/消解发现）、导出审核报告或知识对象包、按流程/步骤查询已批准知识。

## 硬性确认规则（Agent 必须遵守）

1. **Agent 不得自行批准**：`brflow review approve`/`resolve` 必须由人工（reviewer 身份）亲自执行，或人工明确指示并核对输出后执行；Agent 不得自选 reviewer 身份完成自我批准。
2. 导出知识对象包（`brflow export package`）前，向用户复述将导出的任务、对象版本范围，经用户确认再执行。
3. P0 一切内容为虚构演示（SIMULATED）；不使用真实业务资料。
4. **不得伪造或编造证据**：查询结果、审核记录、来源定位、配图引用均以工具真实输出为准；无法确定的信息如实说明，不把猜测写成已确认事实。
5. 不读取 API Key、OpenCode 凭据；不联网（P0 无任何网络调用）。

## 常用命令

逐条参数与一行说明见 `references/commands.md`（与本节保持一致）。速览：

```bash
brflow init --identities config/identities.example.json   # 初始化新库+种子身份
brflow import-docs <json...> --as-user alice              # 注册解析载荷（一 JSON 一文档）
brflow task create --document <doc_id> --as-user alice    # 建设任务（admin）
brflow task run <task_id> --as-user alice                 # 运行任务（模拟链路）
brflow review list --task <task_id> --as-user bob         # 待审清单+证据
brflow review approve <obj_id> --version 1 --as-user bob  # 人工批准（reviewer+，绑定三元组）
brflow draft edit <obj_id> --base-version 1 --set-body-file F --reason "..." --as-user alice
brflow flow revise <flow_id> --base-version 1 --relations-file F --reason "..." --as-user bob
brflow export report <task_id> --as-user bob              # 审核报告（viewer+，不推进状态）
brflow export package <task_id> --as-user alice           # 知识对象包+快照（reviewer+）
brflow query flow <flow_id> --as-user carol               # 全流程有序展开（默认 preview）
brflow query step <step_id> --as-user carol               # 单步+配图+前置条件
brflow audit verify --as-user alice                       # 审计链校验（admin）
brflow migrate-db --check --as-user alice                 # 迁移版本检查（SQLite 自测）
brflow doctor                                             # 环境诊断聚合
```

## 失败处理

- 数据库不存在/损坏 → 引导用户运行 `brflow init`（损坏时说明 `--isolate-corrupted` 的后果：原文件移入隔离名保留，不删除）。
- 任务失败 → `brflow task show <id>` 查看检查点与错误，`brflow task resume <id>` 续跑；输入已变化时提示显式重建任务（指纹不一致会拒绝续跑）。
- 权限拒绝 → 说明身份/标签规则（默认拒绝），不绕过；未配置身份必须先补充身份配置。
- 状态转换被拒（执行者已失效）→ 说明任务已被接管，重新 `task show` 获取现状后再操作。

## 安装状态

本 Skill 为项目内草案（`skills/brflow/`），**未安装**到 OpenCode 用户技能目录；安装需手动复制并重启会话。格式已对照本机 OpenCode 已安装技能核验（`name`+`description` frontmatter、目录与 name 同名、description 单行，见 `docs/1.0.0.1/交付说明.md`）。
