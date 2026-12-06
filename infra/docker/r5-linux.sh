#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/../.."
[[ ${GITHUB_ACTIONS:-} == true && ${QA_PROJECT:-} =~ ^e040qa-r5-[0-9]+-[0-9]+$ ]]
[[ ${QA_PRODUCTION_SHAPE:-} == 1 ]]
dir=$(mktemp -d "$RUNNER_TEMP/r5-evidence.XXXXXXXX")
printf 'R5_EVIDENCE=%s\n' "$dir" >> "$GITHUB_ENV"
q() { bash infra/docker/verify-queue.sh "$@"; }
dc() { q compose "$@"; }
probe() { dc exec -T api python - "$1" < infra/docker/r5-probe.py; }
cleanup() {
  local status=$?
  q events > "$dir/provider-events.json" 2>/dev/null || true
  dc logs --no-color > "$dir/compose.log" 2>&1 || true
  dc down --volumes > "$dir/cleanup.log" 2>&1 || true
  return "$status"
}
trap cleanup EXIT
q candidate
dc stop caddy web api beat service long
dc run --rm --no-deps api alembic downgrade 0013
for role in editor operator admin; do
  dc run --rm --no-deps api python -m app.cli create-user \
    --email "$role@example.org" --name "$role" --roles "$role" --password r5-synthetic-password
done
dc run --rm --no-deps -T api python - seed < infra/docker/r5-probe.py > "$dir/0013.json"
dc run --rm --no-deps api alembic upgrade 0016
dc run --rm --no-deps -T api python - manifest < infra/docker/r5-probe.py > "$dir/0016.json"
cmp "$dir/0013.json" "$dir/0016.json"
echo 'Migration 0013 → 0016 preserved users, persona, approved passport and historical spend.'
dc run --rm --no-deps api alembic check
sql() { dc exec -T postgres psql -XAtq -v ON_ERROR_STOP=1 -U lichnosti -d lichnosti -c "$1"; }
[[ $(sql 'select version_num from alembic_version') == 0016 ]]
[[ $(sql "SELECT extversion FROM pg_extension WHERE extname='vector'") == 0.8.0 ]]
actor=$(sql "SELECT id FROM users WHERE email='admin@example.org'")
epoch=$(cat /proc/sys/kernel/random/uuid)
export E040_OPEN_EPOCH=$epoch
cutover() { dc run --rm --no-deps api python -m scripts.queue_cutover "$@" --actor "$actor" --evidence 'Synthetic R5 QA'; }
cutover inventory
cutover open --epoch "$epoch"
cat > "$dir/worker-logging.yml" <<'YAML'
services:
  long:
    command: celery -A app.celery_app worker -Q lichnosti-long --hostname=long@%h --concurrency=1 --prefetch-multiplier=1 --loglevel=INFO
YAML
opened() { dc -f infra/docker/queue-open.yml -f "$dir/worker-logging.yml" "$@"; }
redelivery() {
  local scenario=$1
  for _ in {1..20}; do
    if dc logs --no-color long | grep -F "Task jobs.execute[r5-redelivery-$scenario] succeeded" > "$dir/redelivery-$scenario.txt"; then
      cat "$dir/redelivery-$scenario.txt"
      return
    fi
    sleep 1
  done
  return 1
}
opened config --format json |
  python3 -c 'import json,sys;c=json.load(sys.stdin);assert all(n.get("internal") for n in c["networks"].values());assert not any(s.get("ports") for s in c["services"].values())'
opened up -d --wait api long service beat web caddy
q ready open "$epoch"
q inject /v1/chat/completions r5
probe success | tee "$dir/success.txt"
redelivery success
q events | tee "$dir/provider-success.json" |
  python3 -c 'import json,sys;a=json.load(sys.stdin);assert len(a)==4 and len({x["request_id"] for x in a})==4,a'
q inject /v1/chat/completions r5-drop-check
probe lost | tee "$dir/lost.txt"
redelivery lost
q events | tee "$dir/provider-final.json" |
  python3 -c 'import json,sys;a=json.load(sys.stdin);assert len(a)==8 and len({x["request_id"] for x in a})==8,a'
