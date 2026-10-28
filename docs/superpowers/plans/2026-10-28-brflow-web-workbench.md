# BR flow 浏览器工作台 + 真实 DOCX 解析 + 整理文档导出 实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 按用户 2026-10-28 启动 Prompt（`docs/1.1.0.0/OpenCode启动Prompt-浏览器操作与文档交付.md`，用户已确认为本轮需求基线），交付：中文轻量浏览器工作台（上传与任务 / 原资料与结果对照检查 / 整理文档下载三区域）+ 真实 DOCX 本地解析（吸收 P1 批次 2 的 DOCX 部分）+ 免批准的整理文档 DOCX 导出新通道 + Windows 双击启动 + Docker Compose。实际实现并验证，不交付静态方案。

**Architecture:** 复用 P0/P1 全部既有扩展点：`adapters/localparse`（新）在导入期做真实 DOCX 解析（设计决策 D1 同 P1 计划），产出与 P0 同构载荷；任务管线 parse→vision→text→checks 不改形；检查编辑走新 `review/workbench.py`（新版本 + scope 受控替换，不依赖"修订获批才生效"）；整理文档导出为新 `export/organized_docx.py`（快照 kind="docx"，复用文件完成协议，不推进任务状态、不要求批准）；Web 层为 FastAPI 薄适配（`web/`），业务规则全部落在 service 层，CLI 保留不变。

**Tech Stack:** Python ≥3.12（本机 3.14.7）；新增 runtime 依赖：python-docx 1.2.0、fastapi 0.141.1、uvicorn 0.52.4、python-multipart 0.0.32（本机已装，实际版本冻结进 pyproject 下限）；dev 增 httpx（TestClient）。

**Spec:**
- 用户启动 Prompt（本文件头部路径）——产品需求优先级最高
- 根目录 `AGENTS.md`（§2 事实边界、§3 知识对象规则、§5 模型/任务状态、§6 数据边界、§9 版本、§10 分支、§11 编码纪律）
- `docs/superpowers/plans/2026-10-28-brflow-p1-real-parsing.md`（批次 2 的 DOCX 部分并入本计划；其中旧审核/对象包/发布范围以新需求为准；PDF 解析仍留 P1 批次 2 待办）

## Global Constraints（承接 P1 计划 + 本轮新决定）

- 只处理虚构/测试资料：Web 上传必须显式声明"虚构/测试资料"（映射 P1 D2 的 `--fictional` 程序强制边界），缺失即拒绝；不扫描本机业务资料。
- 权限默认拒绝不豁免：web 操作者来自受控配置（`BRFLOW_WEB_ACTOR`，须为 identities.json 已配置身份），不做身份下拉框；资源 ACL、路径边界全部沿用。
- 引用一致性双查：新文档导出通道校验 (对象,版本) 存在性 + 关系/图片引用一致性 + 权限 + 文件完整性；**不要求批准记录，不伪造批准，不后台 auto-approve**；旧 package 通道批准门槛原样保留。
- 检查编辑后的新结果即任务当前有效结果（scope 表达），可再次导出；新版本 review_state 诚实为 pending_review，不谎报 approved/published。
- 页面明确标注各阶段真实/模拟状态：解析=真实（本地 DOCX 确定性解析）、视觉=模拟、文本划分=确定性规则（无模型语义理解，批次 3 授权后替换）；不静默回退冒充真实。
- 服务监听回环地址；Host/Origin 校验；上传大小/扩展名/魔数限制；资产访问仅经登记 rel_path。
- 修改表结构必须回答存量库（当前设计无新迁移：scope JSON + export_snapshots.kind 自由字符串足以承载；如实施中被迫加列，按 §11.3 出迁移 0004 并配升级/拒绝测试）。
- 版本：1.0.0.1 → **1.1.0.0**（pyproject 与 `src/brflow/__init__.py` 同步）；`docs/1.1.0.0/` 增补本轮文档；历史目录不改写。
- 测试离线守卫沿用（socket 屏蔽）；TestClient 走 ASGI 内存传输不触网。
- 修缺陷必配永久测试（先红后绿）；测试数字写真实结果。

