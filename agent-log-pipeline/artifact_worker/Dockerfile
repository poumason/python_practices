# build context = agent-log-pipeline/（docker build -f artifact_worker/Dockerfile .）
# 這個 image 只含 worker：不開任何 port，只主動連 ES、白名單內的來源、MinIO。
FROM python:3.12-slim

WORKDIR /app
COPY artifact_worker/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt && useradd --uid 10001 --no-create-home app

COPY common/ common/
COPY artifact_worker/ artifact_worker/

ENV PYTHONUNBUFFERED=1
USER 10001
CMD ["python", "-m", "artifact_worker"]
