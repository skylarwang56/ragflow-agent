# BR flow P0 交付说明（delivery notes）

日期：2026-10-26。分支：`feature/brflow-p0`。本文记录 P0（Task 0–Task 20）交付时的**已知遗留与边界**，是验收与后续（P1）排期的依据。遵循 AGENTS.md §7：区分"计划执行/实际执行/实际通过"，不宣称无基线的"提升"，不宣称生产合规。

**总声明**：P0 为模拟链路（SIMULATED）。解析/视觉/文本整理为模拟适配器；无真实模型调用；未接入 RAGFlow（兼容目标 v0.24.0 的适配属后续阶段）；无发布通道（`publish` 为 P2+ 预留，formal 查询恒空集+原因）。测试全离线（父进程+子进程 socket 屏蔽）。

---

## 1. 遗留与边界清单（逐项）

### 1.1 migrate-db --check 范围收敛为 P1

- 计划/spec 语义（spec §5.2）：`--check` 提供"全量逻辑导出 + 逐对象哈希复核"自测。
- 实际出货（T18 评审裁定，条件性遗留）：`--check` 收敛为**迁移版本三态检查**（未初始化/落后/一致，`src/brflow/diagnostics/migrate_check.py`），CLI 附加"SQLite 自测，不代表 MySQL 兼容"声明。
- 全量逻辑导出+逐对象 content_hash 复核收敛为 **P1**。依据：`docs/` 计划文档 Task 18 简报与 `migrate_check.py` 模块 docstring 的偏离注明。

### 1.2 审核报告 findings 未按 ACL 过滤（P1 决策项）

- T14 评审裁决 b：`export report` 当前按任务输出 findings，**未按查看者资源 ACL 过滤**；有 viewer 角色即可看到任务全部发现（对象级内容仍按 ACL 过滤，`test_report_filters_objects_beyond_acl` 覆盖对象部分）。
- 决策项：findings 的 evidence 是否需要资源级过滤（可能与"审核透明度"冲突），P1 决策。
- R5 补记（2026-10-27）：draft 配对类 finding（VERSION_CONFLICT/DUPLICATE_CANDIDATE，主体 `draft[i]~draft[j]` 不落库、无资源标签可核）的 evidence 标题对受限身份可见——属本条 findings 读取侧 ACL 决策范围，P1 与 findings 过滤一并处理（见下条 F1 补记：写路径已全部拒绝收口）。
- F1 补记（2026-10-27，外部复核推翻 R5 的"draft 配对放行"裁决）：消解阻断 finding 正是任务批准的闸门，属**写权限绕过**——draft 配对分支的放行已移除；`_ensure_finding_subject_visible` 经 finding.task_id 读任务 stage_results 的 text 阶段草稿（含 access_labels），**配对两个草稿的标签都必须过 ensure_visible**，任一步不可解析（stage_results 缺失/无草稿条目/索引越界/标签缺失）→ PermissionDeniedError 默认拒绝。断链长期方案（finding 生成时持久化配对资源映射，不依赖 stage_results 现有结构）记 P1。测试 `tests/unit/test_fix_wp2.py` F1 三例（受限拒绝 + 对照可消解 + 伪造越界主体默认拒绝）。

### 1.3 验收案例映射的两处说明

- **案例 J"导出后修订字节比对"**：由 T15 不可变测试组替代覆盖（`tests/unit/test_export_package.py::test_idempotent_reuse_and_hash_recheck`、快照 manifest 哈希不变断言），映射说明而非直测；e2e 侧 `test_case_j_audit_tamper_detected_and_doctor` 覆盖"导出后修订 → 历史快照 manifest 字节不变 + audit verify"。
- **案例 G"流程对象自身不可见"子句无测试（backlog）**：spec 案例 G 的"结构受限→只说明无法提供"中，"流程对象本身对查询者不可见"的场景（整个流程无权限，而非展开中单个步骤无权限）P0 无独立测试；已记 backlog。

### 1.4 导出角色门禁与 spec §11.1 字面的差异

