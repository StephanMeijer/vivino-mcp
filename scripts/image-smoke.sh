#!/usr/bin/env bash
# Runs a vivino-mcp image the supported way and proves it works on the host and is unreachable from other networks.
#
#   scripts/image-smoke.sh IMAGE [unconfigured|published]
#
# unconfigured (default): a PR 1 build; a valid tool call must answer provider_not_configured.
# published: a released image; checks liveness, non-root and the MCP handshake only.
#
# Supported setup, checked here: Docker Engine >= 28 with its default bridge and firewall isolation, a dedicated
# user-defined bridge holding only the service container, and the port published on 127.0.0.1 only.
set -euo pipefail

image=${1:?usage: image-smoke.sh IMAGE [unconfigured|published]}
mode=${2:-unconfigured}
case $mode in unconfigured | published) ;; *) echo "unknown mode: $mode" >&2 && exit 2 ;; esac
port=${SMOKE_HOST_PORT:-8080}
min_engine_major=28
curl_image=curlimages/curl:8.24.0@sha256:7e4453d5b75226300a567e6b7b865d8c0da503d1550bbf5cd57849d69c8d9d4c
outbound_url=https://github.com

run_id=vivino-smoke-$$-$RANDOM
svc_net=$run_id-svc
peer_net=$run_id-peer
svc=$run_id-server
mcp_url=http://127.0.0.1:$port/mcp

cleanup() {
  status=$?
  if [ "$status" -ne 0 ] && docker inspect "$svc" >/dev/null 2>&1; then
    echo "--- server logs"
    docker logs "$svc" 2>&1 | tail -50 || true
  fi
  docker rm -f "$svc" >/dev/null 2>&1 || true
  docker network rm "$svc_net" "$peer_net" >/dev/null 2>&1 || true
  # Prove nothing was left behind.
  if grep -q "^$run_id" <<<"$(docker ps -a --format '{{.Names}}')"; then
    echo "FAIL: containers left behind" >&2
    status=1
  fi
  if grep -q "^$run_id" <<<"$(docker network ls --format '{{.Name}}')"; then
    echo "FAIL: networks left behind" >&2
    status=1
  fi
  [ "$status" -eq 0 ] && echo "cleanup: removed $svc, $svc_net, $peer_net"
  exit "$status"
}
trap cleanup EXIT

