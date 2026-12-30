#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."
fixture_dir=$(mktemp -d "${TMPDIR:-/tmp}/infrapulse-outbox.XXXXXXXX")
project="ip012-$(basename "$fixture_dir" | tr '[:upper:]' '[:lower:]' | cut -d. -f2)"
compose=(docker compose --env-file /dev/null -p "$project" -f compose.yaml -f backend/verification/outbox.compose.yaml)

export INFRAPULSE_SECRETS_DIR="$fixture_dir"
export IP012_COMPOSE_PROJECT="$project"
cleanup() {
  local status=$?
  trap - EXIT
  if [[ $status -ne 0 ]]; then
    "${compose[@]}" ps -a >&2 || true
  fi
  "${compose[@]}" down -v --timeout 10 || status=1
  rm -rf -- "$fixture_dir"
  exit "$status"
}
trap cleanup EXIT

python3 scripts/setup_secrets.py "$fixture_dir"
"${compose[@]}" up -d --wait --wait-timeout 120 postgres rabbitmq
"${UV:-uv}" run --locked pytest -v -m integration backend/verification/test_outbox_compose.py
