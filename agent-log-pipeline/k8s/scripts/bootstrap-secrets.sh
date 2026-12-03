#!/usr/bin/env bash
# 建立應用程式需要的 Secret（可重複執行）：
#
#   es-ca                    ES 的 CA（從 ECK 複製到 agent-logs namespace）
#   es-setup-secrets         ES API key：建立 ILM / template / pipeline / registry
#   ingest-api-secrets       ES API key：寫 log-* 與 artifact-registry；AGENT_TOKENS
#   artifact-worker-secrets  ES API key：讀寫 artifact-registry；MinIO 帳密
#   minio-root               （只在使用 k8s/infra/minio 時）MinIO root 帳密
#
# 用法：
#   AGENTS=agenta,agentb ./k8s/scripts/bootstrap-secrets.sh
#
# 環境變數：
#   AGENTS           要產生 token 的 agent（逗號分隔）。沒給時沿用既有 Secret 裡的 AGENT_TOKENS。
#                    新產生的 token 寫到 ./agent-tokens.json（權限 600），請交給各團隊後刪除。
#   ES_NAMESPACE     預設 elastic          ES_NAME   預設 elasticsearch（ECK 資源名稱）
#   APP_NAMESPACE    預設 agent-logs
#   MINIO_NAMESPACE  預設 my-storage       使用 k8s/infra/minio 時，會自動建立 MinIO 專用帳號
#   MINIO_ACCESS_KEY / MINIO_SECRET_KEY    使用既有的 MinIO 時，直接給 worker 用的帳密
#   MINIO_BUCKET     預設 agent-artifacts
#   ROTATE_API_KEYS  設為 1 時重新產生 ES API key（預設：Secret 已存在就沿用）
#   WITH_LOGSTASH    設為 1 時另外建立 logstash-secrets（Logstash 備案用）
set -euo pipefail

ES_NAMESPACE=${ES_NAMESPACE:-elastic}
ES_NAME=${ES_NAME:-elasticsearch}
APP_NAMESPACE=${APP_NAMESPACE:-agent-logs}
MINIO_NAMESPACE=${MINIO_NAMESPACE:-my-storage}
MINIO_BUCKET=${MINIO_BUCKET:-agent-artifacts}
ROTATE_API_KEYS=${ROTATE_API_KEYS:-0}

log() { printf '\033[1;34m==>\033[0m %s\n' "$*"; }
die() { printf '\033[1;31mERROR:\033[0m %s\n' "$*" >&2; exit 1; }
need() { command -v "$1" >/dev/null || die "需要 $1"; }
need kubectl; need python3; need openssl

secret_exists() { kubectl get secret "$2" -n "$1" >/dev/null 2>&1; }
secret_value() { kubectl get secret "$2" -n "$1" -o "jsonpath={.data.$3}" 2>/dev/null | base64 -d; }
apply_secret() { # namespace name --from-literal=... ...
  local ns=$1 name=$2; shift 2
  kubectl create secret generic "$name" -n "$ns" "$@" --dry-run=client -o yaml | kubectl apply -f - >/dev/null
  log "secret $ns/$name"
}
rand() { openssl rand -base64 48 | tr -dc 'A-Za-z0-9' | head -c "${1:-40}"; }

kubectl get namespace "$APP_NAMESPACE" >/dev/null 2>&1 || kubectl create namespace "$APP_NAMESPACE" >/dev/null

# ---------------------------------------------------------------- ES
ES_POD="${ES_NAME}-es-default-0"
kubectl get pod "$ES_POD" -n "$ES_NAMESPACE" >/dev/null 2>&1 \
  || die "找不到 $ES_NAMESPACE/$ES_POD；請先部署 Elasticsearch（k8s/infra/elasticsearch）或設定 ES_NAMESPACE / ES_NAME"
ELASTIC_PW=$(secret_value "$ES_NAMESPACE" "${ES_NAME}-es-elastic-user" elastic)
[ -n "$ELASTIC_PW" ] || die "讀不到 ${ES_NAME}-es-elastic-user"

