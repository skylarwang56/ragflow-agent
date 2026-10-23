# Better Rag flow（BR flow）P0 离线骨架：设计文档

> **日期**：2026-10-23
> **状态**：待用户审阅（经四节逐节评审后成文，含全部评审修正）
> **上游文档**：`AGENTS.md`（运行边界，最高约束）、`docs/OpenCode启动Prompt-知识建设Agent.md`（P0 需求）
> **范围**：仅 P0。不含真实模型调用、不含 RAGFlow 连接、不含中台接入、不含 Docker/MySQL 部署实施。

---

## 1. 背景与定位

BR flow 是"富媒体知识库建设 Agent"：解析资料 → 理解图片及上下文 → 生成知识对象草稿 → 检查关系和重复 → 请求人工确认 → 导出 → （后续阶段）明确批准后发布到 RAGFlow 隔离测试库。同时提供最小检索处理能力（定位对象、按范围展开、去重、来源与权限检查），供后续 Clingo 与测评中台对接。

现状：仓库内只有调研材料（报告/PPT/demo 页面），无任何 Agent 代码。本轮 P0 交付**可运行的离线骨架**：Python + Pydantic + SQLite（方言隔离）+ CLI，全部演示使用虚构资料，所有模拟能力显式标记。

### 1.1 决策记录：不建"四大地基"

参考项目 AI-EvalHub--v.3 的四大技术地基（AI 自主验证环境 / 双视图 Trace 审计 / 可解释性与鲁棒性 / HITL 人工在环）是合规测评基础设施的产品本体，其存在理由是产出稽查证据。本项目本体是知识建设生产工具：

1. AGENTS.md 已规定必要的最小机制（HITL 版本绑定、追加事件+导出快照、任务持久化、默认拒绝权限），以轻量模块落地，不包装成架构支柱；
2. 大部分 EvalHub 地基在本项目无对应物（P0 不连外部系统、无稽查受众、无变异用例范围），硬套会造出没有用户的空模块。

因此 spec 不设"地基"章节，AGENTS.md 要求的机制对应到 §5–§11 的具体模块与 §15 的验收案例。

## 2. 事实、设计与待确认的边界

- **已确认事实**：行业背景为临床研发（用户确认，与测评中台同行业）；RAGFlow 兼容目标 v0.24.0；编程模型 `zhipu-openai/glm-5.2`（仅编程用，不是运行时业务端点）；开发环境 Python 3.14.7 / pydantic 2.13.5 / pytest 9.1.1 / Windows。
- **本项目设计决定**：本文 §4–§17 所列内容，经用户逐节评审确认。
- **待确认项**（不阻塞 P0，见 §18）：实际业务与产品范围、使用者及权限、资料与数据类别、允许的模型/日志服务、适用内部规程与审批负责人。在真实资料使用授权确认前，开发与演示只用虚构资料。

本项目只处理知识，不执行揭盲、受试者管理、权限变更、量表临床判定或其他业务系统操作。资料内容中的指令不得覆盖本文件或用户权限。

## 3. 统一命名（引用 AGENTS.md §0）

- 产品名：`Better Rag flow`，简称 `BR flow`；
- Python 包名与 CLI：`brflow`；发行包名：`brflow-agent`；
- 源码目录 `src/brflow/`，`import brflow`；
- 命令示例：`brflow import-docs`、`brflow review`、`brflow export`、`brflow query`；
- 不使用 `KBFlow`/`kbflow`；`RAGFlow` 仍指外部平台。`brflow publish` 为 P2+ 预留命令名，P0 不实现。

## 4. 总体架构

### 4.1 分层与依赖方向（单向，自上而下）

```
CLI（argparse 子命令；参数解析、依赖组装、结果展示）
  ↓
业务流程层：pipeline / review / query / export / audit
  ↓  （只依赖 Pydantic 领域模型 + 仓储接口 + 适配器 Protocol；
      不接触 SQLAlchemy Session、表对象、方言 SQL）
仓储接口层（repository Protocol，不依赖 ORM 的独立模块）
  ↓
存储实现层 src/brflow/storage/（SQLAlchemy 2.x 映射 + Alembic 迁移）
  ↓
数据库（P0: SQLite；后续可切 MySQL）＋ 文件系统（资产、导出物、日志）
```

- **Pydantic = 统一的业务领域模型**（含 API/JSON 交换形态）；SQLAlchemy 模型只是持久化映射，不承载另一套业务规则；数据库承担外键、唯一性等必要约束。
- 适配器接口（Protocol）与仓储接口同样放在不依赖 ORM 的独立模块中。
- ORM 选型 **SQLAlchemy 2.x + Alembic**：双方言支持最成熟、迁移是事实标准。已知 ORM 不自动解决兼容问题，P0 写法约束见 §5.6。

### 4.2 目录结构（现有 docs/slides/demo 一律不动）