- spec §11.1 字面：admin=导出。
- 实际出货（T14/T15 决策）：`export report` = **viewer+**（报告是只读审核产物，不推进状态）；`export package` = **reviewer+**（对象包接近发布物料，从紧）。代码：`src/brflow/export/report.py`、`package.py` 的 `require_role`；e2e `test_full_chain_happy_path`（bob=reviewer 导报告、alice=admin 导包）。

### 1.5 修订获批后的导出 scope 语义（R7 已取代 v1 出货边界）与 ingest 卫生（P1）

- **R7 联动（2026-10-27 落地，取代 T17 的 v1 出货边界）**：批准修订版本时，若 pending_review 任务的 scope 含同对象更旧版本（rejected/needs_context/approved 均可），自动将该条目替换为获批版本（CAS 条件写 + `scope_replaced` 审计事件，old/new 可追溯），随后按新 scope 重算任务状态——reject→edit→approve→export 与补上下文（needs_context）修订闭环均可达 approved，不再按废弃的 v1 出货。CAS 3 次未命中（并发窗口下任务已非 pending_review 或 scope 已变）则静默放弃，由后续批准的幂等回放再收敛。控制点是人工对新版本的批准（AGENTS.md §3），无独立调范围入口；幂等（scope 已是同/新版本不重复替换/记事件）；历史版本与 flow_steps 关系锁定不回改（流程仍钉住旧步骤版本）。代码：`src/brflow/review/service.py` `_replace_scope_on_revision_approval`、`src/brflow/storage/repo.py` `replace_scope_entry_in_conn`；测试 `tests/unit/test_fix_wp3.py`。
- **导出闭包校验（F2，2026-10-27 落地，实现本条原 P1 待办的拒绝变体）**：导出业务清单组装阶段，对范围内每个流程版本的每条关系行，校验引用的 (step_object_id, step_version) 在导出对象集内**且**通过"状态+记录"双查有效批准；任一不满足 → ExportInconsistentError（中文指名流程/步骤/原因，提示"请修订流程引用并批准后重试"），先于快照落库（failed attempt 留痕）。不静默改写历史流程关系（修订流程引用并批准后才可导出）。已知限制：scope_override 为 {object_id: version} 单版本映射，**同一对象两个版本无法同包闭包自动打包**——引用已驳回旧版本的流程必须人工改钉新版本并批准；多版本闭包自动打包记 P1。测试 `tests/unit/test_fix_wp3.py` reject→revise→approve→导出被拒→revise_flow 重钉→导出闭环。
- **迁移 0002（F3，2026-10-27）**：为已应用 0001 的旧库补 audit_events.prev_hash 唯一约束（R4 保护此前仅对新建库生效）。SQLite 不支持 `ADD CONSTRAINT`、`CREATE UNIQUE INDEX` 在 SQLAlchemy 反射中与新建库的内联约束不一致，故按标准流程以当前 metadata 重建表（staging → 复制数据 → 换名 → 重建追加-only 触发器）。原子性按 pysqlite 实测订正（复审）：staging 建表属 DDL autocommit、**不随** alembic 事务回滚，失败仅可能残留**空** `audit_events_new`（建表前 `DROP TABLE IF EXISTS` 自愈，重试升级即清理）；自数据复制起失败整体回滚，旧表/数据/触发器任何失败路径下完好。**停写窗口**：重建期间持有 SQLite 写锁、并发写入受阻，升级应在停写窗口执行（P0 单机影响有限，P2+ MySQL 另行设计）。历史数据 prev 重复 → 建表前预检显式拒绝（中文明确错误），版本停在 0001、原数据未动。新建库已含约束，幂等跳过。`test_schema.py`/`test_diagnostics.py` 迁移版本断言改动态（原 §1.7 backlog 硬编码项已清）。测试 `tests/unit/test_fix_migration.py` 四例（含残留 staging 自愈）。
- ingest 的 `asset_ref` 未净化、资产 `rel_path` 允许绝对路径（P1 卫生项）：P0 输入为受控样例，未做路径规范化/白名单校验。

