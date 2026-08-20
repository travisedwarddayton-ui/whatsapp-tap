# Runbook: dumping one chat's full raw history into its own lakehouse table

Built 2026-08-20 for the chat **Grace Dad Brok**, requested as "100% of my raw
messages, into a separate database/table, for analysis".

## What was added

The tap already captured whitelisted chats into `Bartholdi.whatsapp_live`, one
shared table, dropping every row that had no parseable timestamp. Three things
were missing for a complete single-chat dump, and all three are now in place.

**1. Routing.** A chat can be sent to its own tenant and table. Config lives in
`~/.config/whatsapp-tap/whitelist.json`:

```json
"routes": [
  { "match_all": ["grace", "dad", "brok"],
    "database": "Personal",
    "table": "whatsapp_grace_dad_brok_raw",
    "mode": "raw" }
]
```

A route is itself the allow decision for that chat, so it does not also need a
`groups` entry. `match_all` requires every token to appear in the title, which
survives whatever punctuation the group name actually uses without widening the
rule the way a single short substring would. Destinations resolve strictly under
`/mnt/projects/Deathstar-Lakehouse/lance`; a route pointing anywhere else is
refused at load. There is one lakehouse.

Tenant `Personal` is a **new tenant**, created on explicit consent 2026-08-20.
A family chat does not belong in a client tenant that agents and MCP already
read.

**2. A raw lane that drops nothing.** `mode: "raw"` writes the wider
`RAW_SCHEMA`. The default lane still drops rows without a stamp, because there
they are page chrome. In the raw lane that same rule would silently delete every
photo, voice note, sticker and deleted-message tombstone from a corpus whose
entire purpose is being complete. So every rendered row is kept, `raw_text`
holds the row exactly as WhatsApp rendered it, and `row_kind` says whether the
parser found real text or not.

| column | meaning |
|---|---|
| `msg_id` | WhatsApp's own `data-id`, the idempotency key |
| `chat_title` | title as rendered |
| `author`, `occurred_at`, `raw_stamp` | parsed from `data-pre-plain-text`; empty on media/system rows |
| `day_divider` | nearest date separator above the row, so an undated row still has its day |
| `body` | best-effort message text |
| `raw_text` | **full rendered text of the row. Never dropped, never normalised** |
| `row_kind` | `text` or `media_or_system` |
| `has_stamp`, `outgoing`, `quoted` | |
| `prev_msg_id` | the row rendered directly above. See completeness, below |
| `is_window_top`, `top_of_chat_seen` | capture-position flags |
| `dom_len` | `len(raw_text)`, a cheap truncation check |
| `captured_at`, `source` | provenance |

**3. Completeness that is checkable, not assumed.** WhatsApp virtualises the
message list: only rows on screen exist in the DOM, so a scrape holds exactly
what has been rendered and nothing else. "Did I get everything?" cannot be
answered by a row count.

Every raw row therefore records the `data-id` of the row directly above it.
Rendered windows are contiguous slices of the conversation, so the capture is
complete exactly when **every stored predecessor is itself stored, with a single
unresolved head**, and that head is the first message in the chat. `GET
/coverage` computes this:

- `broken_links` — a stored row whose predecessor is missing. Each one is a hole,
  and it names the exact place history is absent.
- `unresolved_heads` — stretches whose top was never joined to anything older.
  `1` means one head, i.e. the beginning. More than 1 means gaps remain.
- `top_of_chat_seen` — the start-of-conversation encryption notice was on screen,
  which is WhatsApp's own statement that there is nothing older to load.
- `complete` — all three conditions hold.

A row first seen at the top of a rendered window has no known predecessor. When
you scroll further and it is seen again mid-window, the content script re-sends
it with the link it has now learned, and the server refuses to let an empty
predecessor overwrite a known one, since that would fabricate a gap.

**4. A MutationObserver instead of a bare 1.5s poll.** Scrolling back fast can
render and discard a whole screen of history between two timer ticks, and those
messages would simply be absent. Capture is now driven by WhatsApp's own
rendering, with the poll kept as a floor. Observation is a read; nothing is
mutated.

**5. `/health` reports freshness.** Per the 2026-07-30 incident, a row count
says nothing about whether anything is still arriving. `ok` is now false when
the browser side has stopped pushing, and `seconds_since_probe` is the number
that tells the truth.

## Running a backfill

The scrolling is done **by hand, on purpose**. Automating it would be a write
into WhatsApp and is forbidden by the read-only rule; the gate blocks the
primitives that would allow it.

1. Confirm the service is up and knows the route:
   `curl -s localhost:8137/health | python3 -m json.tool`
2. Firefox, `about:debugging#/runtime/this-firefox`, "Load Temporary Add-on",
   pick `~/whatsapp-tap-extension/manifest.json`. Re-run `ops/install_ext.sh`
   first if the extension changed; Firefox loads the copy in `$HOME`, not the
   one in `/mnt`, because the snap cannot read `/mnt`.
3. **Reload the `web.whatsapp.com` tab.** The content script injects on page
   load only.
4. Open the chat. Confirm the exact title landed in `titles_seen` and that it is
   `allowed`.
5. Start the watcher: `ops/backfill_watch.sh`
6. Scroll up through the whole history. Keep scrolling until WhatsApp stops
   loading older messages and the encryption notice sits at the top. Watch
   `rows` climb and `broken_links` fall back to 0.
7. Stop when `COMPLETE: True`. If `broken_links` is non-zero, scroll back over
   the stretch that is still open; the chain will close.

## Limits, stated plainly

- **Media is text only.** WhatsApp media are authenticated blobs; the row is
  captured with its placeholder text and metadata, the file is not downloaded.
- **Nothing older than what WhatsApp will render.** If the phone never synced a
  stretch of history to this linked device, no amount of scrolling reaches it.
  `top_of_chat_seen` is the DOM's own claim about the beginning, not proof that
  the account never held more.
- **The reader is not supervised.** The systemd unit covers the server. The
  browser side is a temporary add-on that dies on Firefox restart, which is
  exactly how the 2026-07-30 silent death happened. `reader_live` in `/health`
  now says so rather than reporting green.
- **Ambiguous dates.** Where both parts of the date are ≤12, M/D is assumed;
  `raw_stamp` keeps the original either way.

## Tests

`ops/test_raw_lane.py` runs the whole lane against a throwaway lakehouse root
(synthetic rows, temp dir, real lakehouse untouched): routing, raw retention of
media rows, idempotency on replay, the predecessor-preservation guard, coverage
reporting both a complete chain and a hole, `match_all` matching, refusal of a
route pointing outside the lake, fail-closed on empty config, and that the
default `whatsapp_live` lane and its 10-column schema are unchanged.

    /mnt/projects/Deathstar-Lakehouse/.venv/bin/python ops/test_raw_lane.py
