#!/usr/bin/env bash
# Use a private Docker bridge and fixture-local addresses from both policy classes.
set -Eeuo pipefail
image=${1:?Pass the locally built spike-runner image}
network=$(docker network create --internal --ipv6 \
  --subnet 93.184.216.32/29 --subnet 2606:2800:220:1::/120 "ip013-transport-${RANDOM}-$$")
trap 'docker network rm "$network" >/dev/null' EXIT
docker run --rm --pull never --network "$network" --ip 93.184.216.34 \
  --ip6 2606:2800:220:1::2 --cap-drop ALL \
  --security-opt no-new-privileges --read-only --tmpfs /tmp \
  --sysctl net.ipv4.ip_unprivileged_port_start=0 -e PYTHONPATH=/checkout:/spikes \
  -v "$PWD/backend/src:/checkout:ro" -v "$PWD/spikes:/spikes:ro" \
  "$image" pytest -q -s -p no:cacheprovider /spikes/test_production_transport.py \
  -k public

network_private=$(docker network create --internal --ipv6 "ip013-private-${RANDOM}-$$")
trap 'docker network rm "$network_private" "$network" >/dev/null' EXIT
docker run --rm --pull never --network "$network_private" --cap-drop ALL \
  --security-opt no-new-privileges --read-only --tmpfs /tmp \
  -e PYTHONPATH=/checkout:/spikes \
  -v "$PWD/backend/src:/checkout:ro" -v "$PWD/spikes:/spikes:ro" \
  "$image" pytest -q -s -p no:cacheprovider /spikes/test_production_transport.py \
  -k 'not public'
