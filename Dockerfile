FROM python:3.11-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY app /app/app
COPY scripts /app/scripts

RUN mkdir -p /data/wal /data/tmp /data/blobs

# 报告正文与 WAL 全部落在挂载卷 /data（原卷重启）
VOLUME ["/data"]

EXPOSE 8000

# 显式清空可能从基础镜像继承的 ENTRYPOINT，保证 compose run/exec 命令语义直接
ENTRYPOINT []

# 单进程、单 worker：RSS 可预测，演练脚本通过 /health 读取 VmHWM 峰值
CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", "--no-access-log"]