es_api() { # method path [json-body]  —— 在 ES pod 內呼叫，不必 port-forward
  kubectl exec -n "$ES_NAMESPACE" "$ES_POD" -c elasticsearch -- \
    curl -sS -k -u "elastic:${ELASTIC_PW}" -X "$1" "https://localhost:9200$2" \
    -H 'Content-Type: application/json' ${3:+-d "$3"}
}

# CA
kubectl get secret "${ES_NAME}-es-http-certs-public" -n "$ES_NAMESPACE" -o 'jsonpath={.data.ca\.crt}' \
  | base64 -d > /tmp/es-ca.$$.crt
apply_secret "$APP_NAMESPACE" es-ca --from-file=ca.crt=/tmp/es-ca.$$.crt
rm -f /tmp/es-ca.$$.crt

create_api_key() { # name role-descriptors-json → 印出 encoded key
  local body
  body=$(printf '{"name":"%s","role_descriptors":%s,"metadata":{"managed_by":"agent-log-pipeline"}}' "$1" "$2")
  es_api POST /_security/api_key "$body" | python3 -c 'import sys,json
r = json.load(sys.stdin)
if "encoded" not in r: sys.exit(f"create api key failed: {r}")
print(r["encoded"])'
}

api_key_for() { # secret-name key-name roles → 既有就沿用（除非 ROTATE_API_KEYS=1）
  local existing
  existing=$(secret_value "$APP_NAMESPACE" "$1" ES_API_KEY || true)
  if [ -n "$existing" ] && [ "$ROTATE_API_KEYS" != "1" ]; then
    echo "$existing"
  else
    create_api_key "$2" "$3"
  fi
}

ROLE_SETUP='{"es_setup":{"cluster":["monitor","manage_ilm","manage_index_templates","manage_pipeline"],"indices":[{"names":["artifact-registry"],"privileges":["create_index","manage","view_index_metadata"]}]}}'
ROLE_INGEST='{"ingest_api":{"cluster":["monitor"],"indices":[{"names":["log-*"],"privileges":["create_doc","auto_configure"]},{"names":["artifact-registry"],"privileges":["create_doc","view_index_metadata"]}]}}'
ROLE_WORKER='{"artifact_worker":{"cluster":["monitor"],"indices":[{"names":["artifact-registry"],"privileges":["read","write","delete","view_index_metadata"]}]}}'

KEY_SETUP=$(api_key_for es-setup-secrets agent-logs-es-setup "$ROLE_SETUP")
KEY_INGEST=$(api_key_for ingest-api-secrets agent-logs-ingest-api "$ROLE_INGEST")
KEY_WORKER=$(api_key_for artifact-worker-secrets agent-logs-artifact-worker "$ROLE_WORKER")

apply_secret "$APP_NAMESPACE" es-setup-secrets --from-literal=ES_API_KEY="$KEY_SETUP"

# ---------------------------------------------------------------- agent tokens
if [ -n "${AGENTS:-}" ]; then
  AGENT_TOKENS=$(AGENTS="$AGENTS" python3 - <<'PY'
import json, os, re, secrets
agents = [a.strip() for a in os.environ["AGENTS"].split(",") if a.strip()]
for a in agents:
    if not re.fullmatch(r"[a-z0-9][a-z0-9_.]{0,62}", a):
        raise SystemExit(f"invalid agent name {a!r}: use [a-z0-9_.], no '-' or uppercase")
print(json.dumps({a: secrets.token_urlsafe(32) for a in agents}))
PY
)
  (umask 077; printf '%s\n' "$AGENT_TOKENS" > agent-tokens.json)
  log "已產生 token → ./agent-tokens.json（交給各團隊後請刪除，不要 commit）"
else
  AGENT_TOKENS=$(secret_value "$APP_NAMESPACE" ingest-api-secrets AGENT_TOKENS || true)
  [ -n "$AGENT_TOKENS" ] || die "第一次執行請用 AGENTS=agenta,agentb 指定要產生 token 的 agent"
  log "沿用既有的 AGENT_TOKENS"
