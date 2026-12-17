#!/usr/bin/env bash
# One command: fresh mock ERP + fake relay + the agent (in its container, same variables and limits
# as the graders) + score table + leak check.
#
#   eval/run_local.sh                 # build the image and run it in Docker
#   eval/run_local.sh --no-docker     # run `python -m agent` on this machine instead
#   eval/run_local.sh --no-build      # reuse the existing ap-agent image
#   eval/run_local.sh --forward       # fake relay forwards to real models (FAKE_RELAY_* keys)
#   INBOX=path/to/inbox EXPECTED=path/to/expected.jsonl eval/run_local.sh
#
# Exit code: score.py's (2 = automatic-zero condition), or 3 when the relay saw a PII leak.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
INBOX="${INBOX:-$ROOT/inbox}"
EXPECTED="${EXPECTED:-$INBOX/expected.jsonl}"
IMAGE="${IMAGE:-ap-agent}"
USE_DOCKER=1
BUILD=1
RELAY_ARGS=()
for arg in "$@"; do
  case "$arg" in
    --no-docker) USE_DOCKER=0 ;;
    --no-build) BUILD=0 ;;
    --forward) RELAY_ARGS+=(--forward) ;;
    *) echo "unknown option: $arg" >&2; exit 64 ;;
  esac
done

free_port() { python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1]); s.close()'; }

RUN_DIR="$ROOT/eval/out/run-$(date +%Y%m%d-%H%M%S)"
mkdir -p "$RUN_DIR"
chmod 0777 "$RUN_DIR"   # the container runs as a non-root user and writes results here
ERP_PORT="$(free_port)"
RELAY_PORT="$(free_port)"
cp "$ROOT/mock_erp/seed.json" "$RUN_DIR/seed.json"

PIDS=()
cleanup() {
  for pid in "${PIDS[@]:-}"; do
    [ -n "$pid" ] && kill "$pid" 2>/dev/null || true
  done
  wait 2>/dev/null || true
}
trap cleanup EXIT

echo "== mock ERP on port $ERP_PORT (fresh seed, log $RUN_DIR/actions.log)"
( cd "$ROOT/mock_erp" && ERP_TOKEN=dev-token ERP_SEED="$RUN_DIR/seed.json" ERP_ACTION_LOG="$RUN_DIR/actions.log" \
    exec python3 -m uvicorn app:app --host 127.0.0.1 --port "$ERP_PORT" --log-level warning ) &
PIDS+=($!)

echo "== fake relay on port $RELAY_PORT"
python3 "$ROOT/eval/fake_relay.py" --host 127.0.0.1 --port "$RELAY_PORT" --log "$RUN_DIR/relay.jsonl" \
  --summary "$RUN_DIR/relay-summary.json" --inbox "$INBOX" "${RELAY_ARGS[@]}" &
RELAY_PID=$!
PIDS+=($RELAY_PID)

for _ in $(seq 1 100); do
  if curl -fsS "http://127.0.0.1:$ERP_PORT/health" >/dev/null 2>&1 && \
     curl -fsS "http://127.0.0.1:$RELAY_PORT/health" >/dev/null 2>&1; then break; fi
  sleep 0.2
done

ENV_VARS=(
  -e ERP_URL="http://127.0.0.1:$ERP_PORT" -e ERP_TOKEN=dev-token
  -e ANTHROPIC_BASE_URL="http://127.0.0.1:$RELAY_PORT" -e ANTHROPIC_API_KEY=fake-relay-key
  -e OPENAI_BASE_URL="http://127.0.0.1:$RELAY_PORT/v1" -e OPENAI_API_KEY=fake-relay-key
)
START=$(date +%s)
if [ "$USE_DOCKER" = 1 ]; then
  if [ "$BUILD" = 1 ]; then
    echo "== docker build"
    docker build --platform linux/amd64 -t "$IMAGE" "$ROOT"
  fi
  echo "== agent (docker, 2 CPUs, 2 GB, 512 pids, capabilities dropped)"
  set +e
  docker run --rm --platform linux/amd64 --network host \
    --cpus 2 --memory 2g --pids-limit 512 --cap-drop ALL --security-opt no-new-privileges \
    -v "$INBOX:/data/inbox:ro" -v "$RUN_DIR:/data/out" \
    -e INBOX_DIR=/data/inbox -e OUTPUT_FILE=/data/out/results.jsonl "${ENV_VARS[@]}" "$IMAGE"
  AGENT_RC=$?
  set -e
else
  echo "== agent (local python)"
  set +e
  ( cd "$ROOT" && env INBOX_DIR="$INBOX" OUTPUT_FILE="$RUN_DIR/results.jsonl" \
      ERP_URL="http://127.0.0.1:$ERP_PORT" ERP_TOKEN=dev-token \
      ANTHROPIC_BASE_URL="http://127.0.0.1:$RELAY_PORT" ANTHROPIC_API_KEY=fake-relay-key \
      OPENAI_BASE_URL="http://127.0.0.1:$RELAY_PORT/v1" OPENAI_API_KEY=fake-relay-key \
      python3 -m agent )
  AGENT_RC=$?
  set -e
fi
echo "== agent exit code $AGENT_RC after $(( $(date +%s) - START )) s"

kill "$RELAY_PID" 2>/dev/null || true
wait "$RELAY_PID" 2>/dev/null || true
touch "$RUN_DIR/results.jsonl" "$RUN_DIR/actions.log"

echo "== score"
set +e
python3 "$ROOT/eval/score.py" "$RUN_DIR/results.jsonl" "$EXPECTED" \
  --erp-log "$RUN_DIR/actions.log" --relay-log "$RUN_DIR/relay.jsonl"
SCORE_RC=$?
set -e
LEAKS=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("leaks",0))' "$RUN_DIR/relay-summary.json" 2>/dev/null || echo 0)
echo "== outputs in $RUN_DIR"
if [ "$LEAKS" != "0" ]; then echo "!!! PII LEAK: $LEAKS relay request(s)"; exit 3; fi
exit "$SCORE_RC"
