# BR flow 生产镜像
# 构建：docker build -t better-rag-agent:1.1.0.0 .
# 说明：docs/1.1.0.0/Docker部署说明.md
FROM python:3.12-slim

LABEL org.opencontainers.image.title="better-rag-agent" \
      org.opencontainers.image.description="Better Rag flow（BR flow）——富媒体知识库建设 Agent" \
      org.opencontainers.image.version="1.1.0.0"

WORKDIR /app

# 仅复制构建所需内容（配合 .dockerignore）
COPY pyproject.toml ./
COPY src/ ./src/

# 依赖源可在构建时覆盖（网络受限环境用国内镜像，如
# --build-arg PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple）
ARG PIP_INDEX_URL=https://pypi.org/simple
RUN pip install --no-cache-dir --index-url "${PIP_INDEX_URL}" .

# 数据根目录：SQLite 库/资产/导出/日志/身份配置统一落 /data，运行时挂卷持久化；
# 镜像内不打入业务数据、身份配置或密钥（AGENTS.md §10）
ENV BRFLOW_DATA_ROOT=/data
# 容器内必须监听全部接口（默认 127.0.0.1 会导致发布端口经 DNAT 无法到达）；
# 仅本机回环的对外约束由发布方端口映射保证（如 127.0.0.1:8765:8765），
# 非回环 Host 名仍被应用层 LoopbackGuard 拒绝（403）。
ENV BRFLOW_WEB_HOST=0.0.0.0
RUN mkdir -p /data && useradd --create-home --uid 1000 brflow && chown -R brflow:brflow /data /app
USER brflow

VOLUME ["/data"]

# 工作台仅监听容器内全部接口，由 compose/运行方绑定 127.0.0.1 对外发布
EXPOSE 8765

# 默认启动浏览器工作台；CLI 用法：docker run <image> brflow <命令>
CMD ["python", "-m", "brflow.web"]