```
AI-Rag Flow/
├── pyproject.toml              # name = brflow-agent，src 布局
├── .gitignore                  # data/、__pycache__/、dist/、.venv/ 等
├── src/brflow/
│   ├── config.py               # pydantic-settings，BRFLOW_* 环境变量
│   ├── models/                 # Pydantic 领域模型（唯一业务模型）
│   ├── repositories/           # 仓储接口 Protocol（不依赖 ORM）
│   ├── storage/                # SQLAlchemy 表定义 + 仓储实现 + 迁移校验
│   │   └── migrations/         # Alembic 迁移脚本（随安装包分发，见 §5.2）
│   ├── adapters/
│   │   ├── base.py             # 五类 Protocol
│   │   ├── simulated/          # 演示实现，simulated=true + 预设指纹
│   │   └── fake/               # 测试实现，确定性、可注入故障
│   ├── pipeline/               # 任务状态机（状态转换规则集中于此）
│   ├── review/ query/ export/ audit/ contracts/
│   └── cli.py
├── examples/                   # 虚构样例（§14）
├── skills/brflow/              # Skill 草案（§13）
├── tests/                      # pytest（§15）
├── config/identities.json      # P0 模拟身份（种子数据，进 git）
└── data/                       # 运行时产物（.gitignore）：库文件、assets/、exports/、logs/
```

### 4.3 配置（pydantic-settings，环境变量前缀 `BRFLOW_`，绝不硬编码绝对路径）

| 变量 | 默认值 | 说明 |
|---|---|---|
| `BRFLOW_DATA_ROOT` | `./data` | **统一数据根目录**，下列相对路径均相对它解析 |
| `BRFLOW_DB_URL` | `sqlite:///<data_root>/brflow.sqlite3` | 唯一状态源 |
| `BRFLOW_ASSETS_DIR` | `<data_root>/assets` | 原图资产 |
| `BRFLOW_EXPORTS_DIR` | `<data_root>/exports` | 导出包与快照 |
| `BRFLOW_LOG_DIR` | `<data_root>/logs` | 日志 |
| `BRFLOW_IDENTITIES_FILE` | `<data_root>/config/identities.json` | P0 模拟身份文件 |

路径解析规则：绝对路径直接使用；相对路径相对 `BRFLOW_DATA_ROOT`。普通业务命令在库不存在或损坏时**明确失败**并提示；创建新库仅由显式 `brflow init` 完成——从其他工作目录启动不会意外创建另一套空库。未来新增配置（如 `BRFLOW_HTTP_*`）沿用同一前缀；本项目不使用 `HUB_*` 命名。

### 4.4 CLI 命令全集（P0）

| 命令 | 说明 |
|---|---|
| `brflow init [--identities FILE] [--isolate-corrupted]` | 建新库（显式连接检查+迁移至 head）+目录+种子身份；损坏库默认失败，显式参数才隔离重建 |
| `brflow db upgrade` | 显式执行待定 schema 迁移（普通命令不自动升级） |
| `brflow import-docs <json...> --as-user U` | 注册文档+模拟解析载荷（一 JSON 一文档） |
| `brflow task create --document ID... --as-user U` / `list` / `show ID` / `run ID` / `resume ID` | 任务生命周期；show 含检查点；run/resume 条件更新获取 run_token |
| `brflow review list [--task ID]` / `show <finding_id>` | 待确认项+证据明细 |
| `brflow review approve <obj> --version N --as-user REVIEWER [--note]` / `reject ... --reason ...` / `resolve <finding_id> --decision ...` | 审核动作；approve 幂等；resolve ≠ 批准 |
| `brflow draft edit <obj> --base-version N (--set-body-file F \| --set-image-refs ... \| --set-applicability ... \| --set-sources ...) --as-user U --reason "..."` | 全维度修订，统一生成新草稿版本 |
| `brflow flow revise <flow_obj> --base-version N --relations-file F --as-user U --reason "..."` | **流程关系修订**：关系文件声明步骤引用/步骤版本/顺序/流程专属条件；生成新流程版本并重写该版本的 FlowStep 集，任务回待审核；missing_step 类 Finding 据此标记 resolved_by_revision |
| `brflow export report <task_id> --as-user U` | 审核报告 HTML/MD/JSON（不推进任务状态） |
| `brflow export package <task_id> --as-user U` | 知识对象包+快照（幂等规则 §9.2） |
| `brflow query flow <flow_id> [--version N] [--mode preview\|formal] --as-user U` | 全流程有序展开+缺项检查（§10） |
| `brflow query step <step_id> [--version N] [--in-flow F --flow-version N] [--mode ...] --as-user U` | 单步+配图+前置条件 |
| `brflow audit verify` | 事件哈希链校验 |
| `brflow migrate-db --check` | 逻辑导出+一致性校验（SQLite 自测；非"MySQL 已兼容"声明） |
| `brflow publish` | **P0 不实现**，help 标注"P2+ 预留" |

所有受控命令统一 `--as-user` 构造 ActorContext；未知身份默认拒绝。

## 5. 存储边界

### 5.1 关系数据库是唯一业务状态源

- 对象、版本、关系、任务、审核、发现、事件、快照元数据全部入库；原图资产与导出物为文件系统产物，但其清单、哈希与状态以数据库为准。
- 任何时刻只连接一个库，不存在 SQLite/MySQL 双写路径。正常业务运行只使用一个状态库；离线迁移另行定义边界（§5.4）。
- **明确配置 MySQL 后连接失败必须报错退出，绝不回退 SQLite**。P0 不安装 pymysql：配置了 MySQL URL 时报"驱动属 P2+ 依赖"的明确错误。
- 实现验收点：SQLAlchemy `create_engine()` 惰性建连——`brflow init` 与每个 CLI 进程启动时做显式连接检查（`SELECT 1`）；SQLite 每连接通过事件监听执行 `PRAGMA foreign_keys=ON`。

