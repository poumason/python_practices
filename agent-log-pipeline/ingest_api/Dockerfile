# build context = agent-log-pipeline/（docker build -f ingest_api/Dockerfile .）
# 這個 image 只含 ingest-api（與 es_setup），沒有 MinIO 憑證、也不會對外下載任何東西。
FROM python:3.12-slim

WORKDIR /app
COPY ingest_api/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt && useradd --uid 10001 --no-create-home app

COPY common/ common/
COPY es_setup/ es_setup/
COPY ingest_api/ ingest_api/

ENV PYTHONUNBUFFERED=1
USER 10001
EXPOSE 8080
CMD ["uvicorn", "ingest_api.main:app", "--host", "0.0.0.0", "--port", "8080", "--proxy-headers"]
