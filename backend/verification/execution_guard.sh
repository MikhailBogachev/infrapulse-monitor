#!/usr/bin/env bash
# All I/O uses a fresh Compose project and its private, internal control network.
set -Eeuo pipefail

mode=${1:-local}
[[ $mode == local || $mode == native ]] || exit 2
if [[ $mode == native ]]; then
  if [[ $(uname -s) != Linux || $EUID != 0 ]]; then
    echo "Use a disposable native Linux runner and sudo make test-linux-execution-guard." >&2
    exit 2
  fi
  unset DOCKER_CONTEXT
  export DOCKER_HOST=unix:///var/run/docker.sock
  engine=$(docker info --format '{{.OperatingSystem}} {{.CgroupVersion}}')
  if [[ $engine == *Docker\ Desktop* || $engine != *' 2' ]]; then
    echo "Native Docker Engine with cgroup v2 is required (found $engine)." >&2
    exit 2
  fi
fi

export IP014_FIXTURE_DIR
IP014_FIXTURE_DIR=$(mktemp -d "${TMPDIR:-/tmp}/infrapulse-guard.XXXXXXXX")
export COMPOSE_PROJECT_NAME="ip014-$(basename "$IP014_FIXTURE_DIR" | tr '[:upper:]' '[:lower:]' | cut -d. -f2)"
export INFRAPULSE_SECRETS_DIR="$IP014_FIXTURE_DIR/secrets"
export INFRAPULSE_ENVIRONMENT=testing
export INFRAPULSE_PORT=8080
export PYTHONPATH="$PWD/backend/src"
compose=(docker compose --env-file /dev/null -f compose.yaml -f backend/verification/execution_guard.compose.yaml)
old=
successor=
cleanup() {
  local status=$?
  trap - EXIT
  if (( status != 0 )); then
    "${compose[@]}" ps -a >&2 || true
    "${compose[@]}" logs --tail=80 worker-checks guard-target migrate >&2 || true
  fi
  if [[ -n $successor ]]; then
    if (( status != 0 )); then docker logs "$successor" >&2 || true; fi
    docker rm -f "$successor" >/dev/null 2>&1 || true
  fi
  "${compose[@]}" down -v --timeout 5 || status=1
  rm -r -- "$IP014_FIXTURE_DIR"
  exit "$status"
}
trap cleanup EXIT
trap 'echo "IP-014 fixture failed at line $LINENO" >&2' ERR

chmod 755 "$IP014_FIXTURE_DIR"
mkdir -m 755 "$IP014_FIXTURE_DIR/proofs"
python3 scripts/setup_secrets.py "$INFRAPULSE_SECRETS_DIR"
openssl req -x509 -newkey rsa:2048 -nodes -days 1 -subj '/CN=InfraPulse Guard Fixture' \
  -addext 'subjectAltName=IP:10.214.14.20' \
  -keyout "$IP014_FIXTURE_DIR/key.pem" -out "$IP014_FIXTURE_DIR/cert.pem" \
  >"$IP014_FIXTURE_DIR/openssl.log" 2>&1
chmod 644 "$IP014_FIXTURE_DIR"/{cert,key}.pem

if [[ $mode == local && -n ${IP014_BASE_IMAGE:-} ]]; then
  # The tagged image supplies locked dependencies. Application and migrations
  # still come from this checkout when reusing an existing local image.
  docker tag "$IP014_BASE_IMAGE" "${COMPOSE_PROJECT_NAME}-backend:stage04"
  cat >"$IP014_FIXTURE_DIR/source.yaml" <<'YAML'
services:
  api:
    environment: {PYTHONPATH: "/checkout:/ip014"}
    volumes: [./backend/src:/checkout:ro]
  worker-checks:
    environment: {PYTHONPATH: "/checkout:/ip014"}
    volumes: [./backend/src:/checkout:ro]
  guard-target:
    environment: {PYTHONPATH: "/checkout:/ip014"}
    volumes: [./backend/src:/checkout:ro]
  migrate:
    environment: {PYTHONPATH: /checkout}
    volumes: [./backend/src:/checkout:ro, ./backend/migrations:/app/backend/migrations:ro]
