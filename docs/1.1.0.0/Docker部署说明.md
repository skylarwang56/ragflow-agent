# Docker 部署说明（1.1.0.0）

## 1. 前置条件

- Docker（含 compose v2）。镜像内不含业务数据、身份配置或密钥（AGENTS.md §10）；全部持久化数据落命名卷 `brflow-data`（容器内 `/data`）。

## 2. 构建与启动

```bash
docker compose up -d --build
```

- 服务：`brflow-web`，端口发布 **仅本机回环** `127.0.0.1:8765 → 8765`（不对局域网开放）。
- healthcheck：每 30s 请求容器内 `http://127.0.0.1:8765/api/health`（启动宽限 15s）。
- 打开浏览器：http://127.0.0.1:8765/

## 3. 身份配置（必需的一次性步骤）

镜像不携带身份文件，首次启动后需向数据卷放置身份配置（容器内路径
`/data/config/identities.json`）。最简方式——从仓库样例复制：

```bash
docker compose cp config/identities.example.json brflow-web:/data/config/identities.json
docker compose restart brflow-web
```

生产使用时应放置实际受控身份（角色与 allowed_labels 参照样例结构）。未配置身份时
工作台启动明确失败（受控操作者默认 alice，必须在身份文件中存在）。

## 4. 数据管理

| 内容 | 位置（容器内） |
|---|---|
| SQLite 库 | `/data/brflow.sqlite3` |
| 资产（图片/源文件） | `/data/assets/` |
| 导出快照 | `/data/exports/` |
| 日志 | `/data/logs/` |
| 身份配置 | `/data/config/identities.json` |

备份即备份卷：`docker run --rm -v brflow-data:/data -v <宿主目录>:/backup alpine tar czf /backup/brflow-data.tgz /data`。

## 5. CLI 用法（容器内）

镜像默认启动工作台（`CMD python -m brflow.web`）；CLI 覆盖命令即可：

```bash
docker compose exec brflow-web brflow doctor
docker compose exec brflow-web brflow audit verify --as-user alice
docker compose run --rm brflow-web brflow task list --as-user alice
```

## 6. 已知限制（如实声明）

- 仅单容器单机部署；未做横向扩展与 TLS（工作台定位本机使用）。
- 端口若改为 `8765:8765`（去掉 127.0.0.1 前缀）会对局域网开放——**不支持**该用法，
  应用层 Host 校验会拒绝非回环域名，但请勿这样发布。
- 构建依赖外网拉取基础镜像与 Python 依赖；离线环境用
  `--build-arg PIP_INDEX_URL=<内网镜像>`。
- 本说明的命令在 W6 交付时以实际执行结果核对（见交付说明"计划执行/实际执行/实际通过"）。
