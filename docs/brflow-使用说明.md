# BR flow 使用说明（P0 离线骨架）

> **版本状态：模拟链路（SIMULATED）。** 本版本未接入真实模型、RAGFlow 或任何发布通道：解析/视觉/文本整理均为模拟适配器，导出的"目标 dataset"为 SIMULATED 声明，全部演示内容为虚构数据。真实的能力边界与遗留项见 `docs/1.0.0.1/交付说明.md`。
>
- 产品：Better Rag flow（BR flow）——富媒体知识库建设 Agent，P0 离线骨架
- 命令名：`brflow`；发行包名：`brflow-agent`
- 设计文档：`docs/superpowers/specs/2026-10-23-brflow-agent-design.md`
- 命令速查（Skill 草案）：`skills/brflow/SKILL.md`、`skills/brflow/references/commands.md`

---

## 1. 安装

要求 Python ≥ 3.12（本机验证环境 3.14.7）。仓库根目录执行：

```bash
python -m pip install -e .
brflow --help   # 应列出 init/db/import-docs/task/review/draft/flow/export/query/audit/migrate-db/doctor/publish
```

依赖仅 `pydantic`、`pydantic-settings`、`sqlalchemy>=2`、`alembic`（dev 另加 `pytest`）。**不安装**任何数据库驱动或 HTTP 框架；配置 MySQL URL 会在启动时明确报错"P0 仅支持 SQLite，MySQL 属 P2+"。

开发/回归测试：

```bash
python -m pip install -e ".[dev]"
python -m pytest -q   # P0 交付时全量 148 passed（见 §7 实际运行记录）
```

## 2. 初始化（init）与身份配置

库必须显式初始化；任何业务命令都不会自动建库。

```bash
brflow init --identities config/identities.example.json
```

真实输出（本仓库 examples 数据，临时目录执行，下同）：

```
已初始化：C:\...\brflow-demo-doc\data\brflow.sqlite3
```

`--identities` 指定的身份文件会复制到 `<data_root>/config/identities.json`，运行时按 `BRFLOW_IDENTITIES_FILE`（默认该路径）读取。样例格式（`config/identities.example.json`）：

```json
{
  "version": 1,
  "users": [
    {"user_id": "alice", "roles": ["admin"], "allowed_labels": ["general", "blinded_sim"]},
    {"user_id": "bob", "roles": ["reviewer"], "allowed_labels": ["general", "blinded_sim"]},
    {"user_id": "carol", "roles": ["viewer"], "allowed_labels": ["general"]}
  ]
}
```

要点：

- 角色门禁（代码强制，不交给模型）：导入/任务管理/审计校验 = **admin**；批准/驳回/消解/导出对象包 = **reviewer+**；查询/审核报告/清单/迁移检查 = **viewer+**。
- 资源可见性按**资源标签 ∩ 身份 allowed_labels** 判定；标签缺失或为空 → 不可见（默认拒绝）。未配置的 user_id 一律拒绝。
- P0 身份为受控本地配置（模拟身份），不是企业认证体系。
- 库文件已存在 → init 拒绝重复初始化；损坏 → 默认失败，仅 `--isolate-corrupted` 才移入隔离名重建（原文件保留，不删除）。

## 3. 全流程：导入 → 任务 → 审核 → 导出 → 查询

以下为**虚构演示数据**（`examples/demo/`，全部内容标注虚构/SIMULATED），在临时目录按顺序真实执行过的命令与输出要点。数据目录通过环境变量指定：

```bash
# PowerShell 示例
$env:BRFLOW_DATA_ROOT = "C:\demo\brflow-demo\data"
```

### 3.1 导入解析载荷

```bash
brflow import-docs examples/demo/parse_result_manual.json --as-user alice
```

```
doc_id=doc_e4bcda59
```

一 JSON 一文档；`doc_id` 为随机生成（每次不同）。JSON 内的图片资产（SVG）复制入 `<data_root>/assets/`，并记录哈希。角色不足时拒绝（真实输出）：

```
错误：身份 carol 角色不足：需要 admin
```

### 3.2 创建并运行建设任务

```bash
brflow task create --document doc_e4bcda59 --as-user alice
```

```
task_id=task_627945ac
```

```bash
brflow task run task_627945ac --as-user alice
```

```
任务完成：task_id=task_627945ac 状态=pending_review 对象数=6
```

任务运行走模拟链路（解析→视觉理解→文本整理→草稿生成→检查器），产生 4 个步骤 + 2 个流程草案（demo 数据含共享步骤 S2 与"同步骤同流程双位置"变体）。任务状态进入 `pending_review` 等待人工审核。

查看任务与待审对象：