YAML
  compose+=(-f "$IP014_FIXTURE_DIR/source.yaml")
else
  "${compose[@]}" build api
fi

"${compose[@]}" up -d --wait --wait-timeout 90 postgres rabbitmq redis migrate api
"${compose[@]}" exec -T postgres psql -X -v ON_ERROR_STOP=1 -U infrapulse_admin -d infrapulse <<'SQL'
INSERT INTO user_account VALUES ('00000000-0000-0000-0000-00000000008d', 'ip014@example.test', 'fixture', now());
INSERT INTO workspace VALUES (
  '00000000-0000-0000-0000-00000000008e', '00000000-0000-0000-0000-00000000008d',
  'IP-014 fixture', now(), now()
);
CREATE TABLE ip014_fixture_result (label text PRIMARY KEY, execution_id uuid NOT NULL UNIQUE, status integer);
GRANT INSERT, SELECT ON ip014_fixture_result TO infrapulse_app;
SQL

observer() { "${compose[@]}" exec -T api python -m execution_guard_fixture "$@"; }
start_worker() { "${compose[@]}" up -d --wait --wait-timeout 40 --no-deps worker-checks; }
observer seed
"${compose[@]}" up -d --no-deps guard-target
start_worker
observer races
for pair in 'kill 2 3' 'deadline 4 5'; do
  read -r action old_sequence new_sequence <<<"$pair"
  observer "$action" "$old_sequence"
  "${compose[@]}" exec -T worker-checks python -m execution_guard_fixture wait-child
  observer after-child "$action" "$new_sequence"
done

old=$("${compose[@]}" ps -q worker-checks)
start_successor() {
  # A separate queue proves that this delivery ran in the other container.
  successor="${COMPOSE_PROJECT_NAME}-successor"
  "${compose[@]}" run -d --no-deps -T --name "$successor" worker-checks \
    celery -A execution_guard_fixture:app worker -Q ip014-successor --pool=prefork \
    --concurrency=2 -n 'guard-successor@%h' --pidfile=/tmp/infrapulse-worker.pid >/dev/null
  local deadline=$((SECONDS+35))
  until [[ $(docker inspect -f '{{.State.Health.Status}}' "$successor") == healthy ]]; do
    (( SECONDS < deadline ))
    sleep 0.2
  done
}
stop_successor() {
  docker stop --time 15 "$successor" >/dev/null
  [[ $(docker wait "$successor") == 0 ]]
  docker rm "$successor" >/dev/null
  successor=
}
start_successor
observer replace-start
previous=$(observer generation)
if [[ $mode == native ]]; then
  host_proof=(python3 -m infrapulse.execution.host_exit --proof-dir "$IP014_FIXTURE_DIR/proofs")
  "${host_proof[@]}" capture "$old"
  if "${host_proof[@]}" attest "$old"; then
    echo "Host accepted proof while the old generation was alive" >&2
    exit 1
  fi
  [[ ! -e $IP014_FIXTURE_DIR/proofs/$previous ]]
fi

observer cross-live
stop_successor
docker kill --signal KILL "$old" >/dev/null
[[ $(docker wait "$old") == 137 ]]
start_successor
observer no-proof missing-proof
if [[ $mode == native ]]; then
  printf '%s\n' 'different generation' >"$IP014_FIXTURE_DIR/proofs/$previous"
  chmod 644 "$IP014_FIXTURE_DIR/proofs/$previous"
  observer no-proof mismatched-proof
  "${host_proof[@]}" attest "$old"
  observer replacement
else
  echo "INCOMPLETE: host attestation and recovery after replacement require a native Linux runner."
fi
stop_successor
echo "IP-014 fixture completed ($mode)."
