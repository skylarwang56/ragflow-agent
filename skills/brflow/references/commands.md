# BR flow CLI 命令参考（P0）

全部命令离线运行；除 `init`/`doctor` 外统一 `--as-user <user_id>` 构造身份，未知身份默认拒绝。P0 为模拟链路（SIMULATED）：解析/视觉/整理为模拟适配器，无任何网络调用。

## 全局约定

- 数据目录由环境变量 `BRFLOW_DATA_ROOT` 指定（默认 `./data`）；库不存在时业务命令明确失败，只有 `brflow init` 创建库。
- 角色门禁：导入/任务/审计 = admin；approve/reject/resolve/export package = reviewer+；查询/export report/task list/review list/migrate-db --check = viewer+。
- 退出码：0 成功；1 业务错误（中文信息，无裸 traceback）；2 用法/参数错误。

## 命令清单

| 命令 | 说明 |
|---|---|
| `brflow init [--identities FILE] [--isolate-corrupted]` | 初始化新库（显式连接检查+迁移至 head）+目录+种子身份；库已存在且损坏默认失败，显式 `--isolate-corrupted` 才移入隔离名重建（原文件保留不删除） |
| `brflow db upgrade` | 显式执行待定 schema 迁移（普通命令不自动升级；未初始化库拒绝） |
| `brflow import-docs <json...> --as-user U` | 注册解析载荷（一 JSON 一文档），资产复制入 assets_dir；admin |
| `brflow task create --document ID... --as-user U` | 建设任务（admin），输出 `task_id=` |
| `brflow task list --as-user U [--format text\|json]` | 任务清单（viewer+） |
| `brflow task show <task_id> --as-user U` | 任务概要：状态/范围/检查点/对象清单 |
| `brflow task run <task_id> --as-user U` | 运行任务；failed/processing 可接管（条件更新换发 run_token，旧执行者失效） |
| `brflow task resume <task_id> --as-user U` | 续跑 failed/processing 任务（只续检查点剩余项；输入指纹变化则拒绝） |
| `brflow review list [--task ID] --as-user U [--format text\|json]` | 待确认对象+发现清单（viewer+） |
| `brflow review show <finding_id> --as-user U` | 发现证据明细 |
| `brflow review approve <obj_id> --version N [--note] --as-user REVIEWER` | 批准并绑定 (object_id, version, content_hash) 三元组；重复批准幂等；存在未消解阻断发现时拒绝 |
| `brflow review reject <obj_id> --version N --reason R --as-user REVIEWER` | 驳回该版本 |
| `brflow review resolve <finding_id> --decision {keep_both,reject_draft,escalate} [--note] --as-user REVIEWER` | 消解发现；resolve ≠ 批准 |
| `brflow draft edit <obj_id> --base-version N [--set-title T] [--set-body-file F] [--set-image-refs ID...] [--set-applicability-file F] [--set-sources-file F] --reason R --as-user U` | 全维度修订，统一生成新草稿版本（pending_review；历史批准保留但不授权新内容） |
| `brflow flow revise <flow_id> --base-version N --relations-file F --reason R --as-user U` | 流程关系修订：关系文件（JSON 数组：step_object_id/step_version/position/conditions）重写该版本步骤集，生成新流程版本，任务回待审核 |
| `brflow export report <task_id> [--format html\|md\|json] --as-user U` | 审核报告（viewer+；离线单文件、HTML 转义、不推进任务状态） |
| `brflow export package <task_id> --as-user U` | 知识对象包+执行时快照（reviewer+；幂等复用；范围变化先回待审核；展示目标 dataset=SIMULATED 与对象版本清单） |
| `brflow query flow <flow_id> [--version N] [--mode preview\|formal] [--format text\|json] --as-user U` | 全流程有序展开+缺项检查（CLI 默认 preview；formal 恒空集+原因） |
| `brflow query step <step_id> [--version N] [--in-flow F --flow-version N] [--mode ...] [--format ...] --as-user U` | 单步+配图+前置条件（不无条件展开全流程） |
| `brflow audit verify --as-user U` | 审计事件哈希链校验（admin）；断链时指名 seq |
| `brflow migrate-db --check --as-user U` | 迁移版本三态检查（未初始化/落后/一致；SQLite 自测，不代表 MySQL 兼容） |
| `brflow doctor` | 环境诊断聚合：完整性/迁移版本/审计链/身份配置（无需身份） |
| `brflow publish` | P2+ 预留，P0 不实现发布能力（退出码 2） |

## 环境变量

| 变量 | 默认（相对 `BRFLOW_DATA_ROOT`） |
|---|---|
| `BRFLOW_DATA_ROOT` | `./data` |
| `BRFLOW_DB_URL` | `sqlite:///<data_root>/brflow.sqlite3`（非 SQLite 启动即报错，MySQL 属 P2+） |
| `BRFLOW_ASSETS_DIR` | `<data_root>/assets` |
| `BRFLOW_EXPORTS_DIR` | `<data_root>/exports` |
| `BRFLOW_LOG_DIR` | `<data_root>/logs` |
| `BRFLOW_IDENTITIES_FILE` | `<data_root>/config/identities.json` |

身份种子样例见 `config/identities.example.json`（alice=admin、bob=reviewer、carol=viewer，均含 allowed_labels 显式配置）。
