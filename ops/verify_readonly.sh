#!/usr/bin/env bash
# HARD GATE: whatsapp-tap must never write to WhatsApp.
#
# Greps the extension for every primitive that could send a message, click a
# control, type into the composer, mutate the page, or plant a symbol in the
# page's context. Exits non-zero if any is found.
#
# Wired as ExecStartPre on whatsapp-tap.service, so the service REFUSES TO START
# if a write primitive is ever added. Do not weaken or bypass this. Fix the code.
set -uo pipefail

EXT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../extension" && pwd)"

BANNED='\.click\(|dispatchEvent|execCommand|\.innerHTML|\.outerHTML|\.textContent[[:space:]]*=|\.value[[:space:]]*=|contentEditable|\.submit\(|appendChild|insertBefore|removeChild|createElement|setAttribute|KeyboardEvent|MouseEvent|InputEvent|ClipboardEvent|exportFunction|cloneInto|(^|[^.[:alnum:]_])(window|document)\.[A-Za-z_$]+[[:space:]]*='

# Strip // line comments and /* */ blocks before matching, so the rule's own
# documentation cannot trip it.
strip() { sed -E 's://.*$::' "$1" | sed -E ':a;N;$!ba;s:/\*.*?\*/::g'; }

fail=0
for f in "$EXT"/*.js; do
  hits="$(strip "$f" | grep -nE "$BANNED" || true)"
  if [ -n "$hits" ]; then
    echo "BLOCKED: write primitive in $(basename "$f")" >&2
    echo "$hits" >&2
    fail=1
  fi
done

# Egress must be loopback only.
if grep -oE 'https?://[^"'"'"']+' "$EXT"/*.js | grep -v '127\.0\.0\.1:8137' | grep -q .; then
  echo "BLOCKED: non-loopback endpoint in extension" >&2
  grep -oE 'https?://[^"'"'"']+' "$EXT"/*.js | grep -v '127\.0\.0\.1:8137' >&2
  fail=1
fi

# Host permissions must be loopback only.
if ! python3 - "$EXT/manifest.json" <<'PY'
import json, sys
m = json.load(open(sys.argv[1]))
perms = [p for p in m.get("permissions", []) if "://" in p]
bad = [p for p in perms if not p.startswith("http://127.0.0.1:8137/")]
if bad:
    print("BLOCKED: host permission beyond loopback:", bad, file=sys.stderr); sys.exit(1)
matches = [x for c in m.get("content_scripts", []) for x in c.get("matches", [])]
if [x for x in matches if x != "https://web.whatsapp.com/*"]:
    print("BLOCKED: content script scope widened:", matches, file=sys.stderr); sys.exit(1)
PY
then fail=1; fi

if [ "$fail" -ne 0 ]; then
  echo "read-only gate FAILED, refusing to start" >&2
  exit 1
fi
echo "read-only gate passed: no write path into WhatsApp, loopback egress only"