## 批次总览（每批完成即提交，全部离线可测）

| 批次 | 内容 | 关键产出 |
|---|---|---|
| W1 | 真实 DOCX 解析 + ingest 演进 + 虚构样例生成脚本 | `adapters/localparse/`、`pipeline/ingest.py` 演进、`tools/make_samples.py`、examples/p1 样例、单测 |
| W2 | 检查工作台编辑服务（编辑/拆分/合并/流程排序） | `review/workbench.py`、Store scope 泛化 CAS、单测 |
| W3 | 整理文档 DOCX 导出 | `export/organized_docx.py`、单测 |
| W4 | Web 服务（FastAPI）+ 三区域前端 | `web/` 包 + static、TestClient 测试 |
| W5 | 启动器 + Docker Compose + 版本提升 + 文档回写 | bat、compose、pyproject 1.1.0.0、AGENTS/架构/使用说明/1.1.0.0 文档 |
| W6 | 全量回归 + 浏览器实测走查 + 交付说明（真实数字） | pytest 全量、浏览器截图、交付说明 |

---

## 批次 W1：真实 DOCX 解析

**Files:**
- Create: `src/brflow/adapters/localparse/__init__.py`、`src/brflow/adapters/localparse/docx_parser.py`
- Modify: `src/brflow/pipeline/ingest.py`（扩展名分派 + fictional 强制 + 源文件资产保留）
- Modify: `src/brflow/cli.py`（import-docs 支持 .docx + `--fictional`）
- Create: `tools/make_samples.py`（虚构 DOCX 生成脚本，可重复运行）；产物 `examples/p1/fictional_manual.docx`（两级标题+段落+2 张 PNG+表格）
- Test: `tests/unit/test_localparse_docx.py`、`tests/unit/test_ingest_docx.py`、扩展 `tests/unit/test_runner_real_payload.py`

**Interfaces:**
- `build_payload(source: Path) -> dict`：返回 P0 同构载荷
  `{"simulated": False, "document": {...}, "sections": [{"id","heading","level","text","context"}], "images": [{"asset_ref","section_id","ocr_text"(若图内 alt/文件名可给则为空并如实),"vision_description"留空,"source_locator":{"type":"docx_paragraph","paragraph_index":N,"heading_path":[...]},"access_labels":["general"]}], "proposed_objects": [...确定性规则划分...], "provenance": {"parser":"localparse-docx","parser_version":"1.1.0","library":"python-docx","library_version":"..."}}`
- locator 约定：`{"type":"docx_paragraph","paragraph_index":N,"heading_path":[...]}`；对象 SourceRef.locator 直接承载。
- 确定性划分规则（无模型，页面如实标注）：Heading 段 → section 对象；正文段落归入最近 heading；步骤模式段落（`步骤\d+`/`第N步`/`\d+[\.、]`）→ step 对象；同一 heading 下 step≥2 → 该 section 升级为 process 并按文档顺序 relations。
- DOCX 内嵌图片：zip 内路径规范化（拒绝 `../`、绝对路径、盘符），扩展名+魔数白名单（png/jpeg/gif/bmp），blob 直接入库为 REAL 资产；损坏 zip → ArtifactError 且无半批写入。

- [ ] Task 1.1 样例生成脚本 + 虚构 DOCX 产物
- [ ] Task 1.2 build_payload 失败测试（损坏/越界图片条目/正常解析断言）→ 实现 → 通过
- [ ] Task 1.3 ingest .docx 路径失败测试（无 fictional 拒绝、损坏无半批写入、正常导入 simulated=False + 源文件资产 + provenance）→ 实现 → 通过
- [ ] Task 1.4 CLI `--fictional` + runner 真实载荷全链单测（task run → 草稿 locator/excerpt_hash 断言）→ 全量回归

## 批次 W2：检查工作台编辑服务

