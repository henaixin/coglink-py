# syntax=docker/dockerfile:1
# center 镜像（R5 · P5-PKG-05）。基础镜像走加速地址，可用 --build-arg 覆盖。
ARG BASE_IMAGE=docker.m.daocloud.io/library/python:3.12-slim
FROM ${BASE_IMAGE}

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# 先只拷依赖清单，利用层缓存
COPY pyproject.toml README.md ./
COPY src ./src
COPY migrations ./migrations

# 可编辑安装：保住 `src/` 布局，`common/db.py` 的 parents[3] 才能解析到 /app/migrations
RUN pip install -e . \
 && mkdir -p /data/logs \
 && chmod 0777 /data

EXPOSE 8080

# 健康检查用 /admin/login 探活（center 暂无 /healthz，见交付文档已知限制）
HEALTHCHECK --interval=10s --timeout=3s --retries=6 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/admin/login', timeout=2).status==200 else 1)"

ENTRYPOINT ["python", "-m", "coglink.center", "serve", "--config", "/etc/coglink/center.yaml"]