```bash
brflow task show task_627945ac --as-user alice
brflow review list --task task_627945ac --as-user bob
```

```
发现（0 条）：
对象（6 个）：
  - obj_3b168659 v1 pending_review 受试者数据查询流程（虚构）
  - obj_3cfdabd7 v1 pending_review 数据导出流程（虚构）
  - obj_58cc73eb v1 pending_review 登录系统（虚构）
  - obj_7f571cdf v1 pending_review 输入查询条件（虚构）
  - obj_98de5b7b v1 pending_review 选择导出格式（虚构）
  - obj_d4e4a979 v1 pending_review 查看结果列表（虚构）
```

（`obj_id` 随机生成，每次运行不同。）

存在阻断性发现时（如 `examples/demo_conflicts/` 的 OCR 与上下文冲突），对象不进入可批准清单，需先 `review show <finding_id>` 查看证据并 `review resolve` 消解。

### 3.3 人工审核（批准/驳回/消解）

批准按 (object_id, version, content_hash) 三元组绑定，重复批准幂等：

```bash
brflow review approve obj_58cc73eb --version 1 --as-user bob
```

```
已批准：obj_58cc73eb v1（review_id=rev_2b39ef9f，绑定 content_hash，重复批准幂等）
```

对其余对象逐一批准后：

```
task show → status=approved，对象全部 approved
```

其他审核动作：

```bash
brflow review reject <obj_id> --version 1 --reason "理由" --as-user bob
brflow review show <finding_id> --as-user bob                                  # 证据明细
brflow review resolve <finding_id> --decision keep_both --as-user bob          # resolve ≠ 批准
```

**审核必须由人工执行**（或人工明确指示并核对输出）；Agent 不得自选 reviewer 身份自我批准。

### 3.4 导出报告与对象包（两个动作语义分开）

```bash
brflow export report task_627945ac --as-user bob
```

```
已生成报告：...\data\exports\snap_2d784d5b\report.html（SIMULATED，不推进任务状态）
```

报告为离线单文件（HTML/MD/JSON 可选 `--format`），HTML 转义、无外部 CDN；可由 viewer+ 导出，用于查看审核进度，不改变任务状态。

```bash
brflow export package task_627945ac --as-user alice
```

```
快照：snap_ead1345e
目录：...\data\exports\snap_ead1345e
复用：否
目标 dataset：SIMULATED（P0 未接入发布通道，本次仅导出离线对象包；发布属 P2+）
对象版本清单（6 个）：
  - obj_3b168659 v1 hash=be4cbf96d547…
  - ...
```

对象包导出前**展示目标 dataset 与对象版本清单**；正式发布（P2+）须对该批次单独批准。导出生成执行时快照（manifest + 哈希），同范围重复导出幂等复用；范围变化会先回待审核。角色门禁：report = viewer+，package = reviewer+。

### 3.5 本地查询（preview / formal 双态）

```bash
brflow query flow obj_3b168659 --as-user carol
```

```
模式：preview
流程：obj_3b168659 v1 受试者数据查询流程（虚构）
  - obj_58cc73eb@1 登录系统（虚构）（step）配图 1 张
  - obj_7f571cdf@1 输入查询条件（虚构）（step）配图 1 张
  - obj_d4e4a979@1 查看结果列表（虚构）（step）配图 0 张
完整：是
```

```bash
brflow query step obj_7f571cdf --as-user carol
```

```
模式：preview
对象：obj_7f571cdf v1 输入查询条件（虚构）（step）
正文：在查询页面输入查询条件并发起查询（虚构演示步骤）。
  配图：ast_51fd7bc6a1ba（simulated）
  相关流程：obj_3b168659 v1 位置 2
  相关流程：obj_3cfdabd7 v1 位置 1
  相关流程：obj_3cfdabd7 v1 位置 3
```

语义约定：

- **preview**（CLI 默认）：返回**已批准**内容；全流程问题按流程关系排序展开并做缺项检查（`完整：否` 时给出缺项原因，不因命中少数步骤就认定流程完整）；单步问题只返回目标步骤+配图+前置条件，不无条件展开全流程；共享步骤按对象标识+版本去重并保留关联流程场景；展开中遇到无权限步骤输出占位（不泄漏 ID/标题/来源/图片路径）。
- **formal**：只返回"已发布且可见"内容（P1 起为按对象资源级过滤视图；已发布但不可见 → 空集+过滤计数，不泄漏对象信息）。当前无发布通道，formal 实际仍为**空集+原因**（真实输出）：

```
模式：formal
结果：空集
原因：P0 无发布能力：formal 模式只返回已发布内容，当前为空集
```

未来的正式 HTTP 入口必须走 formal（见 `src/brflow/contracts/sdk_http.md` 契约说明）；发布通道落地属 P2，届时 formal 的流程展开另行约定。