### 1.6 记录与事务的已知局限（P0 接受）

- **文本整理阶段无 adapter_calls 记录**（T11）：模拟文本整理不走适配器调用记录，Token/耗时追溯在该阶段为空（真实模型接入 P1 时补齐）。
- **transition 与审计事件分属两事务的崩溃窗口**（T7 评审记录，P0 接受）：任务状态提交与审计事件写入非同一事务，极端崩溃下可能出现"状态已变、事件缺失"窗口；P0 接受，P1 评估合并事务。
- **check_flow_completeness 同步骤多版本 locked 折叠局限**（T9 签名）：同一流程内同一步骤存在多个已批准版本时，完整性检查按折叠处理，不区分"流程应锁定哪个版本"的场景。
- **formal 模式按资源 ACL 过滤待 P1**（T16/T19）：P0 formal 恒空集，ACL 过滤逻辑在 formal 路径未生效（无内容可过滤）；P1 formal 有内容时必须补资源级过滤。

### 1.7 探针依据指针与小改进 backlog

- `tests/unit/test_diagnostics.py` 的损坏注入探针（翻转 DB 字节）记录在**测试 docstring/注释**中，提交正文未单独说明——以测试文件为准。
- 小改进 backlog：`doctor` 对 `head_revision` 异常无设防；迁移版本断言硬编码 `"0001"` 一项**已修**（F3：`test_schema.py`/`test_diagnostics.py` 改动态取 head/库内 current）。

### 1.7a 整分支终审补记（2026-10-26，均不阻塞合入）

- **`rowid` 方言耦合（4 处）**：`repo.py` ×3、`package.py` ×1 的 `ORDER BY rowid` 为 SQLite 专有（均有同秒排序稳定性的代码内理由），与 spec §5.6 方言纪律有张力；P1 建议改显式自增列或迁移时逐一适配。
- **`Store.update_task` 潜在旁路**：整行无条件更新（含 status），生产代码零调用、仅测试 roundtrip 使用；已在 docstring 标注"业务状态一律走状态机"。P1 可考虑从 Protocol 移除。
- **`transition()` 与事件分属两事务**：docstring 已更正为如实描述（本提交）；同事务方向见 §1.6(b)。
- **spec §16 DoD 第 4 项"报告/包样例"未入库**：以使用说明 §7 真实运行记录 + 测试产物替代，未单独落 `examples/` 样例文件。
- **spec §15.3 wheel 安装冒烟未留记录**：终审已人工构建 wheel 复核（migrations 与 contracts 资源确实随包，§5.2"随包分发"实质成立）；建议 P1 补可重复冒烟脚本。
- **package 导出资源级 ACL 待 P1 决策**：当前仅角色门禁（计划如此）；P1 formal 有内容时与 §1.2 findings ACL 一并决策。

### 1.8 Task 20 交付期修复（笔误级，注明）

- **缺陷**：`brflow query --mode formal`（文本输出）崩溃裸 traceback（`KeyError: 'mode'`）——`_formal_result()`（`src/brflow/query/service.py`）不含 `mode` 键，CLI 渲染分支（`src/brflow/cli.py::_render_query`）却取 `result['mode']`。JSON 输出路径不受影响；单测只覆盖 service 层，e2e 未跑过 formal 文本渲染，故此前未发现。
- **修复**：渲染分支固定输出 `模式：formal`（一行，不改 service 返回形状、不影响契约测试）。**回归测试**：`tests/e2e/test_cli_core.py::test_query_formal_text_render_empty_with_reason`。
- 本项为"文档验证中发现的笔误级问题"，按纪律允许修复并在此注明；除此之外未改任何业务代码。

## 2. 交付物清单

| 交付物 | 路径 |
|---|---|
| Skill 草案 | `skills/brflow/SKILL.md`、`skills/brflow/references/commands.md` |
| 使用说明（含实际运行记录） | `docs/brflow-使用说明.md` |
| 复用清单（对测评中台的借鉴与边界） | `docs/brflow-复用清单.md` |
| 业务数据与规程待确认 | `docs/业务数据与规程待确认.md` |
| 本交付说明 | `docs/brflow-交付说明.md` |
| Skill/文档自检测试 | `tests/unit/test_skill_draft.py` |

