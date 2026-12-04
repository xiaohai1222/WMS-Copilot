# 1. 选轻量官方 Python 3.12 镜像（slim 比完整版小几百 MB）
FROM python:3.12-slim

# 2. 不生成 .pyc、日志实时刷新不缓冲、容器内监听 0.0.0.0
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    MCP_SERVER_HOST=0.0.0.0 \
    MCP_SERVER_PORT=8101

WORKDIR /app

# 3. 先建一个空 src 并只拷 pyproject.toml，利用分层缓存安装第三方依赖
COPY pyproject.toml ./
RUN mkdir -p src/wms_mcp && touch src/wms_mcp/__init__.py \
    && pip install --no-cache-dir . \
    && rm -rf src

# 4. 再拷真实业务代码并无依赖快装（秒级命中缓存）
COPY src ./src
RUN pip install --no-cache-dir --no-deps .

# 5. 安全加固：创建非 root 普通用户并切换
RUN useradd --create-home --shell /bin/bash appuser
USER appuser

EXPOSE 8101

# 6. 启动入口（pyproject.toml 里注册的脚本名）
CMD ["wms-mcp"]