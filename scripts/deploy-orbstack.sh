#!/usr/bin/env bash
# Start OrbStack and select its Docker context before running this script.
# Stop any native gateway first. Both deployments share ports.
# The container's database is on the agentgateway-data Docker volume, not in
# ~/.config/agentgateway. See agentgateway/docker-compose.database.yml.
#
# Safe to run repeatedly. The config is rendered and patched in a temporary file
# and validated before it can replace the live one. The live config is the source
# of truth and is kept when the render fails, or would not reproduce it. That is
# always so for a hardened or hand-edited live config that differs from the
# render, so repo config changes are then NOT applied (a line says so).
#
#   deploy-orbstack.sh              render, then promote or keep the live config
#   deploy-orbstack.sh --keep-live  do not render at all
#
# Exit status is non-zero if the config that would run does not validate, there
# is no live config and the render fails, or the gateway does not become ready.
set -euo pipefail
umask 077

keep_live=false
case "${1:-}" in
  "") ;;
  --keep-live) keep_live=true ;;
  *) echo "usage: deploy-orbstack.sh [--keep-live]" >&2; exit 2 ;;
esac

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
dir="$HOME/.config/agentgateway"
live="$dir/run/container.yaml"
tmp="$live.tmp"
in_container=/gateway/.config/agentgateway/run
if [[ ! -f "$dir/env" ]]; then
  echo "Create $dir/env with mode 600 and ENTERPRISE_AGENTGATEWAY_LICENSE_KEY before deploying." >&2
  exit 1
fi
mkdir -p "$dir/run"
AGW_UID="$(id -u)"
AGW_GID="$(id -g)"
export AGW_UID AGW_GID
# Match the container's env_file even if the invoking shell exports a key.
unset OPENROUTER_API_KEY VERTEX_CLAUDE_PROJECT VERTEX_GEMINI_PROJECT VERTEX_REGION
export BRIDGE_HOST=host.docker.internal BIND_ADDRESS=0.0.0.0

compose=(docker compose --env-file "$dir/env" -f "$root/agentgateway/docker-compose.yml")
compose+=(-f "$root/agentgateway/docker-compose.database.yml")
# A new volume belongs to root; the container runs as the Mac user.
docker volume create agentgateway-data >/dev/null
docker run --rm --network none -v agentgateway-data:/data alpine:3.21 \
  sh -c "chown -R $AGW_UID:$AGW_GID /data && chmod 700 /data"
adc="$HOME/.config/gcloud/application_default_credentials.json"
if [[ -f "$adc" && -r "$adc" ]]; then
  compose+=(-f "$root/agentgateway/docker-compose.gcloud.yml")
  echo "Mounting the gcloud directory read-only."
else
  echo "Skipping the gcloud mount (no readable credentials file)."
fi
# Private overlays, in the order the private deploy uses them. Hardening is last.
for overlay in \
  "$dir/showcase/docker-compose.showcase.yml" \
  "$dir/docker-compose.pr9787.yml" \
  "$dir/docker-compose.broker-public.yml" \
  "$dir/docker-compose.kagent.yml" \
  "$dir/hardening/docker-compose.hardening.yml"; do
  if [[ -f "$overlay" ]]; then compose+=(-f "$overlay"); fi
done

# The kagent overlay gives the running container a fixed address on the kind network;
# a validation run gets another one so that the two never collide.
validate() {
  AGW_KIND_IP="${AGW_KIND_VALIDATE_IP:-192.168.97.249}" \
    "${compose[@]}" run --rm --no-deps agentgateway --validate-only -f "$in_container/$1"
}

# Renders and patches into $tmp and validates it. It is called in a condition,
# where "set -e" does not apply, so every step checks its own status.
build_candidate() {
  "$root/agentgateway/scripts/run-agentgateway.sh" --render-container "$tmp" || return 1
  chmod 600 "$tmp" || return 1
  # Private post-render patchers. They only ever see the fresh temporary file.
  if [[ -f "$dir/solo-vertex/patch-config.py" ]]; then
    python3 "$dir/solo-vertex/patch-config.py" "$tmp" || return 1
  fi
  if [[ -f "$dir/showcase/patch-showcase.py" ]]; then
    python3 "$dir/showcase/patch-showcase.py" "$tmp" || return 1
  fi
  if [[ -f "$dir/hardening/patch-hardening.py" ]]; then
    # The patcher may add secrets to its env file, so it gets a copy.
    cp "$dir/env" "$envcopy" || return 1
    python3 "$dir/hardening/patch-hardening.py" "$tmp" --env "$envcopy" || return 1
    if ! cmp -s "$dir/env" "$envcopy"; then
      echo "The rendered config needs new entries in $dir/env."
      return 1
    fi
  fi
  validate container.yaml.tmp
}

