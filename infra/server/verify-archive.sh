#!/usr/bin/env bash
# Offline proof before downgrade: keep the dump, manifests and separate restored database.
set -euo pipefail
umask 077
cd "$(dirname "$0")/../.."
dc() { docker compose -p lichnosti -f docker-compose.prod.yml --env-file .env.prod "$@"; }
sql() { dc exec -T -e "PGOPTIONS=-c timezone=GMT -c DateStyle=ISO,YMD -c bytea_output=hex -c extra_float_digits=3" postgres psql -XAtq -v ON_ERROR_STOP=1 -U lichnosti -d "$1" -c "$2"; }
[[ -z $(docker ps -q --filter label=com.docker.compose.project=lichnosti --filter label=com.docker.compose.service=rollback-api) ]]
for name in api long service beat; do [[ -z $(dc ps --status running -q "$name") ]]; done
target=$(dc run --rm --no-deps api python -c 'from scripts.queue_ready import application_migration_head; print(application_migration_head())')
[[ $(sql lichnosti 'SELECT version_num FROM alembic_version') == "$target" ]]
[[ $(sql lichnosti 'SELECT mode FROM queue_control WHERE id=1') == closed ]]
mkdir -p /var/backups/lichnosti
# Allow space for the copy, sort spill and local archive, in addition to the VPS reserve.
size_kib=$(sql lichnosti "SELECT pg_database_size(current_database()) / 1024 + 1")
for path in /var/backups/lichnosti "$(docker info --format '{{.DockerRootDir}}')"; do
  [[ $(df -Pk "$path" | awk 'END{print $4}') -ge $((8388608 + 3 * size_kib)) ]] ||
    { echo "Insufficient headroom for backup and proof database" >&2; exit 1; }
done
dir=$(mktemp -d /var/backups/lichnosti/rollback-schema-XXXXXXXX)
archive=lichnosti_proof_$(date -u +%Y%m%d%H%M%S)_$$
# createdb refuses an existing database. The production name is never a restore target.
dc exec -T postgres pg_dump -U lichnosti --no-owner lichnosti | gzip > "$dir/archive.sql.gz"
gzip -t "$dir/archive.sql.gz"
(cd "$dir" && sha256sum archive.sql.gz > SHA256SUMS && sha256sum -c SHA256SUMS)
dc exec -T postgres createdb -U lichnosti -T template0 "$archive"
gzip -dc "$dir/archive.sql.gz" | dc exec -T postgres psql -Xq -v ON_ERROR_STOP=1 -U lichnosti -d "$archive" >/dev/null

manifest() {
  local db=$1 names name count digest
  names=$(sql "$db" "SELECT tablename FROM pg_tables WHERE schemaname='public' ORDER BY tablename")
  [[ -n $names ]]
  while read -r name; do
    [[ $name =~ ^[a-z_][a-z_0-9]*$ ]]
    count=$(sql "$db" "SELECT count(*) FROM public.\"$name\"")
    digest=$(sql "$db" "COPY (SELECT row_to_json(t)::text AS line FROM public.\"$name\" t ORDER BY row_to_json(t)::text COLLATE \"C\") TO STDOUT" | sha256sum)
    printf '%s %s %s\n' "$name" "$count" "${digest%% *}"
  done <<< "$names"
}
manifest lichnosti > "$dir/before.manifest"
manifest "$archive" > "$dir/restored.manifest"
cmp "$dir/before.manifest" "$dir/restored.manifest"
printf 'Verified archive %s, isolated database %s. Inspect payment chains before downgrade.\n' "$dir" "$archive"
