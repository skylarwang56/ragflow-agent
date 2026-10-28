# 核对记录：Docker 发布物、部署说明与真实 CLI（2026-10-28）

本记录是 P1 批次 1a 的交付物：对 v1.0.0.1 Docker 发布物、`docs/1.0.0.1/Docker部署说明.md` 与镜像内真实 CLI 做三方核对，**全部命令为当日实际执行**，输出为摘录（`obj_id`/`task_id` 等随机标识复现时数值不同）。历史目录 `docs/1.0.0.1/` 按版本纪律不改写；订正条目由 1.1.0.0 的部署说明吸收。

- 核对环境：Windows + Docker 29.9.1（daemon 运行中）；镜像 `better-rag-agent:1.0.0.1`。
- 镜像构建：`docker build -t better-rag-agent:1.0.0.1 .` 成功。本次构建全部层缓存命中（构建输入与 P0 交付时一致，内容寻址缓存证明镜像对应当前源码）；全新网络构建已在 P0 交付日实测（见 `docs/1.0.0.1/Docker部署说明.md` §1 与提交 `b12360f`）。构建日志：本计划工作区 `docker-build.log`。
- 核对数据卷：命名卷 `brflow-p1-verify`（验证后可删除）。

## 1. 实测结论：部署说明的三处失实（疑点 A 裁决）

| # | 部署说明原文 | 实际行为（实测 rc 与输出） | 结论 |
|---|---|---|---|
| A1 | §2"首次使用自动初始化库" | 全新卷上任何命令都不建库；`doctor` 输出"数据库不存在（请先运行 brflow init）" rc=1；与 `bootstrap.py`"只有 brflow init 能建库"一致 | **失实**：库只能 `brflow init` 显式创建 |
| A2 | §4.3"未初始化库时按设计报告'未初始化'而非异常退出码" | 未初始化时 `doctor` rc=**1**（逐项[失败]+总体"存在失败项"） | **失实**：报告未初始化但退出码为 1 |
| A3 | §3 将 `migrate-db` 标注为"初始化/升级数据库（首次必需）" | `migrate-db` 自述"迁移库检查（P0 仅 --check；结构升级用 brflow db upgrade）"，且**必需 `--as-user`**（admin）；缺参 rc=2。它既不初始化也不升级 | **失实**：migrate-db 是检查命令；初始化=init，升级=db upgrade |

**经实测修正的首次部署序列**（1.1.0.0 部署说明将按此重写）：

```bash
# 1) 诊断（可先跑；未初始化时 rc=1 属预期）
docker run --rm -v <vol>:/data better-rag-agent:1.0.0.1 doctor
# 2) 初始化新库 + 放置身份配置（identities 经只读挂载种子文件）
docker run --rm -v <vol>:/data -v <identities.json>:/mnt/identities.json:ro \
  better-rag-agent:1.0.0.1 init --identities /mnt/identities.json
# 3) 迁移版本检查（只读；结构升级另用 db upgrade，升级在停写窗口执行）
docker run --rm -v <vol>:/data better-rag-agent:1.0.0.1 migrate-db --check --as-user <admin>
# 4) 业务命令（导入需另挂资料目录，如 -v C:\data\sample:/mnt/input:ro）
```

## 2. 容器内全链冒烟（实际执行记录）

| 步骤 | 命令（容器内） | rc | 结果要点 |
|---|---|---|---|
| init | `init --identities /mnt/identities.example.json` | 0 | `已初始化：/data/brflow.sqlite3`；迁移 0002 随 init 就位 |
| doctor（init 后） | `doctor` | 0 | 四项通过，current=head=0002，总体正常 |
| 迁移检查 | `migrate-db --check --as-user alice` | 0 | 一致（current=0002，head=0002） |
| 导入 | `import-docs /mnt/input/demo/parse_result_manual.json --as-user alice` | 0 | `doc_id=doc_81e40479` |
| 建任务 | `task create --document doc_81e40479 --as-user alice` | 0 | `task_3bb5dc39` |
| 运行 | `task run task_3bb5dc39 --as-user alice` | 0 | 状态=pending_review 对象数=6 |
| 批准 ×6 | `review approve <obj> --version 1 --as-user bob` | 0×6 | 六个 review_id，绑定 content_hash，幂等 |
| 导出报告 | `export report task_3bb5dc39 --as-user bob` | 0 | `snap_51cf7567/report.html（SIMULATED）` |
| 导出对象包 | `export package task_3bb5dc39 --as-user alice` | 0 | `snap_0a6f96b8`，目标 dataset=SIMULATED+6 对象版本清单 |
| 查询流程 | `query flow obj_1d5ebd86 --as-user carol` | 0 | preview 按序展开 3 步，完整：是 |
| 查询单步 | `query step obj_06848487 --as-user carol` | 0 | 单步+配图+相关流程位置（共享步骤 S2 双位置保留） |
| formal | `query flow obj_1d5ebd86 --mode formal --as-user carol` | 0 | 恒空集+原因（P0 无发布能力） |
| 审计 | `audit verify --as-user alice` | 0 | 完整 12 条事件，链校验通过 |
| 终态 doctor | `doctor` | 0 | 四项通过，总体正常 |

## 3. 边界抽查

- **非 root 与数据卷**：`ls -ln /data` 全部条目属主 uid=gid=1000（brflow）；布局与部署说明 §2 一致（assets/brflow.sqlite3/config/exports/logs）。
- **`--help`**：rc=0；子命令清单（init/db/import-docs/task/review/draft/flow/export/query/audit/migrate-db/doctor/publish）与使用说明 §4 一致。
- **审查性观察（非缺陷，记录备查）**：`review list --format json` 的 objects 不含 `otype` 字段，脚本化选取"流程对象"只能按 title 匹配；P1 可顺带在 JSON 输出补 `otype`（不阻塞，不单独排期）。

## 4. 边界声明

本镜像为 **SIMULATED 模拟链路**（解析/视觉/文本整理均为模拟适配器，无真实模型与 RAGFlow）。本核对验证的是"发布物与文档一致、CLI 在容器形态可用"，不代表真实解析、视觉理解或发布能力；相关能力属 P1 批次 2/3，按各自验收另行记录。

## 5. 遗留动作

- 活文档 `docs/产品模块架构说明.md` §3.1 命令名订正（`build-tasks`→`task` 等）：随批次 1b PR-5 提交。
- 1.1.0.0 版《Docker 部署说明》随批次 2 Task 5 按 §1 修正序列重写，并覆盖 A1–A3 订正。