### 3.6 审计与诊断

```bash
brflow audit verify --as-user alice        # 审计链校验（admin）
brflow doctor                              # 环境诊断聚合（无需身份）
brflow migrate-db --check --as-user alice  # 迁移版本检查
brflow migrate-db --check --full --as-user alice  # 快检 + 全量逻辑复核（逐对象重算 content_hash；大库耗时与对象数线性）
```

```
审计链完整 12 条事件（prev_hash 链接与逐条 hash 重算全部通过）

环境诊断（逐项）：
- [通过] 完整性：通过（quick_check=ok）
- [通过] 迁移版本：一致（current=0001，head=0001；SQLite 自测，不代表 MySQL 兼容）
- [通过] 审计链：完整 12 条事件
- [通过] 身份配置：可读（3 个用户）：...\data\config\identities.json
总体：正常

迁移库检查（SQLite 自测，不代表 MySQL 兼容）：
- head：0001
- current：0001
- 结果：一致（current=0001，head=0001）
```

### 3.7 修订（批准后修改需重审）

```bash
brflow draft edit obj_7f571cdf --base-version 1 --set-body-file new_body.txt --reason "..." --as-user alice
```

```
已生成修订版本：object_id=obj_7f571cdf version=2（pending_review，历史批准保留但不授权新内容）
```

版本锁定语义（真实输出）：v2 未批准前不可检索，默认查询仍返回已批准的 v1：

```
> brflow query step obj_7f571cdf --version 2 --as-user alice
错误：对象 obj_7f571cdf v2 未批准（当前 pending_review），不可检索

> brflow query step obj_7f571cdf --as-user alice
模式：preview
对象：obj_7f571cdf v1 输入查询条件（虚构）（step）
```

流程关系修订：

```bash
brflow flow revise <flow_id> --base-version 1 --relations-file rels.json --reason "..." --as-user bob
# rels.json = [{"step_object_id": "...", "step_version": 1, "position": 1, "conditions": {}}, ...]
```

生成新流程版本并重写该版本步骤集，所属任务回待审核。

## 4. 常用参数速查

| 命令组 | 常用参数 |
|---|---|
| `init` | `--identities FILE`（种子身份）；`--isolate-corrupted`（隔离损坏库后重建） |
| `import-docs` | 多个 JSON 路径可一次传入；`--as-user` 必填（admin） |
| `task create` | `--document ID...`（一个或多个 doc_id） |
| `task list` | `--format text\|json` |
| `review list` | `--task ID` 过滤；`--format text\|json` |
| `review approve` | `--version N` 必填；`--note` 备注 |
| `review resolve` | `--decision keep_both\|reject_draft\|escalate` |
| `draft edit` | `--base-version N` 必填；`--set-title` / `--set-body-file` / `--set-image-refs ID...` / `--set-applicability-file`（JSON）/ `--set-sources-file`（JSON 数组）；`--reason` 必填 |
| `flow revise` | `--base-version N`、`--relations-file`（JSON 数组）必填 |
| `export report` | `--format html\|md\|json`（默认 html） |
| `query flow` | `--version N`（显式选版）、`--mode preview\|formal`（默认 preview）、`--format text\|json` |
| `query step` | 同上，另有 `--in-flow F --flow-version N`（限定流程上下文） |

全部子命令与角色门禁见 `skills/brflow/references/commands.md`。

## 5. 故障排查

| 现象 | 真实输出（节选）与处理 |
|---|---|
| 库未初始化 | `错误：数据库不存在：...\brflow.sqlite3。请先运行 brflow init 显式初始化（业务命令不会自动创建库…）` → 在 `BRFLOW_DATA_ROOT` 指向的目录运行 `brflow init` |
| 目录存在但库文件缺失 | 同样拒绝（不接受"空目录当库"），提示 init |
| 库文件损坏（外部改坏字节） | `错误：数据库完整性检查失败（quick_check=…）。请使用 brflow init --isolate-corrupted 隔离后重建；不得静默继续。` → 确认后 `brflow init --isolate-corrupted`（原库移入隔离名保留，便于取证；**不会**静默重建） |
| 对已损坏库再次 init | `错误：库文件已存在且疑似损坏：…。如确认重建，请使用 brflow init --isolate-corrupted（原文件将移入隔离名，不删除）。` |
| 未配置身份 | `错误：未配置身份：mallory（默认拒绝）` → 在身份文件补充该 user_id（默认拒绝是设计行为，不绕过） |
| 角色不足 | `错误：身份 carol 角色不足：需要 admin` → 换有相应角色的身份执行（导入/任务/审计=admin；批准/对象包=reviewer+） |
| 资源不可见 | 查询返回占位/空集，不泄漏内容；核对该身份 allowed_labels 与资源 access_labels |
| 版本锁定（修订未批） | `错误：对象 obj_x v2 未批准（当前 pending_review），不可检索` → 完成 v2 审核后再查询；默认查询仍返回已批准 v1 |
| 任务失败/中断 | `brflow task show <id>` 看检查点与错误；`brflow task resume <id>` 只续剩余项；输入已变化时指纹不一致会拒绝续跑，需显式重建任务 |
| 执行者失效（接管冲突） | 条件更新被拒 → 重新 `task show` 获取现状（任务已被其他执行者接管，generation 已递增） |
| 迁移版本落后 | `migrate-db --check` 指名 current/head → `brflow db upgrade` 显式升级（普通命令不自动升级） |
| 命令行中文乱码 | PowerShell 先执行 `[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; $env:PYTHONIOENCODING='utf-8'` |