step() { printf '\n== %s\n' "$*"; }
fail() {
  printf 'FAIL: %s\n' "$*" >&2
  exit 1
}
json_field() { python3 -c 'import json,sys; v=json.load(sys.stdin)
for k in sys.argv[1].split("."): v=v[int(k)] if isinstance(v,list) else v.get(k) if isinstance(v,dict) else None
print("" if v is None else v if isinstance(v,str) else json.dumps(v))' "$1"; }
mcp() { # mcp BODY -> response body; fails unless HTTP 200
  curl -sS --max-time 10 -o /tmp/"$run_id".body -w '%{http_code}' "$mcp_url" \
    -H "Host: 127.0.0.1:$port" -H 'Content-Type: application/json' \
    -H 'Accept: application/json, text/event-stream' -H 'MCP-Protocol-Version: 2025-11-25' -d "$1" >/tmp/"$run_id".code
  [ "$(cat /tmp/"$run_id".code)" = 200 ] || fail "POST /mcp answered $(cat /tmp/"$run_id".code): $(cat /tmp/"$run_id".body)"
  cat /tmp/"$run_id".body
  rm -f /tmp/"$run_id".body /tmp/"$run_id".code
}

step "Docker Engine and isolation settings"
engine=$(docker version --format '{{.Server.Version}}')
echo "engine version: $engine"
[ "${engine%%.*}" -ge "$min_engine_major" ] || fail "Docker Engine $engine is older than $min_engine_major.0.0"
docker info --format '{{json .}}' | python3 -c '
import json, sys
info = json.load(sys.stdin)
print("architecture:", info.get("Architecture"), "| os:", info.get("OperatingSystem"))
print("firewall backend:", json.dumps(info.get("FirewallBackend")))
print("security options:", info.get("SecurityOptions"))'
docker network inspect bridge --format '{{json .Options}}' | python3 -c '
import json, sys
o = json.load(sys.stdin)
keys = ("com.docker.network.bridge.enable_icc", "com.docker.network.bridge.enable_ip_masquerade",
        "com.docker.network.bridge.host_binding_ipv4")
print("default bridge options:", {k: o.get(k, "<default>") for k in keys})
if o.get("com.docker.network.bridge.host_binding_ipv4", "0.0.0.0") not in ("0.0.0.0", "127.0.0.1"):
    sys.exit("unexpected default host binding")'

docker pull -q "$curl_image" >/dev/null

step "Dedicated networks"
docker network create --driver bridge "$svc_net" >/dev/null
docker network create --driver bridge "$peer_net" >/dev/null
echo "service network: $svc_net | peer network: $peer_net"

step "Effective firewall for these networks"
# `docker info` reports the firewall backend only from Engine 28.2; read the daemon config and the live rules instead.
if [ -r /etc/docker/daemon.json ]; then
  echo "daemon.json: $(tr -s ' \n' ' ' </etc/docker/daemon.json)"
else
  echo "daemon.json: absent (Docker defaults: iptables management on)"
fi
svc_bridge=br-$(docker network inspect "$svc_net" --format '{{.Id}}' | cut -c1-12)
peer_bridge=br-$(docker network inspect "$peer_net" --format '{{.Id}}' | cut -c1-12)
echo "bridges: $svc_net=$svc_bridge, $peer_net=$peer_bridge"
if sudo -n true 2>/dev/null; then
  rules=""
  if sudo -n iptables -S >/dev/null 2>&1; then
    echo "iptables: $(sudo -n iptables --version)"
    rules=$(sudo -n iptables -S)
    echo "Docker chains: $(grep -E '^-N DOCKER' <<<"$rules" | cut -d' ' -f2 | tr '\n' ' ')"
  fi
  if command -v nft >/dev/null 2>&1 && sudo -n nft list ruleset >/dev/null 2>&1; then
    nft_rules=$(sudo -n nft list ruleset)
    echo "nftables: $(grep -c . <<<"$nft_rules") ruleset lines, $(grep -c "$svc_bridge" <<<"$nft_rules" || true) mention $svc_bridge"
    rules="$rules"$'\n'"$nft_rules"
  fi
  echo "rules mentioning $svc_bridge:"
  bridge_rules=$(grep -F -- "$svc_bridge" <<<"$rules" || true)
  while IFS= read -r line; do echo "  $line"; done <<<"$bridge_rules"
  # Docker's bridge isolation: traffic between user-defined bridges is dropped.
  grep -qiE 'drop|isolation' <<<"$bridge_rules" ||
    fail "no Docker isolation rule for $svc_bridge: the firewall is not the supported default"
else
  echo "firewall rules: not readable without passwordless sudo here (CI runners record and check them)"
fi

step "Outbound access from the service network"
code=$(docker run --rm --network "$svc_net" "$curl_image" -sS -o /dev/null -w '%{http_code}' --max-time 15 "$outbound_url") ||
  fail "no outbound access from $svc_net"
echo "GET $outbound_url from $svc_net -> $code"

step "Start $image"
docker run -d --name "$svc" --network "$svc_net" \
  --read-only --cap-drop ALL --security-opt no-new-privileges \
  -e VIVINO_MCP_HOST_PORT="$port" -p "127.0.0.1:$port:8080" "$image" >/dev/null
for _ in $(seq 1 60); do
  curl -fsS --max-time 2 "http://127.0.0.1:$port/healthz" >/dev/null 2>&1 && break
  sleep 0.5
done
docker inspect "$svc" --format 'user={{.Config.User}} ports={{json .HostConfig.PortBindings}} network_mode={{.HostConfig.NetworkMode}}'
docker inspect "$svc" --format '{{range .Config.Env}}{{println .}}{{end}}' | grep '^VIVINO_MCP_' || true
[ "$(docker inspect "$svc" --format '{{.HostConfig.NetworkMode}}')" = "$svc_net" ] || fail "not on the dedicated network"
bindings=$(docker inspect "$svc" --format '{{range $p, $b := .HostConfig.PortBindings}}{{range $b}}{{.HostIp}} {{end}}{{end}}')
[ "$bindings" = "127.0.0.1 " ] || fail "port published beyond loopback: $bindings"

step "Only the service container is on $svc_net"
members=$(docker network inspect "$svc_net" --format '{{range .Containers}}{{.Name}} {{end}}')
echo "members: $members"
[ "$members" = "$svc " ] || fail "unexpected members on $svc_net: $members"

step "Non-root"
uid=$(docker top "$svc" -o pid,uid,comm | awk 'NR>1 {print $2}' | sort -u)
echo "process uid(s): $uid"
if [ -z "$uid" ] || grep -qx 0 <<<"$uid"; then fail "a process runs as root"; fi
[ "$(docker inspect "$svc" --format '{{.Config.User}}')" = "65532:65532" ] || fail "image user is not 65532:65532"

step "Host-side liveness"
health=$(curl -sS --max-time 5 -o /dev/null -w '%{http_code}' "http://127.0.0.1:$port/healthz")
echo "GET http://127.0.0.1:$port/healthz -> $health"
[ "$health" = 200 ] || fail "healthz answered $health"

step "MCP handshake"
init=$(mcp '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25","capabilities":{},"clientInfo":{"name":"image-smoke","version":"0"}}}')
server=$(json_field result.serverInfo.name <<<"$init")
echo "initialize -> serverInfo=$(json_field result.serverInfo <<<"$init") protocol=$(json_field result.protocolVersion <<<"$init")"
[ "$server" = vivino-mcp ] || fail "unexpected initialize result: $init"
tools=$(mcp '{"jsonrpc":"2.0","id":2,"method":"tools/list"}' | python3 -c 'import json,sys; print(" ".join(sorted(t["name"] for t in json.load(sys.stdin)["result"]["tools"])))')
echo "tools/list -> $tools"
[ "$tools" = "get_wine_details search_wines" ] || fail "unexpected tools: $tools"

if [ "$mode" = unconfigured ]; then
  step "Valid call on the shipped provider"
  result=$(mcp '{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"search_wines","arguments":{"query":"barolo"}}}')
  echo "tools/call search_wines -> isError=$(json_field result.isError <<<"$result") text=$(json_field result.content.0.text <<<"$result")"
  [ "$(json_field result.isError <<<"$result")" = true ] || fail "expected a tool error: $result"
  [ "$(json_field result.content.0.text <<<"$result" | json_field code)" = provider_not_configured ] ||
    fail "expected provider_not_configured: $result"
fi

step "Unreachable from a peer on another bridge"
svc_ip=$(docker inspect "$svc" --format "{{(index .NetworkSettings.Networks \"$svc_net\").IPAddress}}")
peer_gateway=$(docker network inspect "$peer_net" --format '{{(index .IPAM.Config 0).Gateway}}')
host_ip=$(ip -4 route get 1.1.1.1 | awk '{for (i = 1; i < NF; i++) if ($i == "src") print $(i + 1)}')
call='{"jsonrpc":"2.0","id":9,"method":"tools/call","params":{"name":"search_wines","arguments":{"query":"barolo"}}}'
code=$(docker run --rm --network "$peer_net" "$curl_image" -sS -o /dev/null -w '%{http_code}' --max-time 15 "$outbound_url") ||
  fail "control failed: the peer network has no working connectivity at all"
echo "control: peer GET $outbound_url -> $code (the peer network itself works)"
for target in "$svc_ip:8080" "$peer_gateway:$port" "$host_ip:$port"; do
  set +e
  out=$(docker run --rm --network "$peer_net" "$curl_image" -sS --max-time 5 -o /dev/null -w '%{http_code}' \
    -H "Host: 127.0.0.1:$port" -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
    -d "$call" "http://$target/mcp" 2>&1)
  rc=$?
  set -e
  echo "peer POST http://$target/mcp (allowed Host, no Origin) -> curl exit $rc: $out"
  [ "$rc" -ne 0 ] || fail "peer reached the server at $target"
done

step "Image smoke passed ($mode)"
