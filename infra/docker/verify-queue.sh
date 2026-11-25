#!/usr/bin/env bash
# Run in a dedicated local Linux Docker environment from the QA checkout.
set -euo pipefail
cd "$(dirname "$0")/../.."
project=${QA_PROJECT:?Set QA_PROJECT to a fresh e040qa-... project name}
[[ $project =~ ^e040qa-[a-z0-9-]+$ ]] || exit 2
[[ $(docker context inspect --format '{{.Endpoints.docker.Host}}' "$(docker context show)") == unix://* ]]
[[ -z ${DOCKER_HOST:-} || $DOCKER_HOST == unix://* ]]
dc() { docker compose --env-file /dev/null -p "$project" -f infra/docker/queue-test.yml "$@"; }
sql() { dc exec -T postgres psql -X -v ON_ERROR_STOP=1 -U qa -d qa "$@"; }
events() { dc exec -T provider python /qa/provider.py events; }
case ${1:-} in
  up|candidate)
    [[ -z $(docker ps -aq --filter "label=com.docker.compose.project=$project") ]]
    [[ -z $(docker volume ls -q --filter "label=com.docker.compose.project=$project") ]]
    if [[ $1 == candidate ]]; then
      : "${QA_CANDIDATE_SHA:?}" "${QA_LONG_QUEUE:?}" "${QA_SERVICE_QUEUE:?}"
      [[ $(git rev-parse HEAD) == "$QA_CANDIDATE_SHA" && $QA_LONG_QUEUE != "$QA_SERVICE_QUEUE" ]]
      [[ -z $(git status --porcelain) ]]
      export QA_PROBE_DEPS=0 QA_CELERY_APP=app.celery_app
    else
      export QA_PROBE_DEPS=1 QA_CELERY_APP=tests.queue_fixture QA_LONG_QUEUE=qa-long QA_SERVICE_QUEUE=qa-service
    fi
    dc config --quiet
    dc build
    dc up -d --wait postgres redis provider
    dc run --rm --no-deps api alembic upgrade head
    if [[ $1 == up ]]; then
      sql -c 'CREATE TABLE qa_probe_ticks(at timestamptz NOT NULL)'
    fi
    dc up -d api long service beat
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
