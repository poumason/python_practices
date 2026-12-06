# build context = agent-log-pipeline/（docker build -f artifact_temporal/Dockerfile .）
# Temporal 版 artifact worker：不開任何 port，只主動連 Temporal、ES、白名單內的來源、MinIO。
FROM python:3.12-slim

WORKDIR /app
COPY artifact_worker/requirements.txt /tmp/artifact_worker/requirements.txt
COPY artifact_temporal/requirements.txt /tmp/artifact_temporal/requirements.txt
RUN pip install --no-cache-dir -r /tmp/artifact_temporal/requirements.txt && useradd --uid 10001 --no-create-home app

COPY common/ common/
# 重用原本 worker 的下載（白名單、redirect 檢查、大小上限）與 MinIO 上傳
COPY artifact_worker/ artifact_worker/
COPY artifact_temporal/ artifact_temporal/

ENV PYTHONUNBUFFERED=1
USER 10001
CMD ["python", "-m", "artifact_temporal"]
