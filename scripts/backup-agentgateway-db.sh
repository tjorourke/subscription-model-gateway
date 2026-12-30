#!/usr/bin/env bash
# Consistent copy of the gateway's SQLite database from the agentgateway-data
# volume to ~/.config/agentgateway/backups/db, keeping the newest 7.
# The gateway image has no shell or sqlite3, so a short-lived Python container
# in the same VM uses SQLite's online backup API.
set -euo pipefail
umask 077
export PATH="/usr/local/bin:/opt/homebrew/bin:$HOME/.orbstack/bin:/usr/bin:/bin"

keep=7
out="$HOME/.config/agentgateway/backups/db"
name="data-$(date '+%Y%m%d-%H%M%S').db"
log() { echo "$(date '+%Y-%m-%d %H:%M:%S %Z') db-backup: $*"; }
trap 'status=$?; rm -f "$out/$name.partial"; if [[ $status -ne 0 ]]; then log "FAILED (exit $status)"; fi' EXIT

mkdir -p "$out"
chmod 700 "$out"
# Stop if the volume is missing: "docker run" would silently create an empty one.
docker --context orbstack volume inspect agentgateway-data >/dev/null

docker --context orbstack run --rm -i --network none --user "$(id -u):$(id -g)" \
  --cap-drop ALL --security-opt no-new-privileges:true \
  -v agentgateway-data:/data -v "$out:/out" \
  python:3.12-slim python3 -I - "$name" <<'PY'
import os, shutil, sqlite3, sys

name = sys.argv[1]
source = sqlite3.connect("file:/data/data.db?mode=rw", uri=True, timeout=30)
copy = sqlite3.connect("/tmp/copy.db")
source.backup(copy)
source.close()
copy.execute("PRAGMA journal_mode=DELETE")
result = copy.execute("PRAGMA integrity_check").fetchall()
copy.close()
if result != [("ok",)]:
    sys.exit("integrity_check failed on the copy")
shutil.copyfile("/tmp/copy.db", f"/out/{name}.partial")
os.chmod(f"/out/{name}.partial", 0o600)
PY

# Check the bytes that actually reached the Mac.
check="$(sqlite3 "file:$out/$name.partial?immutable=1" 'PRAGMA integrity_check')"
if [[ "$check" != ok ]]; then log "integrity_check failed on the Mac copy"; exit 1; fi
mv "$out/$name.partial" "$out/$name"

# Names sort by time. Rotation only runs after a good copy.
ls -1 "$out"/data-*.db | sort -r | tail -n +$((keep + 1)) | while IFS= read -r old; do rm -f "$old"; done
log "OK $out/$name ($(stat -f %z "$out/$name") bytes, integrity_check ok)"
