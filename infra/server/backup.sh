#!/usr/bin/env bash
# Ручной дамп PostgreSQL (--manual). Штатное расписание снято регламентом выпуска.
# Восстановление: gunzip -c FILE.sql.gz | docker compose -f docker-compose.prod.yml --env-file .env.prod exec -T postgres psql -U lichnosti lichnosti
set -euo pipefail
[[ ${1:-} == --manual ]] || { echo "Scheduled backups retired"; exit 0; }
umask 077  # в дампе хэши паролей — читать может только root
APP=/opt/lichnosti
DIR=${BACKUP_DIR:-/var/backups/lichnosti}
mkdir -p "$DIR"
chmod 700 "$DIR"
cd "$APP"
f="$DIR/lichnosti-$(date -u +%Y%m%d-%H%M).sql.gz"
docker compose -f docker-compose.prod.yml --env-file .env.prod exec -T postgres \
  pg_dump -U lichnosti --no-owner lichnosti | gzip -9 > "$f.tmp"
mv "$f.tmp" "$f"
echo "$(date -u +%FT%TZ) $(du -h "$f" | cut -f1) $f"
