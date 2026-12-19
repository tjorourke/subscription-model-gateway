#!/usr/bin/env bash
# Installs or refreshes the cli-model-gateway LaunchAgents on macOS. Safe to run again:
# it checks the prerequisites, reinstalls both agents from this checkout and restarts them.
# It never reads or prints the contents of the secrets file.
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
expected_root="/Users/tomorourke/code/cli-model-gateway" # the plists use this absolute path
node_bin="/opt/homebrew/bin/node"                        # as used by the bridge plist
agentgateway_bin="$HOME/.agentgateway/bin/agentgateway"
env_file="$HOME/.config/agentgateway/env"
agents_dir="$HOME/Library/LaunchAgents"
labels="com.tomorourke.cli-openai-bridge com.tomorourke.agentgateway-cli"
domain="gui/$(id -u)"

say() { echo "install-macos: $*"; }
die() { echo "install-macos: $*" >&2; exit 1; }

# --- Checks ---------------------------------------------------------------
[ "$(uname -s)" = "Darwin" ] || die "this script is for macOS only"
[ "$root" = "$expected_root" ] || die "this checkout is at $root, but the plists expect $expected_root"

[ -x "$node_bin" ] || die "Node.js not found at $node_bin (the bridge LaunchAgent runs it from there)"
node_major="$("$node_bin" -p 'process.versions.node.split(".")[0]')"
[ "$node_major" -ge 20 ] || die "Node.js 20 or later is required, found major version $node_major"

[ -x "$agentgateway_bin" ] || die "Solo Enterprise for agentgateway binary not found at $agentgateway_bin"

for file in \
  "$root/cli-openai-bridge/src/server.js" \
  "$root/agentgateway/agentgateway.yaml" \
  "$root/agentgateway/agentgateway.no-openrouter.yaml" \
  "$root/agentgateway/costs-local-zero.json" \
  "$root/gemini-web/bin/gemini-web.js" \
  "$root/grok-web/bin/grok-web.js"; do
  [ -f "$file" ] || die "missing $file"
done
for file in "$root/agentgateway/scripts/run-agentgateway.sh" "$root/gemini-web/gemini-web.sh" "$root/grok-web/grok-web.sh"; do
  [ -x "$file" ] || die "$file is missing or not executable"
done

for cli in gemini-web grok-web; do
  if [ ! -d "$root/$cli/node_modules" ]; then
    say "installing $cli dependencies"
    (cd "$root/$cli" && PATH="$(dirname "$node_bin"):$PATH" npm ci --omit=dev)
  fi
done

for label in $labels; do
  plutil -lint "$root/launchd/$label.plist" >/dev/null || die "launchd/$label.plist is not a valid plist"
done

if [ ! -e "$env_file" ]; then
  say "warning: $env_file does not exist yet, agentgateway will not start without a licence key (see README)"
fi

# --- Stop -----------------------------------------------------------------
for label in $labels; do
  launchctl bootout "$domain/$label" 2>/dev/null || true
done

# The gemini-web and grok-web daemons keep their JavaScript in memory. Stop them so
# that the next request starts them again from this checkout.
for cli in gemini-web grok-web; do
  PATH="$(dirname "$node_bin"):$PATH" "$root/$cli/$cli.sh" daemon stop >/dev/null 2>&1 ||
    say "warning: could not stop the $cli daemon"
done

# --- Permissions ------------------------------------------------------------
# gemini-web state (usage log, daemon log, sessions) is private to this user.
state_dir="$HOME/.gemini-web-cli"
if [ -d "$state_dir" ] && [ ! -L "$state_dir" ]; then
  find "$state_dir" -type d -exec chmod 700 {} +
  find "$state_dir" -type f -exec chmod 600 {} +
fi

# The same for grok-web (auth-state.json, usage log, daemon log). Its browser profile
# lives inside this directory: the profile directory itself is set to 0700, which keeps
# everything in it private, and the files the browser manages inside it are left alone.
state_dir="$HOME/.grok-web-cli"
if [ -d "$state_dir" ] && [ ! -L "$state_dir" ]; then
  find "$state_dir" -path "$state_dir/profile" -prune -o -type d -exec chmod 700 {} +
  find "$state_dir" -path "$state_dir/profile" -prune -o -type f -exec chmod 600 {} +
  if [ -d "$state_dir/profile" ] && [ ! -L "$state_dir/profile" ]; then chmod 700 "$state_dir/profile"; fi
fi

# --- Install and start --------------------------------------------------------
mkdir -p "$agents_dir"
for label in $labels; do
  cp "$root/launchd/$label.plist" "$agents_dir/$label.plist"
  chmod 644 "$agents_dir/$label.plist"
done

bootstrap() {
  # launchd can need a moment after bootout before the label can be loaded again.
  local label="$1" attempt
  for attempt in 1 2 3 4 5; do
    if launchctl bootstrap "$domain" "$agents_dir/$label.plist" 2>/dev/null; then
      return 0
    fi
    sleep 1
  done
  die "could not bootstrap $label (try: launchctl print $domain/$label)"
}
for label in $labels; do
  bootstrap "$label"
  say "started $label"
done

say "done. Logs: ~/Library/Logs/cli-openai-bridge.log and ~/Library/Logs/agentgateway-cli.log"