# Writes to $lostfile the kinds of live setting the candidate lacks or changes.
# Categories only, never values.
compare_with_live() {
  python3 -I - "$live" "$tmp" >"$lostfile" <<'PY'
import collections, re, sys

def facts(path):
    out = collections.Counter()
    for line in open(path):
        l = line.strip()
        if l.startswith("#"):
            continue
        for label, pattern in (
            ("API keys", r"^- keyHash: .+"),
            ("strict key mode", r"^mode: strict$"),
            ("authorization rules", r"^- '.*(apiKey|mcp\.|jwt\.|request\.).*'$"),
            ("authorization blocks", r"^(mcpA|a)uthorization:"),
            ("guardrails", r"^(guardrails|promptGuard):"),
            ("limits and budgets", r"^(- )?(maxTokens|tokensPerFill|amount|budgets|onBudgetExceeded)\b.*"),
            ("retry and eviction tuning", r"^(attempts|backoff|duration|consecutiveFailures): .+"),
            ("fail-closed endpoints", r"^failureMode: failClosed$"),
            ("UI login", r"^(requireAuthentication|oidc|session):"),
            ("secret env references", r"^(clientSecret|key): \"?\$\w+\"?$"),
            ("models and targets", r"^- name: .+"),
            ("listeners", r"^(binds:|(- )?port: \d+)$"),
            ("routes and endpoints", r"^- path: .+"),
        ):
            m = re.match(pattern, l)
            if m:
                out[(label, m.group(0))] += 1
    return out

lost = facts(sys.argv[1]) - facts(sys.argv[2])
print(", ".join(sorted({label for label, _ in lost})))
PY
}

# Hardening markers, or settings that are only ever added to the live file.
live_is_protected() {
  grep -Eq 'BEGIN hardening-|^[[:space:]]*(mode: strict|oidc:|- oidc|session:)[[:space:]]*$|^binds:' "$live"
}

changed=false
keep=""
if "$keep_live"; then
  [[ -f "$live" ]] || { echo "No live config at $live; run without --keep-live." >&2; exit 1; }
  keep="--keep-live was given"
else
  envcopy="$dir/run/.env.patching"
  buildlog="$dir/run/.build.log"
  lostfile="$dir/run/.lost"
  trap 'rm -f "$tmp" "$tmp".*.tmp "$tmp".partial.* "$envcopy" "$envcopy".*.tmp "$buildlog" "$lostfile"' EXIT
  rm -f "$tmp"
  built=true
  build_candidate >"$buildlog" 2>&1 || built=false

  if [[ ! -f "$live" ]]; then
    # First install: there is nothing to fall back to.
    cat "$buildlog"
    "$built" || { echo "Could not build a valid config; nothing was deployed." >&2; exit 1; }
    mv -f "$tmp" "$live"
    changed=true
    echo "Config installed."
  elif "$built" && cmp -s "$tmp" "$live"; then
    echo "Config unchanged."
  else
    lost=""
    if [[ -f "$tmp" ]]; then
      if compare_with_live; then lost="$(<"$lostfile")"; else lost="comparison failed"; fi
    fi
    if "$built" && [[ -z "$lost" ]] && ! live_is_protected; then
      mv -f "$tmp" "$live"
      changed=true
      echo "Config updated."
    else
      why="${lost:-other differences}"
      "$built" || why="${lost:+$lost; }the render did not pass patching and validation"
      keep="a fresh render would not reproduce it ($why)"
    fi
  fi
fi

if [[ -n "$keep" ]]; then
  echo "Kept the live config, repo config changes are NOT applied: $keep."
  validate container.yaml
fi

chmod 600 "$live"
# A restored or hand-edited config must not put SQLite back on the shared folder.
if ! grep -Eq '^[[:space:]]*url: sqlite:///var/lib/agentgateway/data\.db[[:space:]]*$' "$live"; then
  echo "Refusing to deploy: config.database.url in $live must be sqlite:///var/lib/agentgateway/data.db" >&2
  exit 1
fi

# Compose recreates the container if its definition changed and starts it if it is
# stopped. A changed config file alone does not count, so force that case, and also
# a container that lacks the hardening flags.
up=(up -d)
cid="$("${compose[@]}" ps -a -q agentgateway)"
if "$changed"; then
  up+=(--force-recreate)
elif [[ -n "$cid" && -f "$dir/hardening/docker-compose.hardening.yml" ]]; then
  flags="$(docker inspect --format '{{.HostConfig.CapDrop}} {{.HostConfig.SecurityOpt}}' "$cid")"
  if [[ "$flags" != *ALL* || "$flags" != *no-new-privileges* ]]; then up+=(--force-recreate); fi
fi
"${compose[@]}" "${up[@]}" agentgateway

# With strict API keys an unauthenticated request must be rejected, not served.
want='200|401'
if grep -Eq '^[[:space:]]*mode: strict[[:space:]]*$' "$live"; then want='401'; fi
for ((attempt=0; attempt<30; attempt++)); do
  # The model port may serve TLS with the gateway's local CA; try that first, then plain HTTP.
  url=https://127.0.0.1:18790
  code="$(curl --noproxy '*' --silent --output /dev/null --write-out '%{http_code}' --max-time 2 --cacert "$HOME/.config/agentgateway/tls/ca.crt" "$url/v1/models" 2>/dev/null || true)"
  if [[ ! "$code" =~ ^($want)$ ]]; then
    url=http://127.0.0.1:18790
    code="$(curl --noproxy '*' --silent --output /dev/null --write-out '%{http_code}' --max-time 2 "$url/v1/models" || true)"
  fi
  if [[ "$code" =~ ^($want)$ ]]; then
    echo "agentgateway is ready on $url (HTTP $code)"
    exit 0
  fi
  sleep 1
done
echo "agentgateway did not become ready. Inspect the agentgateway container logs." >&2
exit 1
