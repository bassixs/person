#!/usr/bin/env bash
# Existing VPS only. Operator stages and authorizes an exact release before invocation.
set -euo pipefail
umask 077
cd /opt/lichnosti
[[ ! -e /etc/cron.d/lichnosti-backup ]] || { echo "Retire the scheduled project backup before release" >&2; exit 1; }
sha=${1:?Usage: deploy.sh FULL_APPROVED_SHA}
[[ $sha =~ ^[0-9a-f]{40}$ && $(git rev-parse HEAD) == "$sha" ]]
[[ -z $(git status --porcelain --untracked-files=normal) ]]
[[ -f .env.prod && $(stat -c %a .env.prod) == 600 ]]
# Always use the production project and the base (externally disabled) configuration.
unset COMPOSE_FILE E040_QA_PROJECT E040_OPEN_EPOCH E040_APP_IMAGE
export COMPOSE_PROJECT_NAME=lichnosti E040_ENV_FILE=.env.prod
dc() { docker compose -p lichnosti -f docker-compose.prod.yml --env-file .env.prod "$@"; }
sql() { dc exec -T postgres psql -XAt -v ON_ERROR_STOP=1 -U lichnosti -d lichnosti -c "$1"; }
exec 9>/run/lock/lichnosti-release.lock
flock -n 9 || { echo "Another release is active" >&2; exit 1; }
dc config --quiet
images=$(dc config --images)
grep -Fxq "lichnosti-e040-api:$sha" <<< "$images" || { echo "Pin E040_APP_IMAGE in .env.prod to the approved SHA" >&2; exit 1; }
pg_id=$(dc ps --status running -q postgres)
[[ -n $pg_id && $(docker inspect --format '{{range .Mounts}}{{if eq .Destination "/var/lib/postgresql/data"}}{{.Name}}{{end}}{{end}}' "$pg_id") == lichnosti_pgdata ]]
revision=$(sql 'SELECT version_num FROM alembic_version')
if [[ $revision != 0009 ]]; then
  [[ $(sql "SELECT mode FROM queue_control WHERE id=1") == closed ]] ||
    { echo "Drain, reconcile and close the existing queue first" >&2; exit 1; }
fi
[[ -z $(docker ps -q --filter label=com.docker.compose.project=lichnosti --filter label=com.docker.compose.service=rollback-api) ]]
[[ $(sql "SELECT extversion FROM pg_extension WHERE extname='vector'") == 0.8.0 ]]
data_root=$(docker info --format '{{.DockerRootDir}}')
mkdir -p /var/backups/lichnosti
check_space() {
  local path size_kib
  size_kib=$(sql 'SELECT pg_database_size(current_database()) / 1024 + 1')
  for path in /var/backups/lichnosti "$data_root"; do
    [[ $(df -Pk "$path" | awk 'END{print $4}') -ge $((8388608 + size_kib)) ]] ||
      { echo "Insufficient room for backup plus 8 GiB free" >&2; return 1; }
  done
}
check_space
dir=$(mktemp -d "/var/backups/lichnosti/e040-${sha:0:12}-XXXXXXXX")
# Keep the actual previous images locally, including the web build, before replacing tags.
for name in api web postgres; do
  id=$(dc ps --all -q "$name")
  [[ -n $id && $id != *$'\n'* ]]
  image=$(docker inspect --format '{{.Image}}' "$id")
  docker image tag "$image" "lichnosti-before-$name:$(basename "$dir")"
  printf '%s %s\n' "$name" "$image" >> "$dir/images"
done
dc build api web
# Verify the existing revision belongs to this image's linear history before stopping services.
target=$(dc run --rm --no-deps api python -c "from scripts.queue_ready import application_migration_head; print(application_migration_head())")
dc run --rm --no-deps api python -c "import sys; from pathlib import Path; from alembic.script import ScriptDirectory; d=ScriptDirectory(str(Path('/app/alembic'))); head=d.get_current_head(); revisions={r.revision for r in d.iterate_revisions(head, 'base')}; sys.exit(0 if sys.argv[1] in revisions else 1)" "$revision"
dc pull redis
check_space
# Stop ingress and all writers first, including the 0009 in-process scheduler.
close_ingress_on_failure() {
  local status=$?
  if ((status != 0)); then dc stop caddy web || true; fi
  return "$status"
}
trap close_ingress_on_failure EXIT
dc stop caddy web api beat service long
echo "Maintenance active. On error keep ingress and execution closed. Evidence: $dir"
dc exec -T postgres pg_dump -U lichnosti --no-owner lichnosti | gzip > "$dir/pre.sql.gz"
gzip -t "$dir/pre.sql.gz"
(cd "$dir" && sha256sum pre.sql.gz > SHA256SUMS && sha256sum -c SHA256SUMS)
dc up -d --wait --wait-timeout 180 postgres redis
[[ $(sql 'SELECT version_num FROM alembic_version') == "$revision" ]]
dc run --rm --no-deps api alembic upgrade head
[[ $(sql 'SELECT version_num FROM alembic_version') == "$target" ]]
[[ $(sql 'SELECT mode FROM queue_control WHERE id=1') == closed ]]
# This script never writes an epoch or authorizes history.
dc up -d --wait --wait-timeout 180 api long service beat web caddy
for attempt in 1 2 3; do
  if bash infra/server/queue-ready.sh closed; then break; fi
  ((attempt < 3)) || exit 1
  sleep 5
done
printf 'Candidate %s started closed. Verified backup: %s\n' "$sha" "$dir"
