#!/usr/bin/env bash
# Ручной дамп PostgreSQL (--manual). Штатное расписание снято регламентом выпуска.
# Порядок восстановления в отдельную БД см. docs/POLISH-00-EXECUTION.md.
set -euo pipefail
[[ ${1:-} == --manual ]] || { echo "Scheduled backups retired"; exit 0; }
umask 077
cd "$(dirname "$0")/../.."
dir=${BACKUP_DIR:-/var/backups/lichnosti}
mkdir -p "$dir"
chmod 700 "$dir"
stamp=$(date -u +%Y%m%d-%H%M%S)
temp=$(mktemp "$dir/.lichnosti-$stamp-XXXXXXXX.tmp")
trap 'rm -f -- "$temp"' EXIT
name=${temp##*/}
archive="$dir/${name:1:-4}.sql.gz"
docker compose -f docker-compose.prod.yml --env-file .env.prod exec -T postgres \
  pg_dump -U lichnosti --no-owner lichnosti | gzip -9 > "$temp"
gzip -t "$temp"
# Publish only a validated archive. An existing pathname is never overwritten.
ln -- "$temp" "$archive"
sha256sum -- "$archive"
echo "$(date -u +%FT%TZ) $(du -h "$archive" | cut -f1) $archive"
