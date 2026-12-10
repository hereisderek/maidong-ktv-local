#!/usr/bin/env bash
# Validate the Subsonic/Navidrome/octo credentials of every "subsonic" source in service.json.
# Usage: ./check_subsonic.sh [path/to/service.json]
# Needs: bash, curl, openssl (or any random source), md5sum or md5, python3.
# Octo has no accounts of its own: it forwards these credentials to the backing server.
set -u
CFG="${1:-$(dirname "$0")/service.json}"
[ -f "$CFG" ] || { echo "not found: $CFG" >&2; exit 2; }

md5() { if command -v md5sum >/dev/null; then md5sum | cut -d' ' -f1; else md5 -q; fi; }

# one line per source: name <TAB> url <TAB> user <TAB> password
sources=$(python3 -I - "$CFG" <<'PY'
import json, sys
for s in json.load(open(sys.argv[1]))["sources"]:
    if s.get("type") == "subsonic":
        print("\t".join([s["name"], s["url"].rstrip("/"), s["user"], s["password"]]))
PY
) || exit 2

rc=0
while IFS=$'\t' read -r name url user pass; do
  [ -n "$name" ] || continue
  salt=$(LC_ALL=C tr -dc 'a-f0-9' </dev/urandom | head -c 12)
  token=$(printf '%s%s' "$pass" "$salt" | md5)
  resp=$(curl -sS --max-time 15 -G "$url/rest/ping.view" \
    --data-urlencode "u=$user" --data-urlencode "t=$token" --data-urlencode "s=$salt" \
    --data-urlencode "v=1.16.1" --data-urlencode "c=credcheck" --data-urlencode "f=json" 2>&1)
  if printf '%s' "$resp" | grep -q '"status":[ ]*"ok"'; then
    echo "OK      $name  ($user @ $url)"
  else
    echo "FAILED  $name  ($user @ $url): ${resp:0:200}"
    rc=1
  fi
done <<<"$sources"
exit $rc