## 6. 已知限制（模拟链路边界）

- **全链模拟（SIMULATED）**：解析/视觉理解/文本整理为模拟适配器（透传样例载荷），发布通道不存在（`brflow publish` 为 P2+ 预留，formal 恒空集）；身份为本地受控配置。
- **真实成立的部分**：SQLite 状态源与事务、内容哈希白名单、任务状态机与 run_token 并发保护、审计事件哈希链（追加-only）、ACL 默认拒绝、文件完成协议、导出快照幂等——以上均有离线测试覆盖。
- SVG 占位图只验证资产引用/哈希/打包/离线展示，**不代表**真实图片解析、OCR 或视觉理解能力。
- 其余工程遗留与边界（migrate-db --check 范围、报告 findings 未按 ACL 过滤、导出角色门禁与 spec 字面差异、修订获批后导出的 scope 语义等）逐项记录于 `docs/1.0.0.1/交付说明.md`。

## 7. 实际运行记录（交付证据，2026-10-26）

以下为本说明 §2–§3 命令的**实际执行记录**（区别于计划步骤）：在全新临时目录（`%TEMP%\opencode\brflow-demo-doc`）用仓库内虚构样例真实执行，输出为摘录；`obj_id`/`task_id`/`doc_id` 为随机标识，复现时数值不同但形态一致。

| 步骤 | 命令 | 结果 |
|---|---|---|
| init | `brflow init --identities config/identities.example.json` | rc=0，"已初始化：…brflow.sqlite3" |
| 导入 | `brflow import-docs examples/demo/parse_result_manual.json --as-user alice` | rc=0，`doc_id=doc_e4bcda59` |
| 建任务 | `brflow task create --document doc_e4bcda59 --as-user alice` | rc=0，`task_id=task_627945ac` |
| 运行 | `brflow task run task_627945ac --as-user alice` | rc=0，"状态=pending_review 对象数=6" |
| 批准 ×6 | `brflow review approve <obj> --version 1 --as-user bob` | rc=0，六个 review_id，绑定 content_hash |
| 导出报告 | `brflow export report task_627945ac --as-user bob` | rc=0，`snap_2d784d5b/report.html（SIMULATED，不推进任务状态）` |
| 导出对象包 | `brflow export package task_627945ac --as-user alice` | rc=0，`snap_ead1345e`，目标 dataset=SIMULATED+版本清单 |
| 查询流程 | `brflow query flow obj_3b168659 --as-user carol` | rc=0，preview 有序展开，完整：是 |
| 查询单步 | `brflow query step obj_7f571cdf --as-user carol` | rc=0，单步+配图+相关流程位置 |
| formal 查询 | `brflow query flow obj_3b168659 --mode formal --as-user carol` | rc=0，恒空集+原因 |
| 修订 | `brflow draft edit obj_7f571cdf --base-version 1 --set-body-file … --as-user alice` | rc=0，version=2 pending_review |
| 版本锁定 | `brflow query step obj_7f571cdf --version 2 --as-user alice` | rc=1，"未批准…不可检索"（默认查询仍返回 v1） |
| 审计 | `brflow audit verify --as-user alice` | rc=0，"完整 12 条事件" |
| 诊断 | `brflow doctor` | rc=0，四项通过，"总体：正常" |
| 迁移检查 | `brflow migrate-db --check --as-user alice` | rc=0，"一致（current=0001，head=0001）" |

**未执行**（P0 范围外，明确标注）：`brflow publish`（P2+ 预留，执行返回退出码 2）、真实模型调用、RAGFlow 写入、MySQL 路径。

全量测试（交付时）：`python -m pytest -q` → **148 passed**（含本次新增的 Skill/文档自检与 formal 渲染回归测试；修复记录见交付说明）。