fi
apply_secret "$APP_NAMESPACE" ingest-api-secrets \
  --from-literal=ES_API_KEY="$KEY_INGEST" --from-literal=AGENT_TOKENS="$AGENT_TOKENS"

# ---------------------------------------------------------------- MinIO
if [ -n "${MINIO_ACCESS_KEY:-}" ]; then
  log "使用指定的 MinIO 帳密"
elif kubectl get namespace "$MINIO_NAMESPACE" >/dev/null 2>&1; then
  # k8s/infra/minio：沒有 root 帳密就產生；再建立 worker 專用帳號（只能存取一個 bucket）
  if ! secret_exists "$MINIO_NAMESPACE" minio-root; then
    apply_secret "$MINIO_NAMESPACE" minio-root \
      --from-literal=MINIO_ROOT_USER="admin-$(rand 8)" --from-literal=MINIO_ROOT_PASSWORD="$(rand 40)"
  fi
  MINIO_ACCESS_KEY=$(secret_value "$APP_NAMESPACE" artifact-worker-secrets MINIO_ACCESS_KEY || true)
  MINIO_SECRET_KEY=$(secret_value "$APP_NAMESPACE" artifact-worker-secrets MINIO_SECRET_KEY || true)
  if [ -z "$MINIO_ACCESS_KEY" ]; then
    MINIO_ACCESS_KEY="artifact-worker"
    MINIO_SECRET_KEY=$(rand 40)
  fi
  if kubectl rollout status statefulset/minio -n "$MINIO_NAMESPACE" --timeout=180s >/dev/null 2>&1; then
    ROOT_USER=$(secret_value "$MINIO_NAMESPACE" minio-root MINIO_ROOT_USER)
    ROOT_PW=$(secret_value "$MINIO_NAMESPACE" minio-root MINIO_ROOT_PASSWORD)
    POLICY=$(printf '{"Version":"2012-10-17","Statement":[{"Effect":"Allow","Action":["s3:*"],"Resource":["arn:aws:s3:::%s","arn:aws:s3:::%s/*"]}]}' "$MINIO_BUCKET" "$MINIO_BUCKET")
    kubectl exec -n "$MINIO_NAMESPACE" minio-0 -- sh -c "
      set -e
      export HOME=/tmp
      mc alias set local http://localhost:9000 '$ROOT_USER' '$ROOT_PW' >/dev/null
      mc mb --ignore-existing local/$MINIO_BUCKET >/dev/null
      printf '%s' '$POLICY' > /tmp/policy.json
      mc admin policy create local artifact-worker /tmp/policy.json >/dev/null
      mc admin user add local '$MINIO_ACCESS_KEY' '$MINIO_SECRET_KEY' >/dev/null
      mc admin policy attach local artifact-worker --user '$MINIO_ACCESS_KEY' >/dev/null 2>&1 || true
      rm -f /tmp/policy.json"
    log "MinIO：bucket $MINIO_BUCKET、使用者 $MINIO_ACCESS_KEY（只能存取這個 bucket）"
  else
    die "MinIO 還沒就緒；等 statefulset/minio 起來後再執行一次"
  fi
else
  die "請設定 MINIO_ACCESS_KEY / MINIO_SECRET_KEY，或先部署 k8s/infra/minio"
fi
apply_secret "$APP_NAMESPACE" artifact-worker-secrets \
  --from-literal=ES_API_KEY="$KEY_WORKER" \
  --from-literal=MINIO_ACCESS_KEY="$MINIO_ACCESS_KEY" --from-literal=MINIO_SECRET_KEY="$MINIO_SECRET_KEY"

if [ "${WITH_LOGSTASH:-0}" = "1" ]; then
  # Logstash 的 api_key 要 "id:api_key" 格式；權限與 ingest-api 相同，直接用同一把
  apply_secret "$APP_NAMESPACE" logstash-secrets \
    --from-literal=ES_API_KEY_RAW="$(printf '%s' "$KEY_INGEST" | base64 -d)"
fi

log "完成。接著：kubectl apply -k k8s/app"
