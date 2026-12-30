#!/usr/bin/env bash
# Fetches the two JWKS documents the kagent routes verify tokens with and stores them as
# files next to this script. The gateway reads JWKS files when it loads its config, so it
# starts even when the kind cluster is down. If a file changed, the live config is touched
# to make the gateway reload. Run again after a Keycloak realm or Agent Substrate key rotation.
set -euo pipefail
umask 077
dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
live="$dir/../run/container.yaml"
node=solobot-worker
fetch() { docker run --rm --network kind -v "$dir/ate-servicedns-ca.crt:/ca.crt:ro" curlimages/curl:latest -fsS -m 15 "$@"; }
changed=false
update() { # name, then curl arguments
  local name="$1" tmp; shift
  tmp="$(mktemp "$dir/.$name.XXXXXX")"
  if fetch "$@" >"$tmp" && python3 -I -c 'import json,sys; assert json.load(open(sys.argv[1]))["keys"]' "$tmp"; then
    if ! cmp -s "$tmp" "$dir/$name"; then mv -f "$tmp" "$dir/$name"; changed=true; echo "$name updated"; else rm -f "$tmp"; echo "$name unchanged"; fi
  else
    rm -f "$tmp"; echo "$name: fetch failed, kept the existing file" >&2; return 1
  fi
}
ip="$(docker inspect -f '{{(index .NetworkSettings.Networks "kind").IPAddress}}' "$node")"
update keycloak-jwks.json "http://$node:32127/realms/agentbuilder/protocol/openid-connect/certs"
update ate-idp-jwks.json --cacert /ca.crt --resolve "idp.ate-system.svc:31443:$ip" https://idp.ate-system.svc:31443/openid/v1/jwks
if "$changed" && [[ -f "$live" ]]; then touch "$live"; echo "touched the live config to reload"; fi