## 3. Skill 格式实核记录（计划 Task 20 Step 1）

对照本机 OpenCode 已安装技能（3 个样例）核实 frontmatter 约定：

- `C:\Users\SH-PC-000123\.config\opencode\skills\agent-reach\SKILL.md`：`name` + 折叠块 `description: >`；
- `...\frontend-design\SKILL.md`：`name` + 单行 `description`；
- `C:\Users\SH-PC-000123\.cache\opencode\npm\git-superpowers-*\node_modules\superpowers\skills\brainstorming\SKILL.md`：`name` + 引号单行 `description`。

本草案取：`---` 包裹、`name: brflow`（与目录同名）、`description` 单行（≤1024 字符，含触发场景），正文含触发条件/硬性规则/失败处理/安装状态。`tests/unit/test_skill_draft.py` 固化上述断言。

## 4. README 说明（与计划的偏离）

计划 Task 20 Step 6 要求向根目录 `README.md` 追加"开发中组件"一节。**实际未执行**：仓库根目录现存 `README.md` 为 untracked 的历史调研材料（非本项目交付物），按任务纪律不覆盖、不提交。替代：交付文档均按计划路径落在 `docs/`，入口为 `docs/brflow-使用说明.md`。

## 5. 验收重跑记录（摘要）

验收案例 A–K 于交付日全量重跑（真实执行，非引用历史结果），映射与逐项结果见提交说明与下表（测试名均为真实执行的 pytest node id）：

| 案例 | 映射测试（真实重跑） | 结果 |
|---|---|---|
| A OCR/视觉冲突→人工 | `test_checkers.py::test_conflict_and_missing_context`、`test_runner.py::test_run_conflict_path_blocks_with_findings` | passed |
| B 正常导入审核 | `test_runner.py::test_run_normal_path_to_pending_review`、`test_review_service.py::test_approve_binds_triple_and_idempotent`、`test_cli_core.py::test_full_chain_happy_path` | passed |
| C 共享步骤双位置/去重 | `test_examples.py::test_demo_payload_structure`、`test_query_service.py::test_flow_ordered_full_and_dedup`、`test_query_service.py::test_step_focus_with_related_flows` | passed |
| D 高相似不同条件不误合并 | `test_checkers.py::test_duplicate_candidate_vs_version_conflict` | passed |
| E 无上下文→needs_context | 同案例 A 两条（含 needs_context 断言） | passed |
| F 中断续跑/接管 | `test_runner.py::test_interrupt_then_resume_only_pending_items`、`test_runner.py::test_resume_after_takeover_rejects_old_executor`、`test_state_machine.py::test_orphan_takeover_rejects_old_executor` | passed |
| G 受限流程 ACL | `test_auth.py::test_default_deny_matrix`、`test_query_service.py::test_acl_placeholder_and_denial`、`test_cases_gij.py::test_case_g_permission_cli` | passed |
| H 版本锁定 | `test_query_service.py::test_version_lock_after_revision` | passed |
| I 中断恢复 e2e（按 T18 重定义） | `test_cases_gij.py::test_case_i_interrupted_run_resumes_from_checkpoint` | passed |
| J 审计链 | `test_cases_gij.py::test_case_j_audit_tamper_detected_and_doctor`、`test_audit.py::test_verify_detects_broken_link_from_manual_insert`、`test_diagnostics.py::test_doctor_detects_broken_audit_chain` | passed |
| K formal/preview 契约 | `test_query_service.py::test_formal_empty_with_reason`、`tests/contract/test_contract_handler.py`（8 条） | passed |

全量：`python -m pytest -q` → 148 passed（交付日最终数字，含新增 4 条：skill/文档自检 3 条 + formal 渲染回归 1 条）。

> 声明：以上为**离线模拟链路**验证；真实模型调用、RAGFlow 测试库验证、Clingo 端到端验证均**未执行**（后续阶段范畴）。