**Files:**
- Create: `src/brflow/review/workbench.py`
- Modify: `src/brflow/storage/repo.py`（`replace_scope_entry_in_conn` 增加受控的 `require_status` 参数——默认值保持旧行为；新增 `replace_scope_entries_in_conn` 多条目原子替换）
- Test: `tests/unit/test_workbench_edit.py`、`test_workbench_split_merge.py`、`test_workbench_reorder.py`

**Interfaces（全部在同一事务内完成：新版本落库 + 关系重写 + scope CAS 替换 + 审计事件）：**
- `apply_object_edit(store, engine, actor, task_id, obj_id, base_version, *, title=哨兵, body=哨兵, image_refs=哨兵) -> ObjectVersion`
  - 守卫：任务 scope 含 (obj_id→base_version)；任务状态 ∈ {pending_review, approved, exported}（processing/new/failed 拒绝编辑）；角色 reviewer/admin + 资源可见；image_refs 修改时保留校验资产存在。
  - 新版本 review_state=pending_review（诚实）；scope CAS 替换为 (obj_id→new_version)；事件 `workbench_edit_applied`（含 base→new、task_id、不涉及内容正文）。
  - process 对象：复制全部步骤关系到新 flow_version 并计入 content_hash（同 edit_draft R2 口径）。
- `split_object(store, engine, actor, task_id, obj_id, base_version, *, body_head: str, body_tail: str, head_title: str, tail_title: str, head_image_refs: list[str]) -> tuple[ObjectVersion, ObjectVersion]`
  - 来源继承（两个新对象都带原 source_refs，来源不丢失）；scope 移除旧对象加入两个新对象；引用旧步骤的 scope 内流程全部升版（复制关系替换引用，position 保持流程局部序）。
- `merge_objects(store, engine, actor, task_id, first: tuple[obj_id, base_version], second: tuple[obj_id, base_version], *, title: str) -> ObjectVersion`
  - body 顺序拼接（先对象在前，显式分隔）、图片并集、来源并集、applicability 冲突时不合并条件只保留双方原文（不编造）；scope 替换同上；流程引用联动。
- `reorder_flow_steps(store, engine, actor, task_id, flow_id, base_version, step_object_ids: list[str]) -> ObjectVersion`
  - 校验步骤集合与现关系一致（只能重排不能增删——增删走拆分/合并/后续功能）；生成新 flow_version；scope relations 条目替换；步骤自身版本不动（顺序属流程关系，不改共享步骤全局序号）。

- [ ] Task 2.1 编辑失败测试（base_version 冲突 / 状态守卫 / 权限 / 图片缺失）→ 实现 → 通过
- [ ] Task 2.2 process 编辑复制关系 + scope CAS + 事件断言 → 通过
- [ ] Task 2.3 拆分/合并（新对象、来源图片保留、流程引用联动、旧 flow_steps 行锁定不改）→ 通过
- [ ] Task 2.4 流程重排（新流程版本、共享步骤双流程上下文不变、不同版本不误合并）→ 通过 + 全量回归

## 批次 W3：整理文档 DOCX 导出

**Files:**
- Create: `src/brflow/export/organized_docx.py`
- Test: `tests/unit/test_export_docx.py`

**Interfaces:**
- `export_organized_docx(store, engine, actor, task_id) -> dict`（快照行）
  - 校验（按顺序聚合报错，指名道姓）：任务 scope 非空；逐 (obj,version) 存在 + 资源可见；图片资产存在 + rel_path 落在 assets_dir 内 + 哈希一致；每个流程关系步骤引用都在 scope 内（闭包完整，缺失 → ExportInconsistentError）。**不检查批准记录；不推进任务状态。**
  - 文档结构：文档标题（来源文件名 + "整理文档"）→ 每流程 Heading1（标题/正文/适用条件段落）→ 每步骤 Heading2（正文；适用条件；图片 add_picture 宽 5in + 图注（视觉描述或"图 N"；来源简注"来源：文件名 · 标题路径"）；非 png/jpeg/gif/bmp 图片 → 图注占位并注明文件名，不假装嵌入）→ 剩余 section 对象归"其他内容"章。
  - 共享步骤在每个流程中完整呈现（同一对象版本数据源，不因去重删上下文）；不同版本/冲突内容按 scope 各自呈现（不合并）。
  - 快照：`export_snapshots` kind="docx"，manifest 含 scope 快照（object_versions/relations 映射）+ 文档清单 + 文件名，`business_hash` 剔除时间戳；`write_artifact` 单文件协议（事务A→tmp→原子替换→回读→事务B ready）；每次导出新快照新目录，不覆盖历史。
