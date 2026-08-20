#!/usr/bin/env bash
# Live progress while YOU scroll a chat back through its history.
#
# WhatsApp virtualises the message list, so history exists only while it is on
# screen. Scrolling is done by hand on purpose: automating it would be a write
# into WhatsApp and is forbidden by the read-only rule. This just shows what has
# landed so far, so you can see the capture keeping up instead of guessing.
#
# Usage: ops/backfill_watch.sh [interval_seconds]
set -uo pipefail
INT="${1:-5}"
PY=/mnt/projects/Deathstar-Lakehouse/.venv/bin/python
H=/tmp/wa_health.$$
C=/tmp/wa_cov.$$
trap 'rm -f "$H" "$C"' EXIT

while true; do
  curl -s --max-time 5 localhost:8137/health   > "$H" || true
  curl -s --max-time 15 localhost:8137/coverage > "$C" || true
  clear
  echo "== whatsapp-tap backfill  $(date '+%H:%M:%S') =="
  H="$H" C="$C" "$PY" - <<'PY'
import json, os

def load(p):
    try:
        with open(p) as f:
            return json.load(f)
    except Exception as e:
        return {"_err": str(e)}

h = load(os.environ["H"])
e = h.get("extension") or {}
if "_err" in h:
    print("  health unreadable:", h["_err"], "- is whatsapp-tap.service up?")
else:
    print(f"reader_live={h.get('reader_live')}  probe_age={h.get('seconds_since_probe')}s"
          f"  chat={e.get('title', '')!r}")
    print(f"rendered_rows={e.get('rowsSeen')}  forwarded={e.get('forwarded')}"
          f"  top_of_chat={e.get('topOfChat')}  scrollTop={e.get('scrollTop')}")
    if not h.get("reader_live"):
        print("  >> the BROWSER side is not pushing. Load the add-on and reload the tab.")
    for d in h.get("destinations", []):
        print(f"  {d['database']}.{d['table']:<34} rows={d['rows']:<7} mode={d['mode']}")

c = load(os.environ["C"])
for r in c.get("raw_routes", []):
    print()
    print(f"  {r['database']}.{r['table']}")
    if r.get("note") or r.get("error"):
        print("   ", r.get("note") or r.get("error"))
        continue
    print(f"    rows={r['rows']}   text={r['rows'] - r['media_or_system']}"
          f"   media/system={r['media_or_system']}")
    print(f"    span={r['first_day']} .. {r['last_day']}   days={r['days_covered']}")
    print(f"    chain: unresolved_heads={r['unresolved_heads']}  (1 = reached the first message)")
    print(f"           broken_links={r['broken_links']}  (0 = no holes)")
    print(f"    start-of-chat notice seen: {r['top_of_chat_seen']}")
    print(f"    COMPLETE: {r['complete']}")
PY
  echo
  echo "keep scrolling up in the chat; ctrl-c to stop watching"
  sleep "$INT"
done
