FROM python:3.12-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    DOME_DB_PATH=/data/dome.db

WORKDIR /app

# 先装依赖，利用 Docker 层缓存
COPY requirements.txt ./
RUN python -m pip install --upgrade pip && pip install -r requirements.txt

# 拷贝应用与自测脚本（脚本仅用标准库 + app.solver，容器内也可直接运行）
COPY app ./app
COPY scripts ./scripts
COPY tests ./tests

# 数据卷目录对非 root 运行用户可写
RUN mkdir -p /data && chmod 0777 /data

EXPOSE 8000

HEALTHCHECK --interval=5s --timeout=3s --start-period=6s --retries=12 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=2).status == 200 else 1)"

# 以 uid 1000 运行（/data 已 chmod 777；/app 代码对所有用户可读）
USER 1000

CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
