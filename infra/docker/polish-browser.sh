#!/usr/bin/env bash
# Synthetic loopback CI. Current product API, separate populated and empty databases.
set -euo pipefail
cd "$(dirname "$0")/../.."
[[ ${GITHUB_ACTIONS:-} == true && ${APP_ENV:-} == test ]]
export E2E_EMAIL=editor@example.invalid E2E_PASSWORD=local-synthetic-only
export E2E_AUTHOR_EMAIL=author@example.invalid E2E_ADMIN_EMAIL=admin@example.invalid
export E2E_OPERATOR_EMAIL=operator@example.invalid E2E_COMBINED_EMAIL=combined@example.invalid
export E2E_BASE_URL=http://127.0.0.1:4173 E2E_EMPTY_BASE_URL=http://127.0.0.1:4174
export LOGIN_MAX_ATTEMPTS=200 QUEUE_EXECUTION_ENABLED=false
export COOKIE_SECURE=false
unset LLM_API_KEY LLM_BASE_URL AI_VERIFIED_TARIFFS AI_MONTHLY_BUDGET_RUB QUEUE_RUNTIME_EPOCH E040_LEGACY_TEST_INLINE
db_base=postgresql+psycopg://lichnosti:synthetic@127.0.0.1:5432
python - <<'PY'
import psycopg
with psycopg.connect("postgresql://lichnosti:synthetic@127.0.0.1:5432/polish_base", autocommit=True) as db:
    db.execute("CREATE DATABASE polish_browser_empty")
PY

pids=()
cleanup() {
  for pid in "${pids[@]}"; do kill "$pid" 2>/dev/null || true; done
}
trap cleanup EXIT
start_api() {
  local name=$1 port=$2
  pushd apps/api >/dev/null
  export DATABASE_URL="$db_base/$name"
  python -m alembic upgrade head
  python -m app.cli create-user --email "$E2E_EMAIL" --name Editor --roles editor --password "$E2E_PASSWORD"
  if [[ $name == polish_base ]]; then
    for role in author admin operator combined; do
      roles=$role
      [[ $role != combined ]] || roles=editor,admin
      python -m app.cli create-user --email "$role@example.invalid" --name "$role" --roles "$roles" --password "$E2E_PASSWORD"
    done
  fi
  python -m uvicorn app.main:app --host 127.0.0.1 --port "$port" >"$RUNNER_TEMP/api-$port.log" 2>&1 &
  pids+=("$!")
  popd >/dev/null
}
start_api polish_base 8101
start_api polish_browser_empty 8102
cd apps/web
npm run build
VITE_API_PROXY=http://127.0.0.1:8101 ./node_modules/.bin/vite preview --host 127.0.0.1 --port 4173 --strictPort &
pids+=("$!")
VITE_API_PROXY=http://127.0.0.1:8102 ./node_modules/.bin/vite preview --host 127.0.0.1 --port 4174 --strictPort &
pids+=("$!")
for url in "$E2E_BASE_URL" "$E2E_EMPTY_BASE_URL"; do
  curl --retry 20 --retry-delay 1 --retry-connrefused --fail --silent "$url/api/v1/ready"
done
npm run e2e -- --workers=1 editor-load-errors.spec.ts overview-permissions.spec.ts knowledge-reindex.spec.ts
