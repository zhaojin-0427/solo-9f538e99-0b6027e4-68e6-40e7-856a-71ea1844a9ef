FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    ASSEMBLY_DB=/data/assembly.db

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY assembly ./assembly

RUN mkdir -p /data
VOLUME ["/data"]

EXPOSE 8000

# 4 个 worker + 单连接事务，SQLite WAL 下可承载多窗口并发提交；
# 真正的并发控制在进程内的 BEGIN IMMEDIATE，跨 worker 同样有效。
CMD ["gunicorn", "--bind", "0.0.0.0:8000", "--workers", "4", "--threads", "4", \
     "--timeout", "30", "--access-logfile", "-", "assembly.app:app"]
