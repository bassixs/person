#!/usr/bin/env bash
# GitHub-hosted CI only. No production config, published ports, or external broker.
set -euo pipefail
cd "$(dirname "$0")/../.."
[[ ${GITHUB_ACTIONS:-} == true && ${QA_PROJECT:-} =~ ^e040qa-polish-[0-9]+-[0-9]+$ ]]
[[ -z ${DOCKER_HOST:-} || $DOCKER_HOST == unix://* ]]
out="${RUNNER_TEMP:?}/polish-evidence"
mkdir -p "$out"
q() { bash infra/docker/verify-queue.sh "$@"; }
prod() { q compose "$@"; }
dev_project="$QA_PROJECT-dev"
dev_override="$RUNNER_TEMP/polish-dev.yml"

cleanup() {
  [[ -s $out/transport.log ]] || prod logs --no-color >"$out/transport.log" 2>&1 || true
  prod down --volumes >"$out/transport-cleanup.log" 2>&1 || true
  if [[ -f $dev_override ]]; then
    dev logs --no-color >"$out/dev.log" 2>&1 || true
    dev down --volumes >"$out/dev-cleanup.log" 2>&1 || true
  fi
}
trap cleanup EXIT

prod exec -T postgres psql -XAt -U lichnosti -d lichnosti -v ON_ERROR_STOP=1 \
  -c "SELECT extversion, '[1,2]'::vector <-> '[1,2]'::vector FROM pg_extension WHERE extname='vector'" |
  tee "$out/pgvector.txt"
grep -Eq '^.+\|0$' "$out/pgvector.txt"
prod images | tee "$out/images.txt"
prod exec -T api python -m pip check
prod exec -T api python -m app.cli create-user --email editor@qa.example.org --name Editor --roles editor --password polish-linux-synthetic
prod exec -T api python - limits < infra/docker/polish-document-probe.py | tee "$out/document-limits.json"

# Capture resource usage during real document admission and service delivery.
ids=$(prod ps -q)
read -r -a containers <<<"$(xargs <<<"$ids")"
docker inspect --format '{{.Name}} {{.Image}} {{.HostConfig.NanoCpus}} {{.HostConfig.Memory}}' "${containers[@]}" | tee "$out/container-limits.txt"
prod exec -T api python - load < infra/docker/polish-document-probe.py >"$out/document-load.json" &
load=$!
q ready closed >"$out/closed-delivery-under-load.txt" &
delivery=$!
while kill -0 "$load" 2>/dev/null; do
  date -u +%FT%TZ
  docker stats --no-stream --format '{{.Name}} {{.CPUPerc}} {{.MemUsage}} {{.MemPerc}}' "${containers[@]}"
  grep -E '^(MemAvailable|SwapFree):' /proc/meminfo
done >"$out/resource-samples.txt"
wait "$load"
wait "$delivery"
cat "$out/document-load.json" "$out/closed-delivery-under-load.txt" "$out/resource-samples.txt"
[[ $(docker inspect --format '{{.State.OOMKilled}} {{.RestartCount}}' "${containers[@]}" | sort -u) == 'false 0' ]]
q events | tee "$out/provider-events.json" | python -c 'import json,sys; assert not json.load(sys.stdin)'
prod exec -T api python -c 'import json; from app.db import session_factory; from app.integrations.queue import aggregates
with session_factory()() as db: print(json.dumps(aggregates(db), default=str))' | tee "$out/queue-aggregates.json"
prod logs --no-color >"$out/transport.log" 2>&1
prod down --volumes

# Exercise development Compose independently, using exactly the shipped entry points.
printf 'APP_ENV=development\nPOSTGRES_PASSWORD=synthetic\n' > .env
cat >"$dev_override" <<'YAML'
services:
  api:
    ports: !reset []
  web:
    ports: !reset []
networks:
  default:
    internal: true
YAML
dev() { docker compose --env-file .env -p "$dev_project" -f docker-compose.yml -f "$dev_override" "$@"; }
dev config --format json | python -c 'import json,sys; c=json.load(sys.stdin); assert all(n.get("internal") for n in c["networks"].values()); assert not any(s.get("ports") for s in c["services"].values())'
dev up --build -d --wait
for svc in long service beat; do
  [[ $(dev ps --status running -q "$svc" | wc -l) == 1 ]]
done
# Compose reports a worker as running before Celery subscribes to pidbox.
dev exec -T api python - <<'PY' | tee "$out/dev-delivery.txt"
from time import monotonic, sleep

from app.celery_app import app
from scripts.queue_ready import verify

expected = {"long@long": {"ok": "pong"}, "service@service": {"ok": "pong"}}
deadline = monotonic() + 30
while True:
    seen = app.control.inspect(timeout=2).ping()
    if seen == expected:
        break
    if monotonic() >= deadline:
        raise RuntimeError(f"Expected both worker replies after startup; got {seen!r}")
    sleep(1)
verify("closed", None)
PY
