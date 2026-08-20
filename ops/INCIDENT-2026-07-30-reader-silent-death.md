# Incident 2026-07-30: the reader died silently and every health check passed

## What happened

The tap captured 70 messages in a single burst on 2026-07-28 between 17:30:49 and
17:33:25, then captured nothing for two days. On 2026-07-30 a message arrived in
*Bartholdi Tech talent pool* at 13:10 and was not ingested. It was recovered only
because a human pasted it into a session by hand.

## Why nothing caught it

Every signal a monitor would look at was green:

| check | reading on 2026-07-30 |
|---|---|
| `systemctl is-active whatsapp-tap` | active (running), up 1 day 19h |
| `:8137` listening | yes, pid 2141461 |
| `GET /health` | `{"ok":true,"table":"whatsapp_live","rows":70}` |
| whitelist | correct, target chat allowed |
| Firefox running | yes |

The server is a **receiver**. Its health reflects its own liveness and the row count
it has ever written, neither of which says anything about whether the browser-side
reader is still pushing. `rows:70` is reported identically whether the last capture
was ten seconds or ten days ago.

The only signal that told the truth was the probe rate in the journal:

```
probes on 2026-07-28 ....... 1,872
probes in the last 24h .....     0
probes today ...............     0
last log line of any kind ..  2026-07-28 22:34
```

A feed that carried 1,872 probes in a day and zero the next day is an alarm. Nothing
was watching that number.

## Cost

The tap captured the *setup* of the recruiting thread and missed the payload. It holds
Yves Cabanac on 2026-07-28 14:24 saying "Planned next on our end is Eugen. When done,
same process." It does not hold either of the two interview debriefs that followed —
Eni Hoxha and Eugen Yzeiri — which are the substance the thread existed to produce.

Confirmed absent from the whole `Bartholdi` tenant: "Hoxha", "Yzeiri", "Tirana",
"OpenTelemetry". (Scanning for "Eugen" alone gives false positives in the certificate
tables, which carry Catalan street names — match on the surname instead.)

## Fix, in order of value

1. **Health must report freshness, not existence.** `/health` should carry
   `last_capture_at` and `seconds_since_last_capture`, and `ok` should go false past a
   threshold. As written, `ok:true` is a statement about the receiver, and the reader
   is the part that fails.
2. **Alarm on the probe rate, not on liveness.** The one true signal already exists in
   the journal and nothing reads it. A zero on a channel that carried 1,872 the day
   before is the alarm; the daily-mail path used for disk alerts is the obvious carrier.
3. **The reader needs its own supervision.** The systemd unit covers the server only.
   Whatever drives the browser has no unit, no restart policy, and no log anyone reads.

## The general lesson, restated because it keeps recurring

This is the ATH email-ingest failure again in a different service: `invalid_grant`
killed that feed for 13.4 hours unnoticed because an empty queue looks exactly like a
quiet one. **A zero on a feed with a known rate is an alarm, not a reading.** Any
ingest whose health check cannot distinguish "nothing arrived" from "nothing is
listening" will fail this way, and will fail silently.

## Not done here

The reader was not restarted. Anything attached to a live browser session gets probed
before it gets touched — killing the session to fix the capture would be its own
incident, and the recovery path for a logged-out WhatsApp Web session is manual.
