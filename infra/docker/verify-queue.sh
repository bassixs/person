#!/usr/bin/env bash
# Run in a dedicated local Linux Docker environment from the QA checkout.
set -euo pipefail
cd "$(dirname "$0")/../.."
project=${QA_PROJECT:?Set QA_PROJECT to a fresh e040qa-... project name}
[[ $project =~ ^e040qa-[a-z0-9-]+$ ]] || exit 2
[[ $(docker context inspect --format '{{.Endpoints.docker.Host}}' "$(docker context show)") == unix://* ]]
[[ -z ${DOCKER_HOST:-} || $DOCKER_HOST == unix://* ]]
export QA_TLS_DIR="${TMPDIR:-/tmp}/${project}-tls"
dbuser=qa
dbname=qa
compose=(docker compose --env-file /dev/null -p "$project" -f infra/docker/queue-test.yml)
if [[ ${QA_PRODUCTION_SHAPE:-0} == 1 ]]; then
  [[ ${1:-} != up ]] || { echo "Use candidate for the production-shaped stack" >&2; exit 2; }
  dbuser=lichnosti
  dbname=lichnosti
  export E040_ENV_FILE="$QA_TLS_DIR/qa.env" E040_QA_PROJECT="$project"
  export E040_APP_IMAGE="$project-api:local" E040_BROKER_VOLUME="${QA_BROKER_VOLUME:-${project}_broker}"
  [[ $E040_BROKER_VOLUME == "${project}_"* ]]
  export POSTGRES_PASSWORD=synthetic SITE_ADDRESS=qa.localhost
  export LLM_BASE_URL=https://provider:8080/v1 LLM_MODEL=qa-model LLM_MODEL_CHECK=qa-model
  export LLM_MODEL_FINAL=qa-model EMBEDDING_MODEL=qa-embed DECISIONS_MODEL=qa-decisions
  compose=(docker compose --env-file "$E040_ENV_FILE" -p "$project" -f docker-compose.prod.yml -f infra/docker/queue-prod-test.yml)
fi
dc() { "${compose[@]}" "$@"; }
sql() { dc exec -T postgres psql -X -v ON_ERROR_STOP=1 -U "$dbuser" -d "$dbname" "$@"; }
h2_schema() {
  local target=$1
  [[ $target == "$dbname" || $target == qa_restore_0010 ]] || return 2
  local expected=${2:-0010} verified
  verified=$(dc exec -T postgres psql -XAt -v ON_ERROR_STOP=1 -v "expected=$expected" -U "$dbuser" -d "$target" <<'SQL'
SELECT (SELECT version_num=:'expected' FROM public.alembic_version)
 AND (SELECT count(*)=3 FROM information_schema.columns
      WHERE table_schema='public' AND table_name='queue_paid_attempts'
      AND (column_name,data_type,is_nullable) IN
      (('reservation_token','uuid','NO'),('reservation_epoch_id','uuid','NO'),
       ('send_consumed_at','timestamp with time zone','YES')))
 AND EXISTS (SELECT FROM pg_constraint WHERE conrelid='public.queue_paid_attempts'::regclass
      AND confrelid='public.queue_epochs'::regclass AND contype='f' AND convalidated
      AND pg_get_constraintdef(oid) LIKE 'FOREIGN KEY (reservation_epoch_id) REFERENCES queue_epochs(id)%');
SQL
  )
  [[ $verified == t ]] || { echo "H2 schema mismatch: $target" >&2; return 1; }
}
candidate_schema() {
  local expected verified
  expected=$(dc run --rm --no-deps api python -c 'from scripts.queue_ready import application_migration_head; print(application_migration_head())')
  h2_schema "$dbname" "$expected"
  if [[ $expected == 0013 ]]; then
    verified=$(sql -At <<'SQL'
SELECT (SELECT mode='closed' FROM public.queue_control WHERE id=1)
 AND (SELECT count(*)=2 FROM information_schema.columns
      WHERE table_schema='public' AND table_name='queue_paid_attempts'
      AND (column_name,data_type,is_nullable) IN
      (('budget_upper_rub','numeric','YES'),('tariff_version','character varying','YES')))
 AND to_regclass('public.uq_jobs_direct_action') IS NOT NULL
 AND to_regclass('public.uq_interview_active_persona') IS NOT NULL
 AND to_regclass('public.uq_knowledge_items_active_sha') IS NOT NULL
 AND to_regclass('public.ix_ai_skill_runs_profile_history') IS NOT NULL;
SQL
    )
    [[ $verified == t ]] || { echo "0013 schema or initial gate mismatch: $dbname" >&2; return 1; }
  fi
}
events() { dc exec -T provider python /qa/provider.py events; }
case ${1:-} in
  up|candidate)
    [[ -z $(docker ps -aq --filter "label=com.docker.compose.project=$project") ]]
    [[ -z $(docker volume ls -q --filter "label=com.docker.compose.project=$project") ]]
    if [[ $1 == candidate ]]; then
      : "${QA_CANDIDATE_SHA:?}" "${QA_LONG_QUEUE:?}" "${QA_SERVICE_QUEUE:?}"
      [[ $(git rev-parse HEAD) == "$QA_CANDIDATE_SHA" ]]
      [[ $QA_LONG_QUEUE == lichnosti-long && $QA_SERVICE_QUEUE == lichnosti-service ]]
      [[ ${QA_EXECUTION_ENABLED:-false} == false && -z ${QA_RUNTIME_EPOCH:-} ]]
      [[ -z $(git status --porcelain) ]]
      export QA_PROBE_DEPS=0 QA_CELERY_APP=app.celery_app
    else
      export QA_PROBE_DEPS=1 QA_CELERY_APP=tests.queue_fixture QA_LONG_QUEUE=qa-long QA_SERVICE_QUEUE=qa-service
    fi
    (umask 077
     mkdir "$QA_TLS_DIR"
     openssl req -x509 -newkey rsa:2048 -nodes -days 7 -subj /CN=provider \
       -addext subjectAltName=DNS:provider -keyout "$QA_TLS_DIR/provider.key" \
       -out "$QA_TLS_DIR/provider.crt")
    chmod 644 "$QA_TLS_DIR/provider.crt"
    if [[ ${QA_PRODUCTION_SHAPE:-0} == 1 ]]; then
      (umask 077; printf '%s\n' "LLM_BASE_URL=$LLM_BASE_URL" "LLM_API_KEY=synthetic" \
        "LLM_MODEL=$LLM_MODEL" "LLM_MODEL_CHECK=$LLM_MODEL_CHECK" "LLM_MODEL_FINAL=$LLM_MODEL_FINAL" \
        "EMBEDDING_MODEL=$EMBEDDING_MODEL" "DECISIONS_MODEL=$DECISIONS_MODEL" > "$E040_ENV_FILE")
      dc config --format json | python3 -c 'import json,sys; c=json.load(sys.stdin); sys.exit(0 if all(n.get("internal") for n in c["networks"].values()) and not any(s.get("ports") for s in c["services"].values()) else 1)'
    fi
    dc config --quiet
    dc build
    dc up -d --wait postgres redis provider
    dc run --rm --no-deps api alembic upgrade head
    if [[ $1 == candidate ]]; then candidate_schema; fi
    if [[ $1 == up ]]; then
      sql -c 'CREATE TABLE qa_probe_ticks(at timestamptz NOT NULL)'
    fi
    dc up -d api long service beat
    if [[ ${QA_PRODUCTION_SHAPE:-0} == 1 ]]; then
      dc up -d --wait web caddy
      bash infra/server/queue-ready.sh closed
    fi
    if [[ $1 == up ]]; then
      dc exec -T long celery -A tests.queue_fixture call qa.call --queue qa-long
      for _ in {1..45}; do
        if [[ $(sql -Atc 'SELECT count(*) FROM qa_probe_ticks') -gt 0 ]] &&
           [[ $(events | python3 -c 'import json,sys;print(len(json.load(sys.stdin)))') == 1 ]]; then
          echo 'Transport probe passed: one HTTP call and a committed beat tick'
          exit 0
        fi
        sleep 2
      done
      exit 1
    fi
    ;;
  ready) [[ ${QA_PRODUCTION_SHAPE:-0} == 1 ]]; shift; bash infra/server/queue-ready.sh "$@" ;;
  h2-schema) h2_schema "${2:-$dbname}" ;;
  sample)
    n=${2:-60}
    [[ $n =~ ^[1-9][0-9]*$ ]]
    for ((i=0; i<n; i++)); do
      date -u +%FT%TZ
      grep -E '^(MemAvailable|SwapFree):' /proc/meminfo
      grep -E '^pswp(in|out) ' /proc/vmstat
      df -Pk "$(docker info --format '{{.DockerRootDir}}')"
      docker stats --no-stream --format '{{.Name}} {{.CPUPerc}} {{.MemUsage}}' $(dc ps -q)
      sql -Atc 'SELECT count(*) FROM pg_stat_activity'
      dc exec -T redis redis-cli info persistence
      sleep 5
    done
    ;;
  compose) shift; dc "$@" ;;
  events) events ;;
  inject) shift; dc exec -T provider python /qa/provider.py set "$@" ;;
  *) echo 'Use up, candidate, compose, inject or events' >&2; exit 2 ;;
esac