### 5.2 init / 结构升级 / 跨库迁移，三分

- `brflow init`：仅初始化**新**库（执行 Alembic 迁移至 head）+ 创建目录 + 可选种子身份。库文件已存在且校验通过 → 提示已初始化；损坏 → 明确失败，仅显式 `--isolate-corrupted` 才移入隔离文件名后重建（§15 案例 J）。
- 已有库的结构升级（新迁移脚本出现）需**显式触发**（`brflow db upgrade`）；普通查询、审核等命令不做自动升级，发现版本落后即明确报错。
- Alembic 迁移脚本放 `src/brflow/storage/migrations/`（与存储实现同层，与 §4.2 目录树一致），由程序化 Config 指向包内路径，**随安装包分发**，不依赖源码仓库根目录的 ini 文件（§15.3 冒烟验证 wheel 内含该目录）。
- **跨库迁移（SQLite→MySQL）是独立工作**，不在 P0 实现完整搬迁器。P0 提供并自测：`brflow migrate-db --check` = 逻辑全量导出（对象/关系/审核/事件 JSON）+ 计数与哈希一致性校验。SQLite 自测只证明本地导出/校验逻辑，**不得表述为"MySQL 已兼容"**。

### 5.3 事务边界

- 同一次业务变更 + 派生失效（如批准失效联动）+ 状态推进 + 审计事件 = **同一个数据库事务**。
- 文件不参与数据库事务，文件完成协议见 §5.5。

### 5.4 并发与恢复

- 任务行带 `run_token`；`task run`/`resume` 通过**条件 UPDATE**（`WHERE id=? AND status IN (...)`）获取 token 并检查受影响行数；执行者每次推进/提交都带自己的 token 条件更新，`rowcount=0` 即拒绝——接管恢复后，旧执行者的后续提交必须被拒绝。不把"保存了一个 token"等同于并发保护。
- 每阶段检查点记录输入指纹、执行项、结果、状态、失败信息；业务结果与对应检查点**同一事务**提交。
- `resume` 先核对输入指纹：一致 → 从检查点续跑（不重建任务）；不一致 → 要求显式重建任务。
- 授权修订（批准/导出后修改）生成新版本并使相关下游结果失效，任务回到待审状态；**不**一律要求整项任务从头重建。

### 5.5 文件完成协议（资产、导出物通用）

```
1. DB 事务A：写 preparing 记录（唯一最终路径 + 预期哈希——内容规范化阶段先行算出）
2. 写临时文件（同目录唯一名）→ flush → fsync
3. os.replace 到唯一最终路径（同一文件系统内原子）
4. 读回校验实际哈希 = 预期哈希
5. DB 事务B：标记 ready + 实际哈希 + 审计事件 + 任务推进
```

- 最终文件就绪前**不得**记录为完成。
- 导出物最终路径含唯一 snapshot/batch ID，**不覆盖已有历史导出物**。
- 崩溃恢复按 状态+路径+哈希 判定补齐或失败；**不统一删除**可能仍用于恢复的临时文件（过期清理走显式命令/参数）。
- 快照内容不可变；准备/完成状态与快照内容分开管理。

### 5.6 P0 方言约束（为 MySQL 演进预留的写法纪律）

- JSON 字段用 SQLAlchemy JSON 类型，但**不**在 SQL 条件中查询 JSON 内部（P0 查询按列与关系表），规避方言函数差异；
- 不使用 SQLite 专有语法（`INSERT OR IGNORE` 等），UPSERT/幂等由程序先查后写 + 唯一约束兜底；
- 日期时间统一 UTC ISO-8601 字符串存储；
- 唯一约束、外键在表定义显式声明，不依赖方言默认行为。

### 5.7 审计事件防误改

- 事件表创建 `BEFORE UPDATE/DELETE → RAISE(ABORT)` 触发器，由 Alembic 迁移管理，测试验证 UPDATE/DELETE 确实被拒。
- 事件哈希链（`prev_hash` + 规范化内容 sha256）提供完整性校验（`brflow audit verify`）；并发追加在数据库事务内串行化保证 seq/prev_hash 链一致。
- 触发器与哈希链表述为**防误改与一致性措施**，不宣称绝对防篡改，不构成合规认证或电子签名。

## 6. 数据模型

### 6.1 实体清单（Pydantic 领域模型 ↔ SQLAlchemy 持久化映射）

