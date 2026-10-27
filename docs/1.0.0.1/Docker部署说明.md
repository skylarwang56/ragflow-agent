# BR flow v1.0.0.1 Docker 部署说明

生产服务器部署方式为 Docker。BR flow 是 CLI 工具形态（无常驻服务进程），镜像提供 `brflow` 命令入口，数据经卷挂载持久化。

## 1. 镜像构建

```bash
docker build -t better-rag-agent:1.0.0.1 .
```

- 基础镜像 `python:3.12-slim`，安装项目包（`brflow-agent==1.0.0.1`）及其依赖（pydantic/SQLAlchemy/Alembic）。
- 非 root 用户 `brflow` 运行；构建在联网环境执行（安装依赖需要），运行时完全离线。
- 网络受限的构建环境可用 `--build-arg PIP_INDEX_URL=<镜像源>` 覆盖依赖源（默认官方 PyPI），例如 `https://pypi.tuna.tsinghua.edu.cn/simple`；基础镜像同理可从国内 registry 镜像拉取后打标签 `python:3.12-slim`。

## 2. 数据卷与环境变量

全部状态落在一个数据目录内（SQLite 库、资产、导出、日志、身份配置），由 `BRFLOW_DATA_ROOT` 指定：

| 环境变量 | 默认 | 说明 |
|---|---|---|
| `BRFLOW_DATA_ROOT` | `/data` | 数据根目录；容器内已声明卷，宿主机挂载持久化 |
| `BRFLOW_DB_URL` | 派生自 data_root | 显式指定时**仅支持 SQLite**；MySQL 等其他 URL 启动即报错（P2+ 才支持） |

数据目录内布局（首次使用自动初始化库， identities 配置需预先放置）：

```
/data
├── brflow.sqlite3        # 状态库（唯一状态源）
├── assets/               # 导入的资料与图片（内容寻址）
├── exports/              # 导出的审核报告与知识包
├── logs/
└── config/identities.json  # 受控身份配置（需自行挂载/放入）
```

## 3. 运行示例

```bash
# 环境诊断（首次部署先跑）
docker run --rm -v brflow-data:/data better-rag-agent:1.0.0.1 doctor

# 初始化/升级数据库（首次必需；升级在停写窗口执行）
docker run --rm -v brflow-data:/data better-rag-agent:1.0.0.1 migrate-db

# 导入资料（宿主机目录挂到 /mnt/input 只读）
docker run --rm -v brflow-data:/data -v C:\data\sample:/mnt/input:ro \
  better-rag-agent:1.0.0.1 import-docs --source /mnt/input

# 建设任务 / 审核 / 导出 / 查询 同理：brflow build-tasks / review / export / query
docker run --rm -v brflow-data:/data better-rag-agent:1.0.0.1 --help
```

PowerShell 下绑定挂载路径写法：`-v ${PWD}\sample:/mnt/input:ro`。

## 4. 运行约束与注意

1. **单写者**：SQLite 单文件库，多容器同时写同一数据卷不受支持；并发审批已由库内机制（事务 + 审计唯一约束重试）保护，但容器级并发需自行保证单实例。
2. **迁移停写窗口**：`migrate-db` 升级（含 0002 表重建）期间持有 SQLite 写锁，应在停写窗口执行；迁移过程失败原子回滚，旧数据不动。
3. **无 HEALTHCHECK**：本产品无常驻端口/进程；`brflow doctor` 可作部署后人工或编排级检查（未初始化库时按设计报告"未初始化"而非异常退出码）。
4. **身份配置**：`identities.json` 属受控配置，包含角色与访问标签，应通过受管渠道放入数据卷，不打入镜像。
5. **SIMULATED 边界**：本版本解析/视觉/文本整理为模拟适配器，导出为 SIMULATED 声明知识包，未连接真实模型与 RAGFlow；不要将该部署用于真实业务资料处理。

## 5. 镜像内容边界

- 镜像内不含：业务数据、身份配置、历史调研材料；不包含模型端点或 API Key（本版本无外部调用）。
- 镜像内含：`brflow` CLI、全量迁移脚本（0001/0002）、契约文档（`src/brflow/contracts/*.md`）。