- Store 辅助：`snapshots_for_task` 已有（kind 参数）；无需新方法（待实现确认）。

- [ ] Task 3.1 失败测试（无批准成功导出 + 引用缺失拒绝 + 权限拒绝）→ 实现 → 通过
- [ ] Task 3.2 文档内容断言（python-docx 回读：标题层级/段落/表格/图片数/图注/中文）+ SVG 占位 → 通过
- [ ] Task 3.3 快照绑定（scope 版本映射、business_hash 幂等语义、重复导出不覆盖、prepare 崩溃恢复不假 ready）→ 通过 + 全量回归

## 批次 W4：Web 服务与前端

**Files:**
- Create: `src/brflow/web/__init__.py`、`app.py`、`schemas.py`、`tasks.py`（TaskManager）、`routes.py`、`__main__.py`
- Create: `src/brflow/web/static/index.html`、`app.js`、`style.css`（vanilla，无 CDN，中文）
- Create: `src/brflow/web/demo/`（演示载荷 JSON + SVG 资产，包数据；复制自 examples/demo 并注明来源）
- Modify: `src/brflow/config.py`（`web_actor: str = "alice"`、`web_host: str = "127.0.0.1"`、`web_port: int = 8765`、`upload_max_mb: int = 20`）
- Modify: `src/brflow/storage/db.py`（connect hook 加 `PRAGMA busy_timeout=5000`——web 多线程写锁保护，注明理由）
- Modify: `pyproject.toml`（package-data：web static/demo）

**路由（全部走 service 层；sync def 线程池执行）：**
- `GET /api/capabilities`：格式/大小限制/处理模式（真实解析/模拟视觉/规则划分）/操作者/演示入口说明
- `POST /api/uploads`（multipart：file + fictional 声明）：大小/扩展名/魔数校验 → uploads/ 哈希命名保存 → ingest → {doc_id, filename, simulated}
- `GET /api/documents`、`POST /api/tasks`（doc_ids）、`GET /api/tasks`、`GET /api/tasks/{id}`（状态/checkpoint 真实阶段/失败原因/config_snapshot 模拟标记）
- `POST /api/tasks/{id}/run`（TaskManager 后台线程；重复点击 → 409 已在运行）、`POST /api/tasks/{id}/continue`（中断任务显式续跑）
- `GET /api/tasks/{id}/result`：对照检查数据（来源 sections/images × scope 对象卡片 + 流程顺序 + findings 摘要）
- `GET /api/assets/{asset_id}`：登记 rel_path 校验（assets_dir 内）+ 可见性 → FileResponse
- `PATCH /api/tasks/{tid}/objects/{oid}`、`POST .../split`、`POST .../merge`、`POST .../flows/{fid}/reorder` → workbench 服务
- `POST /api/tasks/{tid}/export-docx` → organized_docx；`GET /api/tasks/{tid}/exports`；`GET /api/exports/{sid}/download`（ready 校验）
- `POST /api/demo/task`：内置演示载荷 → 模拟任务（响应/UI 显著标记 SIMULATED）
- `GET /api/health`
- 安全：中间件校验 Host 必须为本机回环（DNS rebinding 防护）；Origin 存在时必须同源；写操作全部要求已配置 actor；错误 → JSON 中文消息（BrflowError 映射 4xx，未知 500 不泄栈）。
- TaskManager：进程内 {task_id: threading.Thread} 登记；启动时不对 processing 自动接管，任务列表标注"中断（服务上次运行未完成），可点击继续"；继续=用户显式动作（acquire 接管语义 + run_token 条件写防双执行）。

