# whatsapp-tap v1

Read only tap on an already open WhatsApp Web tab, into the Deathstar lakehouse.

## Why a browser extension and not a library

Around late June 2026 WhatsApp shipped the "Shortcake" companion linking flow,
which requires a passkey and a WebAuthn assertion a headless server cannot
produce. Baileys, whatsmeow and whatsapp-web.js all started returning 428 on
device linking. That route is broken, and it was never safe: those libraries
perform their own Noise handshake against the protocol, which is the fingerprint
that gets accounts permanently banned with no appeal.

This does none of that. You link the device normally, with the passkey, in
Firefox. The extension reads the DOM of a page you opened yourself. WhatsApp
sees an ordinary Web session.

**Read only by construction.** There is no code path in the extension that
sends a message, clicks a control, or writes anything back. Automation at
machine speed is what becomes behaviourally detectable, so it does none.

## Install

1. Firefox, `about:debugging#/runtime/this-firefox`, "Load Temporary Add-on",
   pick `extension/manifest.json`. (Temporary means it clears on restart. For a
   permanent install it needs signing via AMO, or an unbranded/Developer Edition
   build with `xpinstall.signatures.required=false`.)
2. Open `web.whatsapp.com` and link the device as normal.
3. Open the group. Messages start flowing as they render.

## Whitelist, fail closed

`~/.config/whatsapp-tap/whitelist.json`, case insensitive substring match on the
chat title. An empty or unreadable list captures **nothing**; the server returns
503 rather than failing open. Enforced in the server as well as the extension,
so a stale content script cannot widen the capture.

To add the second group, open it in WhatsApp Web, then read the exact title off:

    curl -s localhost:8137/health | python3 -m json.tool     # titles_seen

`titles_seen` records titles only, never message bodies, including for rejected
chats. Add the string to the whitelist and restart is not needed, the file is
read per request.

## Where it lands

Lakehouse tenant `Bartholdi`, **new** table `whatsapp_live`. It never touches
`conversations`, `documents` or `meta`. Primary key is WhatsApp's own `data-id`
and writes go through `merge_insert`, so reloads and rescans converge instead of
duplicating.

Embedding and promotion into `conversations` is deliberately a separate later
job, so ingest stays fast and a slow CPU embedder cannot stall capture.

    /mnt/projects/Deathstar-Lakehouse/.venv/bin/python -c "
    from lakehouse import sql
    print(sql('SELECT * FROM whatsapp_live ORDER BY occurred_at DESC LIMIT 20', db='Bartholdi').to_pandas())"

## Service

`whatsapp-tap.service`, enabled, binds `127.0.0.1:8137` only.

    systemctl status whatsapp-tap
    curl -s localhost:8137/health
    tail -f ~/.local/state/whatsapp-tap/tap.log

## Verifying extraction actually works

The selectors are structural and attribute based rather than class based, but
WhatsApp Web changes without notice. **Do not assume it is capturing.**

    curl -s localhost:8137/health | python3 -m json.tool

The `extension` block is the content script's own liveness, refreshed every 10s:

    "extension": {"scans": 40, "rowsSeen": 37, "forwarded": 12,
                  "lastExtractOk": true, "title": "...", "at": "..."}

`rowsSeen: 0` with a chat open means the selectors have drifted and need fixing.
That is the failure mode to watch, because it is silent: the service stays
healthy and the table simply stops growing. A missing or stale `at` means the
extension is not loaded or Firefox is closed.

Health is reported OUTWARD to this endpoint and never onto the page. An earlier
version exposed `window.__waTap` via `exportFunction`; that was the only write of
any kind into WhatsApp's page context, and it was removed.

## Known limits

- **Live tail, not history.** The message list is virtualised, so only rendered
  messages exist in the DOM. Capture starts from when it is running. For history,
  use WhatsApp's own Export chat once per group and ingest the txt.
- **Text only.** Images and voice notes are authenticated blobs, phase two.
- **Firefox must stay open** with the tab live and the device linked.
- **Date parsing.** `data-pre-plain-text` renders in the phone's locale. Where
  the day is ambiguous (both numbers under 13) it assumes M/D. `raw_stamp` keeps
  the original string so nothing is lost if that assumption is ever wrong.
