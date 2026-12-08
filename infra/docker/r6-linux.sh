#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/../.."
[[ ${GITHUB_ACTIONS:-} == true && ${QA_PROJECT:-} =~ ^e040qa-r6-[0-9]+-[0-9]+$ ]]
[[ ${QA_PRODUCTION_SHAPE:-} == 1 ]]
dir=$(mktemp -d "$RUNNER_TEMP/r6-evidence.XXXXXXXX")
printf 'R6_EVIDENCE=%s\n' "$dir" >> "$GITHUB_ENV"
q() { bash infra/docker/verify-queue.sh "$@"; }
dc() { q compose "$@"; }
cleanup() {
  local status=$?
  if [[ -n ${proxy:-} ]]; then kill "$proxy" 2>/dev/null || true; fi
  if (( status != 0 )); then
    for name in api long service beat; do
      printf '%s\n' "$name"
      dc exec -T "$name" cat /sys/fs/cgroup/memory.events 2>/dev/null || true
    done > "$dir/container-memory-events.txt"
  fi
  q events > "$dir/provider-events.json" 2>/dev/null || true
  dc logs --no-color > "$dir/compose.log" 2>&1 || true
  dc down --volumes > "$dir/cleanup.log" 2>&1 || true
  return "$status"
}
trap cleanup EXIT
q candidate
for role in editor operator admin; do
  dc exec -T api python -m app.cli create-user \
    --email "$role@example.org" --name "$role" --roles "$role" --password r5-synthetic-password
done
dc exec -T api python - sandbox-seed < infra/docker/r5-probe.py
sql() { dc exec -T postgres psql -XAtq -v ON_ERROR_STOP=1 -U lichnosti -d lichnosti -c "$1"; }
actor=$(sql "SELECT id FROM users WHERE email='admin@example.org'")
export E040_OPEN_EPOCH=$(cat /proc/sys/kernel/random/uuid)
cutover() { dc run --rm --no-deps api python -m scripts.queue_cutover "$@" --actor "$actor" --evidence 'Synthetic R6 QA'; }
cutover inventory
cutover open --epoch "$E040_OPEN_EPOCH"
opened() { dc -f infra/docker/queue-open.yml "$@"; }
opened config --format json |
  python3 -c 'import json,sys;c=json.load(sys.stdin);assert all(n.get("internal") for n in c["networks"].values());assert not any(s.get("ports") for s in c["services"].values())'
opened up -d --wait api long service beat web caddy
if [[ ${R65_SYNTHETIC_E2E:-0} == 1 ]]; then
  body=$(python3 - <<'PY'
import json
from pathlib import Path
fixture = json.loads(Path("apps/api/tests/fixtures/r65_profile_v2.json").read_text(encoding="utf-8"))
output = fixture["model_output"]
output["portrait_fragments"][2]["text"] += " 📚"
print(json.dumps({"choices": [{"message": {"content": json.dumps(output)}}], "model": "qa-model", "id": "qa-r65", "usage": {"cost_rub": 0.5}}))
PY
)
  q inject /v1/chat/completions reply --body "$body"
else
  q inject /v1/chat/completions r5
fi

# The runner can reach the private bridge directly. Expose a loopback-only browser endpoint
# to keep cookies and the nginx API proxy on the same origin.
web_id=$(dc ps -q web)
export R6_WEB_IP=$(docker inspect -f "{{(index .NetworkSettings.Networks \"${QA_PROJECT}_http\").IPAddress}}" "$web_id")
node - <<'JS' > "$dir/loopback.log" 2>&1 &
const http = require("node:http");
http.createServer((req, res) => {
  const upstream = http.request({
    hostname: process.env.R6_WEB_IP, path: req.url, method: req.method, headers: req.headers,
  }, (reply) => {
    res.writeHead(reply.statusCode, reply.headers);
    reply.pipe(res);
  });
  upstream.on("error", (error) => { res.writeHead(502); res.end(error.code); });
  req.pipe(upstream);
}).listen(4186, "127.0.0.1");
JS
proxy=$!
curl --retry 10 --retry-delay 1 --retry-connrefused -fsS http://localhost:4186/api/v1/ready
cd apps/web
spec=r6-sandbox
expected=4
if [[ ${R65_SYNTHETIC_E2E:-0} == 1 ]]; then
  spec=r65-studio
  expected=2
fi
R6_SYNTHETIC_E2E=1 E2E_BASE_URL=http://localhost:4186 \
  npm run e2e -- --workers=1 "e2e/$spec.spec.ts" --output="$dir/playwright" | tee "$dir/playwright.txt"
cd ../..
q events | tee "$dir/provider-success.json" |
  python3 -c 'import json,sys;a=json.load(sys.stdin);assert len(a)==int(sys.argv[1]) and len({x["request_id"] for x in a})==len(a),a' "$expected"
echo 'Browser reload and task reads generated 0 additional provider calls.'