**前端三区域（单页 Tab）：**
1. 上传与任务：拖拽/选择上传（.docx/.json）+ 虚构声明勾选（必选）→ 任务列表（状态徽章/阶段进度（checkpoint 真实项）/失败原因/运行·继续·重试按钮）→ 演示模式独立区块（显著警示样式）
2. 对照检查：任务选择 → 左（来源 sections 文字+图片，按文档序）右（对象卡片：process 含步骤序、step/section；标题/类型/正文/配图/来源位置/状态徽章）→ 点卡片定位来源（滚动+高亮）、点图片放大（lightbox）→ 编辑（标题/正文/配图勾选）、拆分（按正文分段+图片归属）、合并（多选）、流程步骤上移/下移 → 保存即落库刷新；findings 提示条（重复候选/图文冲突/缺上下文，不阻断下载）
3. 整理文档下载：任务选择 + "下载整理文档"主按钮 + 导出历史（文件名/时间/状态/下载）

- [ ] Task 4.1 app 骨架 + capabilities/health + Host 校验测试
- [ ] Task 4.2 上传/文档/任务/运行/继续 API + TaskManager 测试（TestClient 轮询）
- [ ] Task 4.3 result 视图 + 编辑/拆分/合并/重排 API 测试（含伪造操作者/不可见资源拒绝）
- [ ] Task 4.4 导出/下载 API + 路径穿越/未 ready 拒绝测试
- [ ] Task 4.5 演示模式 API + 前端三区域页面
- [ ] Task 4.6 TestClient 全链回归 + CLI 关键路径回归（不退化）

## 批次 W5：启动器 / Docker / 版本 / 文档

- [ ] Task 5.1 `scripts/启动BR工作台.bat`（UTF-8 代码页、检查 python/brflow 安装、检查端口、启动 `python -m brflow.web`、轮询 /api/health 后 start 浏览器、失败 pause 不闪退、窗口说明=停止方式）；未安装时打印首次安装说明（如实）
- [ ] Task 5.2 Dockerfile 更新（新依赖、EXPOSE 8765、非 root、不带密钥/数据）+ `docker-compose.yml`（127.0.0.1 端口绑定、命名卷、healthcheck 用 /api/health、command 启 web）
- [ ] Task 5.3 版本 1.1.0.0（pyproject + `__init__`）
- [ ] Task 5.4 AGENTS.md 新决定补入（§1 范围：浏览器工作台/检查/整理文档下载；新旧通道边界；§9 当前版本）；`docs/产品模块架构说明.md` 回写；`docs/brflow-使用说明.md` 增工作台章节
- [ ] Task 5.5 `docs/1.1.0.0/`：需求实现方案-浏览器工作台.md、交付说明骨架、Docker/部署说明（以实测为准）

## 批次 W6：验证与交付

- [ ] Task 6.1 全量 pytest（真实数字记录）；先红后绿项列表
- [ ] Task 6.2 浏览器实测：启动器 → 上传虚构 DOCX → 任务运行 → 对照检查（定位/编辑/拆分/重排/刷新留存）→ 下载 DOCX → 文档工具回读核对（中文/表格/图注/图片/分页）；截图入 `docs/1.1.0.0/screenshots/`
- [ ] Task 6.3 Docker 构建 + 容器冒烟（能跑则实测记录；不能跑如实写明环境限制）
- [ ] Task 6.4 交付说明定稿（真实数字、已知限制、依赖项）+ 提交核对（只纳入本任务文件，不混入未跟踪历史材料）

## 已知限制（交付时如实声明）

- 视觉理解与文本语义划分仍为模拟/确定性规则（批次 3 等模型授权）；页面显著标注。
- PDF/扫描件不支持（明确提示，P1 批次 2 待办）。
- SVG 等不可嵌入图片在 DOCX 中以图注占位呈现（不假装嵌入）。
- 演示模式为模拟数据，独立入口显著标记，不冒充真实处理。
- 单人本机使用；局域网多人开放不在本轮范围。
