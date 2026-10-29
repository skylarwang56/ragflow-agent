# Docker 部署说明（1.1.0.0）

## 1. 前置条件

- Docker（含 compose v2）。镜像内不含业务数据、身份配置或密钥（AGENTS.md §10）；全部持久化数据落命名卷 `brflow-data`（容器内 `/data`）。

## 2. 构建与启动

```bash
docker compose up -d --build
```

- 服务：`brflow-web`，端口发布 **仅本机回环** `127.0.0.1:8765 → 8765`（不对局域网开放）。
- 容器内 uvicorn 经 `BRFLOW_WEB_HOST=0.0.0.0`（镜像 ENV）监听全部接口；
  对外仅回环由端口映射保证，非回环 Host 名另被应用层校验拒绝（403）。
  **切勿**把端口映射改成 `8765:8765`（去掉 127.0.0.1 前缀）。
- 首次启动因数据卷为空（库未初始化），容器会以明确报错重启循环
  （"数据库不存在……请先运行 brflow init"）——这是预期行为，
  完成下文第 3 步后即恢复。
- healthcheck：每 30s 请求容器内 `http://127.0.0.1:8765/api/health`（启动宽限 15s）。
- 打开浏览器：http://127.0.0.1:8765/

## 3. 初始化与身份配置（首次部署必需）

镜像与数据卷均为空白，需一次性完成 **建库** 与 **身份配置**（顺序：init → cp → restart。
`init` 负责创建 `/data/config` 目录；目录不存在时先 `compose cp` 会失败。
`init` 仅首次建库运行一次：对已初始化的库会提示跳过；对"存在但未初始化的库文件"
会拒绝并要求 `--isolate-corrupted` 显式处理，不会静默接管）：

```bash
docker compose run --rm brflow-web brflow init          # 首次部署建库（仅此一次）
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

备份即备份数据卷。卷名已在 `docker-compose.yml` 固定为 `brflow-data`（不带 compose
项目名前缀），命令可直接引用；**不要**凭空 `-v brflow-data:/data` 引用未固定名的卷——
默认 Compose 会生成 `<项目名>_brflow-data`，备份一个不存在的名字只会得到空卷。
不确定时先查服务实际挂载的卷名：

```bash
docker inspect brflow-web --format '{{range .Mounts}}{{if eq .Destination "/data"}}{{.Name}}{{end}}{{end}}'
```

备份（含停写窗口：SQLite 在线热备可能得到不一致快照，备份期间工作台停止写入）：

```bash
docker compose stop brflow-web        # 停写窗口开始
docker run --rm -v brflow-data:/data:ro -v <宿主备份目录>:/backup alpine \
  tar czf /backup/brflow-data.tgz -C / data
docker compose start brflow-web       # 停写窗口结束
```

灾难恢复（卷丢失/损坏，从备份重建；卷名固定后新卷仍叫 `brflow-data`）：

```bash
docker compose down                    # 移除旧容器与旧卷（确认备份可用后再执行）
docker compose up -d --build           # 重建空卷；容器因库未初始化重启循环，预期
docker run --rm -v brflow-data:/data -v <宿主备份目录>:/backup alpine \
  sh -c "cd / && tar xzf /backup/brflow-data.tgz"
docker compose restart brflow-web      # 数据（库/资产/导出/身份配置）随卷整体恢复
```

恢复后核对：`docker compose ps` 健康、打开页面、任务列表与备份前一致。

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
- 本说明第 2、3、4 节命令已于 2026-10-28/29 在 Docker 29.9.1 实机执行核对通过：
  构建、init、cp、restart、healthcheck、页面/任务 API/Host 防护 403、容器内演示
  任务全流程，以及 **备份→删卷→恢复→数据逐字节一致** 的隔离演练（虚构演示数据，
  停写窗口内备份；演练后 `docker compose down -v` 清理）。
  初版说明缺失 init 步骤、未说明 cp 目录前置条件与容器内监听地址、备份命令写死
  未固定卷名，均已按实测订正（卷名现固定为 `brflow-data`）。
