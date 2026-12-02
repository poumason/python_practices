#!/usr/bin/env bash
# 本機示範：送幾筆 log，然後查 ES 與 MinIO 的結果。
set -euo pipefail

API=${API:-http://localhost:8080}
ES=${ES:-http://localhost:9200}
TOKEN=${TOKEN:-dev-token-agenta-000000}

post() {
  echo "--- $1"
  curl -s -w '\nHTTP %{http_code}\n' -X POST "$API/v1/logs" \
    -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' -d "$2"
}

post "單筆、沒有 ref" \
  '{"message": "agent started", "level": "info"}'

post "多筆：白名單內的 artifact、重複的 URL、白名單外的 URL、不存在的檔案" '[
  {"message": "build finished", "ref": "http://fileserver/files/build.log"},
  {"message": "eval done", "ref": ["http://fileserver/files/eval-report.json", "http://fileserver/files/build.log"]},
  {"message": "suspicious ref", "ref": "http://169.254.169.254/latest/meta-data/"},
  {"message": "missing file", "ref": "http://fileserver/files/not-found.txt"}
]'

echo "--- 錯誤的 token（應回 401）"
curl -s -o /dev/null -w 'HTTP %{http_code}\n' -X POST "$API/v1/logs" \
  -H 'Authorization: Bearer wrong-token' -d '{}'

echo "--- 等 worker 處理（約 5 秒）"
sleep 5
curl -s -X POST "$ES/log-agenta/_refresh" >/dev/null

echo "--- data stream"
curl -s "$ES/_data_stream/log-agenta?filter_path=data_streams.name,data_streams.indices.index_name,data_streams.ilm_policy"
echo
echo "--- log-agenta 內容"
curl -s "$ES/log-agenta/_search?filter_path=hits.hits._source&sort=@timestamp:asc" \
  -H 'Content-Type: application/json' -d '{"size": 10}'
echo
echo "--- artifact-registry"
curl -s "$ES/artifact-registry/_search?filter_path=hits.hits._source.url,hits.hits._source.status,hits.hits._source.minio_key,hits.hits._source.last_error" \
  -H 'Content-Type: application/json' -d '{"size": 10}'
echo
