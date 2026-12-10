#!/usr/bin/env bash
# Validate the Subsonic/Navidrome/octo credentials of every "subsonic" source in service.json.
# Usage: ./check_subsonic.sh [path/to/service.json]
# Needs: bash, curl, openssl (or any random source), md5sum or md5, python3.
# Octo has no accounts of its own: it forwards these credentials to the backing server.
set -u
CFG="${1:-$(dirname "$0")/service.json}"
[ -f "$CFG" ] || { echo "not found: $CFG" >&2; exit 2; }

md5() { if command -v md5sum >/dev/null; then md5sum | cut -d' ' -f1; else md5 -q; fi; }

# one line per source: name, url, user, password, api_key separated by 0x1f (tab would collapse empty fields in read)
# Uses the service's own resolver, so ${VAR}, K_file and secrets.env work exactly as at startup.
sources=$(SERVICE_DIR="$(cd "$(dirname "$0")" && pwd)" python3 -I - "$CFG" <<'PY'
import json, os, sys
from pathlib import Path
sys.path.insert(0, os.environ["SERVICE_DIR"])
import service
cfg = Path(sys.argv[1]).resolve()
try:
    env_file = os.environ.get("SERVICE_SECRETS_FILE") or (cfg.parent / "secrets.env" if (cfg.parent / "secrets.env").is_file() else "")
    if env_file:
        service.load_secrets_env(env_file)
    data = service.resolve_secrets(json.loads(cfg.read_text(encoding="utf-8")))
except service.ConfigError as e:
    sys.exit("config error: %s" % e)
for s in data["sources"]:
    if s.get("type") == "subsonic":
        print("\x1f".join([s["name"], s["url"].rstrip("/"), s.get("user", ""), s.get("password", ""), s.get("api_key", "")]))
PY
) || exit 2

rc=0
while IFS=$'\x1f' read -r name url user pass apikey; do
  [ -n "$name" ] || continue
  if [ -n "$apikey" ]; then
    auth=(--data-urlencode "apiKey=$apikey")        # OpenSubsonic API-key auth (no user/password)
  else
    salt=$(LC_ALL=C tr -dc 'a-f0-9' </dev/urandom | head -c 12)
    token=$(printf '%s%s' "$pass" "$salt" | md5)
    auth=(--data-urlencode "u=$user" --data-urlencode "t=$token" --data-urlencode "s=$salt")
  fi
  resp=$(curl -sS --max-time 15 -G "$url/rest/ping.view" "${auth[@]}" \
    --data-urlencode "v=1.16.1" --data-urlencode "c=credcheck" --data-urlencode "f=json" 2>&1)
  if printf '%s' "$resp" | grep -q '"status":[ ]*"ok"'; then
    echo "OK      $name  ($user @ $url)"
  else
    echo "FAILED  $name  ($user @ $url): ${resp:0:200}"
    rc=1
  fi
done <<<"$sources"
exit $rc
