#!/usr/bin/env bash
# The topology and the production host rules are confined to a fresh network namespace.
set -Eeuo pipefail
if [[ $(uname -s) != Linux || $EUID != 0 || -z ${1:-} ]]; then
  echo "Use a disposable native Linux runner and sudo make test-linux-egress." >&2
  exit 2
fi
for ns in net mnt; do
  [[ $(readlink "/proc/self/ns/$ns") != "$(readlink "/proc/1/ns/$ns")" ]] || exit 2
done
[[ $(readlink /proc/self/ns/net) != "$1" && $(ip -o link show | wc -l) == 1 ]] || exit 2
unset DOCKER_CONTEXT
export DOCKER_HOST=unix:///var/run/docker.sock
[[ $(docker info --format '{{.OperatingSystem}}') != *Docker\ Desktop* ]] || exit 2
mount --make-rprivate /
mount -t tmpfs -o mode=0755 tmpfs /run/lock

repo=$(pwd)
fixture="$repo/spikes/egress_fixture.py"
checks="$repo/backend/verification/linux_egress_fixture.py"
image=python:3.13.12-slim-bookworm
lab=$(mktemp -d)
chmod 755 "$lab"
export PYTHONPATH="$repo/backend/src:$repo/spikes"
worker=
pids=()
cleanup() {
  local result=$?
  trap - EXIT
  if (( result != 0 )); then
    nft list ruleset || true
    if [[ -n $worker ]]; then
      docker logs "$worker" || true
      local pid
      pid=$(docker inspect -f '{{.State.Pid}}' "$worker" || echo 0)
      if ((pid > 0)); then nsenter -t "$pid" -n nft list ruleset || true; fi
    fi
  fi
  if [[ -n $worker ]]; then docker rm -f "$worker" >/dev/null || result=1; fi
  if (( ${#pids[@]} )); then
    kill "${pids[@]}" 2>/dev/null || true
    for pid in "${pids[@]}"; do wait "$pid" || true; done
  fi
  rm -r -- "$lab"
  exit "$result"
}
trap cleanup EXIT
trap 'echo "Linux egress assertion failed at line $LINENO: $BASH_COMMAND" >&2' ERR

ip link set lo up
sysctl -qw net.ipv4.ip_forward=1 net.ipv6.conf.all.forwarding=1
for specification in ip013-control:70 ip013-edge:71 resolver:72 targets:73 unlisted:74; do
  bridge=${specification%:*}
  segment=${specification#*:}
  ip link add "$bridge" type bridge
  ip addr add "10.213.$segment.1/24" dev "$bridge"
  ip -6 addr add "fd42:213:$segment::1/64" dev "$bridge" nodad
  ip link set "$bridge" up
done
ip addr add 10.213.73.9/32 dev lo
ip -6 addr add fd42:213:73::9/128 dev lo nodad

python3 - "$lab/policy.json" <<'PY'
import json
import sys
from pathlib import Path

policy = json.loads(Path("infra/egress-policy.example.json").read_text())
policy.update(
    version="linux-fixture-v1",
    extra_ports=[18080],
    internal=["10.213.73.0/24", "fd42:213:73::/64"],
    protected=["10.213.73.3/32", "fd42:213:73::3/128"],
)
Path(sys.argv[1]).write_text(json.dumps(policy))
PY
sed 's/linux-fixture-v1/stale-version/' "$lab/policy.json" > "$lab/stale.json"

endpoint() {
  local role=$1 bridge=$2 segment=$3 host=$4
  shift 4
  local host_veth=$role
  if [[ $role == alias ]]; then
    host_veth=fx-alias
  fi
  local ip4="10.213.$segment.$host" ip6="fd42:213:$segment::$host"
  unshare --net -- python3 "$fixture" serve "$role" "$ip4" "$ip6" "$@" &
  local pid=$!
  pids+=("$pid")
  local deadline=$((SECONDS+5))
  until [[ $(readlink "/proc/$pid/ns/net") != "$(readlink /proc/self/ns/net)" ]]; do
    (( SECONDS < deadline ))
    sleep 0.05
  done
  ip link add "$host_veth" type veth peer name eth0 netns "$pid"
  ip link set "$host_veth" master "$bridge" up
  nsenter -t "$pid" -n ip addr add "$ip4/24" dev eth0
  nsenter -t "$pid" -n ip -6 addr add "$ip6/64" dev eth0 nodad
  nsenter -t "$pid" -n ip link set eth0 up
  nsenter -t "$pid" -n ip route add default via "10.213.$segment.1"
  nsenter -t "$pid" -n ip -6 route add default via "fd42:213:$segment::1"
  python3 "$fixture" ready "$role" "$ip4" "$ip6" "$@"
  if [[ $role == dns ]]; then
    local address
    for address in "$ip4" "$ip6"; do
      nsenter -t "$pid" -n python3 "$checks" serve-dns "$address" &
      pids+=("$!")
      python3 "$checks" wait-dns "$address"
    done
  fi
}
endpoint db ip013-control 70 2 5432 18080
endpoint amqp ip013-control 70 3 5672 5432
endpoint dns resolver 72 2 53 18080
endpoint allowed targets 73 2 18080 18081
endpoint protected targets 73 3 18080
endpoint alias targets 73 8 18080
endpoint unapproved unlisted 74 2 18080
python3 "$fixture" serve host 10.213.73.9 fd42:213:73::9 18080 &
pids+=("$!")
python3 "$fixture" ready host 10.213.73.9 fd42:213:73::9 18080

# Both aliases are reachable before translation and would reach live denied listeners.
nft -f - <<'RULES'
table inet ip013_fixture_nat {
  chain translate {
    type nat hook prerouting priority dstnat; policy accept;
    iifname "ip013-edge" ip daddr 10.213.73.8 tcp dport 18080 dnat ip to 10.213.73.3
    iifname "ip013-edge" ip6 daddr fd42:213:73::8 tcp dport 18080 dnat ip6 to fd42:213:73::3
  }
}
RULES

new_worker() {
  worker=$(docker create --pull never --network none --cap-drop ALL \
    --security-opt no-new-privileges --read-only --user 10001:10001 \
    --label com.docker.compose.service=worker-checks --label org.infrapulse.egress=host-managed \
    --tmpfs /tmp --tmpfs /run/egress-admission:rw,noexec,nosuid,nodev,mode=0755 \
    -e PYTHONPATH=/checkout:/fixture \
    --mount "type=bind,source=$repo/backend/src,target=/checkout,readonly" \
    --mount "type=bind,source=$checks,target=/fixture/linux_egress_fixture.py,readonly" \
    --mount "type=bind,source=$fixture,target=/fixture/egress_fixture.py,readonly" \
    --mount "type=bind,source=$lab/policy.json,target=/run/infrapulse-policy.json,readonly" \
    "$image" python -m infrapulse.egress.start python -m linux_egress_fixture workload)
  docker start "$worker" >/dev/null
  echo "Generation=$worker supports no network before host provisioning"
  docker exec "$worker" python -m linux_egress_fixture quarantined
}

new_worker
code=$(timeout 37 docker wait "$worker")
[[ $code == 1 ]]
docker logs "$worker" 2>&1 | grep 'refused startup'
docker rm "$worker" >/dev/null
worker=

for generation in first replacement; do
  if [[ $generation == replacement ]]; then
    sed 's/10.213.72.2/fd42:213:72::2/g; s/linux-fixture-v1/linux-fixture-v2/g' \
      "$lab/policy.json" > "$lab/updated.json"
    mv "$lab/updated.json" "$lab/policy.json"
  fi
  new_worker
  status=0
  python3 -m infrapulse.egress.linux --container "$worker" --policy "$lab/stale.json" || status=$?
  [[ $status == 1 ]]
  docker exec "$worker" python -m linux_egress_fixture quarantined

  python3 -m infrapulse.egress.linux --container "$worker" --policy "$lab/policy.json"
  timeout 10 docker exec "$worker" python -m linux_egress_fixture verify
  for counter in host_block_v4 host_block_v6 translated_block_v4 translated_block_v6; do
    nft list counter inet infrapulse_check_host "$counter" | tee /dev/stderr |
      awk '$1 == "packets" && $2 >= 1 { found=1 } END { exit !found }'
  done
  pid=$(docker inspect -f '{{.State.Pid}}' "$worker")
  nft list table inet infrapulse_check_host
  nsenter -t "$pid" -n nft list table inet infrapulse_check_worker
  echo "Verified generation=$generation $worker"
  docker rm -f "$worker" >/dev/null
  worker=
  deadline=$((SECONDS+5))
  while ip link show ip013-check-ct >/dev/null 2>&1 || ip link show ip013-check-eg >/dev/null 2>&1; do
    (( SECONDS < deadline ))
    sleep 0.05
  done
done
