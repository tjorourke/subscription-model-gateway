#!/usr/bin/env bash
# Starts Solo Enterprise for agentgateway for the launchd agent com.tomorourke.agentgateway-cli.
set -euo pipefail

# Everything agentgateway creates (the SQLite database, its WAL files) stays private.
umask 077

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
config_dir="$(cd "$script_dir/.." && pwd)"

# Secrets file. Supplies ENTERPRISE_AGENTGATEWAY_LICENSE_KEY and, optionally,
# OPENROUTER_API_KEY. It is parsed as data and never executed: only KEY=VALUE lines
# for the keys below are used, and nothing from it is ever printed.
env_file="$HOME/.config/agentgateway/env"
allowed_keys="ENTERPRISE_AGENTGATEWAY_LICENSE_KEY OPENROUTER_API_KEY"

refuse() {
  echo "run-agentgateway.sh: refusing to use $env_file: $1" >&2
  exit 1
}

file_mode() {
  stat -f '%Lp' "$1" 2>/dev/null || stat -c '%a' "$1"
}

load_env_file() {
  local line key value mode
  [ -L "$env_file" ] && refuse "it is a symbolic link"
  [ -f "$env_file" ] || refuse "it is not a regular file"
  [ -O "$env_file" ] || refuse "it is not owned by the current user"
  mode="$(file_mode "$env_file")" || refuse "its permissions could not be read"
  case "$mode" in
    *00) ;;
    *) refuse "it is accessible to group or others (run: chmod 600 on it)" ;;
  esac

  while IFS= read -r line || [ -n "$line" ]; do
    line="${line%$'\r'}"
    line="${line#"${line%%[![:space:]]*}"}" # leading whitespace
    line="${line%"${line##*[![:space:]]}"}" # trailing whitespace
    case "$line" in '' | '#'*) continue ;; esac
    if [[ "$line" =~ ^([A-Za-z_][A-Za-z0-9_]*)=(.*)$ ]]; then
      key="${BASH_REMATCH[1]}"
      value="${BASH_REMATCH[2]}"
    else
      continue
    fi
    case " $allowed_keys " in *" $key "*) ;; *) continue ;; esac
    # Optional matching quotes around the value. The value is otherwise taken literally.
    if [ "${#value}" -ge 2 ]; then
      case "$value" in
        \"*\") value="${value#\"}"; value="${value%\"}" ;;
        \'*\') value="${value#\'}"; value="${value%\'}" ;;
      esac
    fi
    export "$key=$value"
  done < "$env_file"
}

if [ -e "$env_file" ] || [ -L "$env_file" ]; then
  load_env_file
fi

# Without an OpenRouter key, use the generated config that has no OpenRouter models or
# failover targets, so no prompt can leave the machine with a made-up key. No
# placeholder key is exported. With a key, agentgateway.yaml is used.
if [ -z "${OPENROUTER_API_KEY:-}" ]; then
  unset OPENROUTER_API_KEY
  default_config="$config_dir/agentgateway.no-openrouter.yaml"
else
  default_config="$config_dir/agentgateway.yaml"
fi

# config.database points at a SQLite file in this directory, so make sure it exists.
mkdir -p "$HOME/.config/agentgateway"

exec "${AGENTGATEWAY_BIN:-$HOME/.agentgateway/bin/agentgateway}" -f "${AGENTGATEWAY_CONFIG:-$default_config}"
