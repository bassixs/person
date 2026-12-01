#!/usr/bin/env bash
# Read-only probes plus one ephemeral, non-domain Celery message.
set -euo pipefail
cd "$(dirname "$0")/../.."
case ${1:-} in
  closed) [[ $# == 1 ]] ;;
  open) [[ $# == 2 ]] ;;
  *) echo "Usage: queue-ready.sh closed | open EPOCH" >&2; exit 2 ;;
esac
dc=(docker compose -p "${E040_QA_PROJECT:-lichnosti}" -f docker-compose.prod.yml --env-file "${E040_ENV_FILE:-.env.prod}")
if [[ -n ${E040_QA_PROJECT:-} ]]; then
  [[ $E040_QA_PROJECT =~ ^e040qa-[a-z0-9-]+$ ]]
  dc+=(-f infra/docker/queue-prod-test.yml)
fi
"${dc[@]}" exec -T api python -c "import json,urllib.request as u; from scripts.queue_ready import application_migration_head; r=json.load(u.urlopen('http://localhost:8000/api/v1/ready',timeout=3)); exit(0 if (r['status'],r['migration'])==('ready',application_migration_head()) else 1)"
echo "APP_READY (API + current PostgreSQL schema); checking queue transport and admission"
for name in postgres redis api web caddy long service beat; do
  ids=$("${dc[@]}" ps --status running -q "$name")
  [[ -n $ids && $ids != *$'\n'* ]] || { echo "Expected one running $name" >&2; exit 1; }
done
"${dc[@]}" exec -T beat python -c "from pathlib import Path; args=Path('/proc/1/cmdline').read_bytes().split(b'\x00'); exit(0 if b'beat' in args and b'app.celery_app' in args else 1)"
for name in api long service beat; do
  "${dc[@]}" exec -T "$name" python -m scripts.queue_ready runtime "$@"
done
timeout 100s "${dc[@]}" exec -T api python -m scripts.queue_ready verify "$@"
if [[ $1 == closed ]]; then
  echo 'APP_READY / QUEUE_CLOSED (transport verified, execution disabled)'
else
  echo 'APP_READY / QUEUE_READY (approved epoch verified)'
fi