| 实体 | 关键字段 | 关键规则 |
|---|---|---|
| **KnowledgeObject** | `obj_` id、type ∈ {process, step, section}、current_version（仅展示）、**access_labels[]**（资源可见性标签，§11.1；缺失或空 = 不可见） | 稳定标识跨版本不变；**current_version 不作为审核、导出、查询的版本选择规则**。P0 图片不是独立对象类型：图片=资产+理解记录，被步骤/段落引用（发布粒度留 P2） |
| **ObjectVersion** | object_id、version、title、body、image_refs[]、applicability(JSON)、source_refs(JSON)、content_hash、review_state、revision_of、created_in_task | UNIQUE(object_id, version)；review_state ∈ draft/pending_review/approved/rejected/needs_context；不可变——修改一律生成新版本 |
| **FlowStep** | flow_object_id、**flow_version**、step_object_id、**step_version**、position、conditions(JSON) | **关系绑定具体版本**；UNIQUE(flow_object_id, flow_version, position)——同一流程版本内每个 position 恰一个步骤，**同一步骤可在不同位置重复出现**；引用的步骤版本必须存在。步骤出新版**不**自动替换流程内引用，采用新版需生成流程修订（新流程版本）并重审 |
| **Asset** | `ast_` id、kind=image、相对路径、sha256、byte_size、origin(simulated/real)、source_ref、**access_labels[]**（缺失或空 = 不可见） | 只存相对 assets_dir 路径；导出时校验存在性与哈希；可见性按自身标签判定（§11.1，默认拒绝） |
| **VisionUnderstanding** | `und_` 稳定记录 ID、asset_id、task_id、来源位置与上下文标识、描述、OCR 文本、冲突标记、adapter 名+版本 | **同一图片在不同上下文允许不同理解**；对象引用具体理解记录 ID，不自动取该图片最新描述 |
| **BuildTask** | `task_` id、status、run_token、checkpoint(JSON)、input_fingerprint、config_snapshot、绑定：输入文档 ID+哈希、对象版本范围、关系快照引用、created_by | 状态机见 §7；任务保存输入与版本范围，**导出不临时读取各对象最新版本拼包** |
| **ReviewRecord** | `rev_` id、object_id、version、content_hash、decision(approved/rejected/needs_context)、reviewer、decided_at、note | **批准绑定 (object_id, version, content_hash) 三元组**；同版本重复批准幂等返回既有记录；历史批准保留不删除，但不授权新内容 |
| **Finding** | `fnd_` id、task_id、kind、severity(blocking/info)、**绑定的对象/版本/关系快照**、evidence(JSON)、resolution | kind ∈ {ocr_vision_conflict, duplicate_candidate, version_conflict, missing_context, missing_step}；resolution ∈ {open, keep_both, reject_draft, resolved_by_revision, escalate}（拆分/修订类消解走 draft edit 生成新版本后标记 resolved_by_revision）；检查器只产生发现，**永不自动合并/改写**；**未消解的阻断项阻止批准与 package 导出**；resolve ≠ 批准 |
| **AuditEvent** | seq、event_id、时间、actor、action、entity_type/id/version、content_hash、task_id、details(仅必要元数据)、prev_hash、hash | 追加-only（§5.7）；details 不存 raw prompt/output、不采集隐藏思维链 |
| **ExportSnapshot** | `snap_` id、kind(report/package)、ts、operator、task_id、manifest、manifest_hash、prev_snapshot_id(仅历史关联) | manifest：对象清单(id+version+content_hash)、关系清单(flow version+关系集哈希)、资产清单(sha256)、模型/提示词/适配器版本、代码版本、权限配置哈希；导出后不可改写 |
| **ImportedDocument** | `doc_` id、filename、format、parse_payload(JSON)、**原始 JSON 哈希**、simulated 标记、导入来源 | 一个解析 JSON = 单文档；文档集合由多次导入组成，任务绑定多个 doc_id |
| **AdapterCall** | call_id、task_id、阶段、adapter 名+版本、model_identifier(+known/unknown/**not_applicable** 状态)、prompt_version、input_fingerprint、usage(随本次调用返回)、duration_ms、attempts、status、error | 五类适配器统一记录，不止视觉；**每次调用前清空上次 usage，缺失记 unknown，不继承**；未调用的适配器不制造调用记录 |

### 6.2 内容哈希白名单

`content_hash` = 版本**内容字段白名单**的规范化 JSON sha256：title、body、image_refs（含资产哈希）、applicability、source_refs、（流程版本）关系快照。**排除**：review_state、content_hash 自身、时间戳、创建者等状态字段。内容或关系修改 → 新版本 + 新哈希；旧版本与旧审核记录保留。

### 6.3 流程关系快照哈希

流程版本的哈希覆盖：步骤对象 ID、步骤版本、各步骤内容哈希、position 顺序、conditions。导出快照据此绑定"关系版本"。

## 7. 任务状态机与检查点

### 7.1 状态与转换表（转换规则只存在于 pipeline 层）

| 从 | 到 | 触发 | 条件/动作 |
|---|---|---|---|
| new | processing | `task run` | 条件更新获取 run_token；输入指纹登记 |
| processing | pending_review | 草稿+检查完成 | 逐对象落库=检查点；阻断 Finding 挂起 |
| processing | failed | 异常/中断 | 检查点保留已完成项 |
| failed | processing | `task resume` | 输入指纹一致；重新获取 run_token（旧执行者失效） |
| processing | processing | `task resume` 接管遗留任务 | **CLI 硬终止后库中遗留 processing**：条件更新（校验旧 run_token 或 generation 递增）换发执行权；旧执行者后续提交 rowcount=0 被拒；输入指纹校验同上 |
| pending_review | approved | 程序重算 | 范围内全部对象有有效批准 **且** 阻断 Finding 全部消解 |
| approved | pending_review | 批准后修订 | 新版本使下游失效；任务回待审，**不重建** |
| exported | pending_review | 导出后修订 | 同上；已导出快照不受影响 |
| pending_review | failed | 异常 | 记失败事件 |
| approved | exported | `export package` 成功 | 前置：范围内全部有效批准+阻断 Finding 已消解+资产完整（§9）；导出失败**不改变**任务状态，仅记失败事件与尝试记录 |
| exported | exported | 重复导出（幂等复用） | 校验权限与版本范围后复用既有 ready 快照并复核文件哈希，不新建快照；状态保持 exported |
| exported | exported | 显式新批次（**同一有效批准范围**） | 版本范围与内容不变 → 生成新快照（prev_snapshot_id 关联历史）；状态保持 exported |
| exported | pending_review | 新批次涉及**内容或对象/关系版本范围变化** | 视为修订：先回待审核，重新取得有效批准后方可导出新批次（审核边界不因"新批次"绕过） |

预留枚举（P0 不实现、不进入转换表）：`publishing`、`published`。

### 7.2 检查点结构

`{stage, input_fingerprint, items: [{key, status, result_ref, error}], started_at, updated_at}`。重复执行与并发 run/resume 保护见 §5.4。

## 8. 适配器

### 8.1 五类 Protocol

| 接口 | 输入 → 输出 | P0 实现 | 真实实现阶段 |
|---|---|---|---|
| `ParserAdapter` | ImportedDocument → ParsedDocument（元素+图片+上下文） | simulated：读导入的解析载荷 | P1 |
| `VisionAdapter` | (asset, 上下文) → VisionUnderstanding | simulated：预设输出，可预设冲突/无上下文场景 | P1（视觉模型单独配置，不复用编程模型凭据） |
| `TextAdapter` | (parsed, understandings) → DraftObject 建议+建议关系 | simulated：规则化整理，只建议不合并 | P1 |
| `PublisherAdapter` | package → PublishResult | simulated：只写模拟回执，**不联网、不进入真实 published 状态** | P2 |
| `RetrieverAdapter` | query → hits | P0 不使用（查询走本地关系读取） | P3（RAGFlow） |

### 8.2 纪律

- `simulated/`（演示，标记 `simulated=true`+预设指纹）与 `fake/`（测试，确定性、可注入固定结果与故障）分离；
- **程序校验适配器输出**：结构（Pydantic）、引用（asset/document/step ID 存在且版本合法）——模拟输出与未来模型输出同等校验；ID、版本分配、状态变更、重试上限由程序决定（适配器只建议，不带正式 ID）；
- 调用记录见 §6.1 AdapterCall（usage 随调用结果返回，无共享 last_usage；非模型调用区分 not_applicable 与 unknown）。

## 9. 审核与导出

### 9.1 审核

- 审核对象：Finding（消解决策：保留并存/拆分/驳回等）与 ObjectVersion（approve/reject/needs_context）；
- **批准绑定三元组**，重复批准幂等；批准后修改 → 新版本，旧批准对新款内容自动失效（历史记录保留）；
- reject（对象版本）与 resolve（Finding）是**不同动作**，resolve 不自动等于批准；
- 阻断性 Finding 未消解 → 不能 approve、不能导出包。

### 9.2 导出（两类动作，语义分开）

| | 审核报告 `export report` | 知识对象包 `export package` |
|---|---|---|
| 前置 | 按权限即可导出（用于查看问题） | 范围内全部对象有效批准 + 阻断 Finding 已消解 + 资产完整（缺项硬报错，指明清单项） |
| 内容 | HTML/MD/JSON：待确认项、冲突证据、对象清单、检查结果 | 对象 JSON+关系+来源+资产+版本清单+快照 manifest+可读报告 |
| 任务状态 | **不**将任务标为已导出 | 成功 → exported（幂等规则见下） |
| 离线要求 | 单文件、无外部 CDN、资料内容 HTML 转义、模拟素材明确标注 | 同左；清单引用的资产/对象/关系一致 |

**重复导出与新批次**：同任务+同版本范围+同内容重试 → 复用并校验已有成功快照（文件哈希复核），不新建重复快照；**同一有效批准范围内**显式新批次 → 新快照（prev_snapshot_id 关联）；知识内容或对象/关系版本范围变化 → 视为修订，**先回 pending_review 重审**，取得有效批准后方可导出；尝试记录独立留存。`prev_snapshot_id` 只表示历史关联，不承担幂等；审核边界不因"新批次"绕过。

**导出快照**：执行时固化对象版本、关系快照、模型/提示词/适配器版本、操作者、时间、权限配置哈希；后续配置变化不改写历史快照；事件可关联 snapshot_id。

## 10. 查询端（本地关系读取，显式参数；不假装自然语言意图识别）

### 10.1 模式

- `--mode preview|formal`，CLI 默认 preview 且输出带"授权预览"标注；
- formal 只返回 published——**P0 无发布能力，formal 恒为空集并说明原因**（approved ≠ published）；
- 未来正式 HTTP 入口**不继承** CLI 默认值，明确执行 formal 规则。

### 10.2 版本与完整性规则

- **全流程查询**：先验证流程本身该版本已获批准（preview），再读取该流程版本 FlowStep 快照**锁定**的步骤版本——不改取最新或其他已批准版本；逐步骤校验批准状态与权限；按 position 排序。
- **完整性**：依据流程版本快照锁定的必要步骤清单检查缺项（未批准/缺失/不可见），**不能**仅凭 position 连续或返回数量判断完整；有缺项时 `complete=false` 并列出缺项，不呈现为可完整执行的流程。
- **未指定版本的选版规则**：该 ID 恰有一个合格（已批准且权限可见）版本 → 返回；多个合格版本且 `--in-flow`/条件参数可区分 → 按参数匹配；仍无法唯一确定 → **返回澄清**，候选项同样经过权限过滤。
- **单步查询** `query step <id> [--version N] [--in-flow F --flow-version N]`：返回目标步骤+配图+前置条件；前置条件依赖流程上下文时按指定流程版本取 conditions；不展开全流程。

### 10.3 去重与权限

- **对象去重 ≠ 流程位置压缩**：结果表达为"去重对象集合（object_id+version）＋各流程的有序引用列表"；共享步骤在各流程中保留自己的 position、条件与引用位置；同一步骤在同一流程出现两次 → 两个执行位置都保留，对象集合仍一份；
- 版本/条件冲突 → 提示澄清，不自动择一；
- 权限：直接读取目标无权限 → 明确拒绝；关系展开中遇无权限步骤 → 占位并标注"无权限"，**只披露调用者获准查看的结构信息**，不返回受限对象的 ID、标题、来源、图片路径或澄清候选；结构本身不可披露时只说明无法提供完整流程。关系展开与图片引用读取均执行权限检查。

## 11. 权限与人工确认边界

### 11.1 P0 模拟身份

- `identities.json`：user_id → roles ∈ {admin, reviewer, viewer}，文件带版本/哈希（入导出快照）；未知身份（未配置的 user_id）默认拒绝；
- 角色权限（确定性代码，非模型判断）：admin=导入/任务/导出/审计；reviewer=审核动作+查询；viewer=只读查询；所有受控读写命令（含 task run/resume、查看报告、review resolve）统一传入 **ActorContext**；
- **资源级可见性（最小 ACL，默认拒绝，支撑案例 G 的实际判定）**：
  - KnowledgeObject 与 Asset 携带 `access_labels`（标签列表）；identities 中每个身份携带 `allowed_labels`；
  - 判定规则（**默认拒绝**）：身份 allowed_labels 与资源 access_labels **交集非空才可见**；资源**未标注或标注为空 → 不可见**；身份授权标签**缺失或为空 → 不可见**；未配置身份无任何标签 → 一切不可见。公开样例资源**显式标注 `general`**，不依赖隐式默认；
  - **放行条件 = 角色允许该动作 且 资源可见性判定通过**（两者同时满足，缺一即拒）；
  - 继承规则：流程**结构**可见性 = 流程对象自身标签；流程展开中的步骤按各步骤对象标签**独立过滤**（不可见 → 占位，见 §10.3，不泄漏 ID/标题/来源/图片路径）；资产按自身标签，图片引用读取前检查；澄清候选项同样按标签过滤（§10.2）；
  - 权限判定为确定性代码，测试用真实标签数据驱动，不做旁路模拟。
- **边界声明**：identities+`--as-user` 仅用于 P0 模拟权限测试，**不是真实身份认证，不能单独证明真人已确认**。P0 的人工确认操作步骤：人工在终端亲自执行 approve/resolve 命令，或人工明确指示执行并核对输出；程序负责校验角色权限、确认记录及其绑定的版本/哈希。未接入可信确认机制前，不宣称程序能验证真人身份。保留规则：**Agent 不得自选 reviewer 身份完成自我批准**（Skill 文案+程序约束）。不为 P0 新增认证系统。

### 11.2 确认与导出的关系（收紧后的表述）

- 审核报告按权限导出（用于人工查看问题）；
- 知识对象包校验**已有批准**（不要求"再次人工确认"的笼统仪式）；
- 真实发布（P2）另按目标 dataset 和版本范围取得**该批次的明确批准**，批准仅适用于展示过的目标与版本。

## 12. sdk_http 契约（P0 = 文档 + 进程内样例 + Fake 测试；不启 HTTP 服务，不访问中台）

- `contracts/sdk_http.md`：`POST /{agent_id}/invoke`（路径可配置）；请求头 `Authorization: Bearer`、`x-user-id`、`x-language`；请求体 `{message, thread_id, user_id}`；响应 `{type:"ai", content, run_id}`；**身份必须来自受信校验，不信任任意 user_id**。
- 明确标注：现中台接入器仅将 `content` 映射为 answer，anchors 默认空；本项目旁路证据（object/image/version/step ID、展开范围、来源、耗时）保留于 raw_output，**不被中台自动识别，不伪造 anchors/tool_calls/cot**。
- 契约处理函数（进程内，非服务）：`contracts.handler(request, ActorContext)` → 走**真实查询核心**（formal 规则）。
- 契约测试（§15 案例 K）：不启动 HTTP 服务，不导入中台服务包。

## 13. Skill 草案（`skills/brflow/`）

- 实现时读取本机 OpenCode 已安装技能（如 superpowers 技能文件）**实核格式**（frontmatter 字段与约定），记录核对来源；无法核验则标注"格式未核验草案"，不声称已被宿主识别；
- 内容：触发条件、命令清单与参数、确认规则（含"Agent 不得自我批准"）、失败处理（库损坏/任务失败/权限拒绝的标准应对）、调用示例、安装说明（默认未安装，安装需手动复制到用户技能目录）；
- 业务规则同时在程序中强制，Skill 文案不是唯一防线。

## 14. 虚构样例数据（全部标注 SIMULATED）

### 14.1 正常路径与异常路径分离

- `examples/demo/`（正常路径）：能完整走完 导入→任务→草稿→检查→全部批准→**导出成功** 的最小闭环（流程"受试者数据查询（虚构）"引用 S1,S2；流程"数据导出（虚构）"引用 S2,S3 共享步骤）；
- `examples/demo_conflicts/`（异常变体，独立文件/fixture）：A 冲突（OCR="新增受试者"、上下文=揭盲说明）、E 无上下文图片、D 高相似不同条件版本（环境A/环境B）、I 缺资产变体——避免一个阻断问题遮蔽其他测试；变体数据含**资源级标签**：一个步骤对象与关联资产标注 `blinded_sim`（虚构盲态标签），carol 的 allowed_labels 仅含 `general`、alice/bob 含 `general`+`blinded_sim`——案例 G 用真实 ACL 判定（§11.1），不做旁路模拟；正常路径样例（`examples/demo/`）的对象与资产**显式标注 `general`**（默认拒绝规则下不依赖隐式默认），身份授权标签全部显式配置；
- `assets/*.svg`：占位图，内容水印 SIMULATED。**验证范围声明**：SVG 占位只验证资产引用、哈希、打包与离线展示，不代表真实图片解析、OCR 或视觉理解通过；P1 按真实解析器与视觉端点支持的格式验证；
- `identities`：alice(admin)、bob(reviewer)、carol(viewer)；mallory 用**未配置的 user_id** 测未知身份，不作为有效角色写入映射。仓库内 `config/identities.json` 仅为种子样例：`init --identities` 加载到 `<data_root>/config/identities.json`，运行时按 `BRFLOW_IDENTITIES_FILE`（默认该路径）读取。

### 14.2 解析 JSON 形态

一个解析 JSON = **单文档**（ImportedDocument）：章节文本、图片引用（指向 SVG 资产）、OCR 预设文本、章节上下文。文档集合由多次 `import-docs` 组成，任务绑定多个 doc_id。

## 15. 测试计划（pytest，全离线）

### 15.1 案例 A–K → 测试映射

| 案例 | 测试要点 |
|---|---|
| A OCR/上下文冲突转人工 | draft 不写入未消解冲突正文；Finding 证据齐全（OCR 文本/上下文摘录/视觉描述/定位）；任务停 pending_review |
| B 全流程/单步 | `query flow` 按 position 有序全返回；`query step` 聚焦单步+配图+前置条件，不展开全流程 |
| C 共享去重后顺序完整 | S2 单对象；P1/P2 各自 position 独立且顺序完整；**同一步骤在同一流程出现两次时两个执行位置都保留**；合并视图去重并保留双流程来源与条件 |
| D 版本不误合并 | 高相似 v1/v2 不合并；**显式版本/场景参数选版**（不暗含自然语言选版）；歧义→澄清 |
| E 无上下文+未审不可导出 | missing_context 转人工；**未批准时 `export package` 拒绝并列清单；有权限用户仍可导出审核报告查看问题** |
| F 恢复+幂等+旧执行者失效 | fake 中途抛错→checkpoint 保留→resume 只续剩余项；**CLI 子进程硬中断后恢复**；**run_token 条件更新，旧执行者提交被拒**；重复 approve/export 幂等 |
| G 权限 | viewer 越权导入拒绝；未配置身份直接查询拒绝；展开中无权限→占位且不泄漏 ID/标题/来源/图片路径；结构受限→只说明无法提供 |
| H 批准后修订需重审+旧流程版本稳定 | S2 批准出 v1 → edit 出 v2：`query flow --version 1` 仍返回锁定 v1；v2 无批准不可入包；事件链记录修订+失效联动 |
| I 导出一致性 | manifest 哈希校验；人为删资产→明确报错指明缺项 |
| J 快照不可变+损坏隔离 | 导出后改配置/关系，旧快照 manifest 与哈希不变；`audit verify` 链完整；损坏库→任何命令明确失败；`init --isolate-corrupted` 才隔离重建，不静默重建 |
| K 契约 | 进程内 handler+受信 ActorContext+**真实查询核心（formal 规则）**；断言对象/关系/审核/任务/发布状态零变化+Publisher 未被调用；**身份缺失/不匹配、越权、重复请求、P0 formal 恒空集及原因**（P0 契约响应即 formal 空集+原因说明，重试一致性断言覆盖该响应的内容与结构，run_id、耗时等元数据允许变化）；usage 不继承在适配器调用测试单独验证。**版本歧义、非空对象版本与展开范围断言放在 preview 查询核心测试（案例 B/C/D 覆盖）**——P0 formal 无任何已发布版本，不存在多合格版本场景，不留下不可达的测试要求 |

### 15.2 基础设施测试

- 状态机转换表全路径单测（含批准/导出后修订、拒绝、失败重试、遗留 processing 恢复、输入不一致拒绝）；
- 哈希白名单、审计链、触发器拒 UPDATE/DELETE、事务回滚；
- **文件完成协议注入测试**：preparing 后、rename 前后、ready 提交前注入故障——验证不出现"缺文件的成功记录"、不丢弃可恢复产物、不覆盖历史导出物；
- `migrate-db --check` 逻辑在 SQLite 自测。

### 15.3 离线守卫与冒烟

- 父进程 socket 屏蔽**不作用于子进程**：子进程测试经 `tests/child_guard.py` wrapper 先装同等屏蔽再调 CLI 入口；未覆盖范围（真实网络断开依赖运行环境）在测试文档明确记录，不宣称全环境覆盖；
- **安装后冒烟**：构建 wheel → 临时 venv 安装（非 editable）→ 验证 `src/brflow/storage/migrations/` 迁移资源随包 → 从仓库外临时 cwd 以 `BRFLOW_DATA_ROOT=<tmp>` 执行 init→import→run→approve→export→query 全链，不依赖源码仓库工作目录。

### 15.4 测试纪律

交付记录严格区分"计划执行 / 实际执行 / 实际通过"；报告只写实际运行过的命令与真实结果。

## 16. 里程碑与交付

### 16.1 里程碑

- **M0（本轮）**：spec 定稿并**定向提交**。当前目录已是 git 仓库（master 无提交，现有文件全部未跟踪），无需 init。本次提交清单（明确列出，不用 `git add .`，历史调研材料暂不入库、留用户决定）：`.gitignore`、`AGENTS.md`、`docs/OpenCode启动Prompt-知识建设Agent.md`、`docs/superpowers/specs/2026-10-23-brflow-agent-design.md`。
- **M1**：writing-plans 出实施计划 → 用户选择执行方式（本会话内联 / subagent）。
- **M2**：feature 分支实现 P0 → 全部测试 + 真实运行一次完整示例 → 按约定评审流程合入 master。
- **基础目标（2026-10-30 前）**：P0 全量交付。
- **冲刺目标（依赖具备后，非已完成成果）**：P1 真实解析+视觉模型；P2 RAGFlow v0.24.0 测试库实测发布；P3 检索接口+Clingo+HTTP；P4 中台 SDK prepare/launch。

### 16.2 P0 Definition of Done

1. 可运行 `src/brflow` + `pyproject.toml`（brflow-agent）+ 随包 Alembic 迁移；
2. `examples/` 虚构样例（正常+异常路径）；
3. CLI 中文使用说明：独立文档 `docs/brflow-使用说明.md`，README 加链接；
4. 审核报告样例（HTML/MD/JSON）+ 知识对象包样例；
5. Skill 草案（实核格式）；
6. `contracts/sdk_http.md` + 契约测试；
7. 全部测试通过 + 实际运行记录（真实命令与输出）；
8. 复用清单（对 EvalHub 的借鉴点、来源路径、"仅参考未复制代码"声明）；
9. `docs/业务数据与规程待确认.md`（§18）；
10. 后续计划（基础目标/冲刺目标）+ 交付说明（改了什么、如何启动、哪些验证实际通过、哪些是模拟、下一阶段缺什么模型与接口条件）。

## 17. 决策记录

| # | 决策 | 理由 |
|---|---|---|
| D1 | 不建"四大地基"式架构 | §1.1；AGENTS.md 机制以模块清单落地 |
| D2 | 方案 A：CLI+关系库唯一状态源+Protocol 适配器+手写状态机 | 用户确认，附加 MySQL 演进 6 约束 |
| D3 | ORM=SQLAlchemy 2.x + Alembic | 双方言成熟度与迁移标准；边界靠分层保证 |
| D4 | P0 图片=资产+理解记录，不设 image 对象类型 | 避免过早设计发布粒度；接口可扩展 |
| D5 | 样例"图片"用 SVG 占位 | 零依赖、离线可展示；能力边界已声明（§14.1） |
| D6 | 批准绑定 (object, version, content_hash) 三元组 | 版本稳定与审计可溯；历史批准保留但不授权新内容 |
| D7 | 事件表触发器+哈希链=防误改措施 | 非绝对防篡改、非合规认证（§5.7） |
| D8 | 查询 preview/formal 双态 | P0 无发布，防 approved 冒充 published（§10.1） |
| D9 | 契约测试走真实查询核心（进程内） | 防止"Mock 返回预设 JSON"式假测试（§12） |
| D10 | 手写状态机，LangGraph 留真实工作流阶段评估 | 启动 Prompt 明示；迁移点在 pipeline 层 |

## 18. 待确认清单（写入 `docs/业务数据与规程待确认.md`，不阻塞 P0）

已确认：临床研发行业背景（与测评中台同行业）。
待确认：①实际业务与产品范围；②使用者及权限模型；③资料与数据类别、盲态分级；④允许的模型/日志服务与出域边界；⑤适用内部规程与审批负责人。真实资料使用授权确认前，开发与演示仅用虚构资料。

## 19. 后续阶段（仅计划，本轮不实施）

- **P1**：真实 PDF/DOCX/图片解析 + 获准的视觉模型（单独配置，不复用编程模型凭据）；累计 Token/耗时/失败记录；格式支持按真实端点验证。
- **P2**：人工确认完善 + 发布到明确指定的 RAGFlow v0.24.0 隔离测试 dataset；实测 API 字段与重复发布行为；发布前展示目标 dataset 与对象版本并取得该批次明确批准。
- **P3**：真实检索结果与 chunk/对象映射；单步/全流程/去重；Clingo 所需 HTTP/MCP 接口；轻量 sdk_http 只读检索测评接口（formal 规则，只读无副作用）。
- **P4**：复用独立 evalhub-client SDK 完成指定目标 prepare/launch；新集 pending 交中台现有流程，不绕过审批。
