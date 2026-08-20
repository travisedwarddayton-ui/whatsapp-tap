#!/usr/bin/env python3
"""whatsapp-tap ingest endpoint.

Receives messages scraped from an already open WhatsApp Web tab by the Firefox
extension and writes them into the Deathstar lakehouse.

Design notes
------------
* Read only. This service never sends a WhatsApp message and the extension has
  no code path that does. The whole point is that WhatsApp only ever sees an
  ordinary Web session.
* ADDITIVE ONLY. Default destination is the NEW table `whatsapp_live` inside the
  existing `Bartholdi` tenant. It never touches `conversations`, `documents` or
  `meta`. Embedding and promotion into `conversations` is a separate later job
  so that ingest stays fast and decoupled.
* ROUTED. A chat can be sent to its own tenant and table via `routes` in the
  config, and a route may ask for `mode: "raw"`, which stores EVERY rendered row
  including media, system notices and anything without a parseable timestamp.
  The default lane is unchanged and still drops chrome rows.
* ONE LAKEHOUSE. Route destinations are resolved strictly under
  /mnt/projects/Deathstar-Lakehouse/lance and a route that tries to escape that
  root is refused. There is exactly one lakehouse on this machine.
* Idempotent. Primary key is WhatsApp's own `data-id`, which is stable per
  message, and writes go through `merge_insert`, so replays and page reloads
  converge instead of duplicating.
* Fail closed on the whitelist, and enforced HERE as well as in the extension.
  A compromised or stale content script cannot widen the capture.
* Binds to 127.0.0.1 only.

Coverage, and why `prev_msg_id` exists
--------------------------------------
WhatsApp virtualises the message list: only the rows on screen exist in the DOM,
so a scrape can only ever hold what has been rendered. To make coverage provable
rather than hopeful, every raw row records the `data-id` of the row immediately
above it in the rendered window. Rendered windows are contiguous slices of the
conversation, so a chat is fully captured exactly when every stored row's
predecessor is also stored, with a single unresolved head at the top of the
conversation. `/coverage` computes that chain and reports the breaks, which are
the precise places history is still missing.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import os
import pathlib
import re
import threading

import lancedb
import pyarrow as pa
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

# The ONE lakehouse. Every destination is resolved under this root; see the
# one-lakehouse hard rule. Overridable only for tests.
LAKE_ROOT = pathlib.Path(os.environ.get(
    "WA_TAP_LAKE_ROOT", "/mnt/projects/Deathstar-Lakehouse/lance")).resolve()
LAKE = pathlib.Path(os.environ.get("WA_TAP_LAKE", str(LAKE_ROOT / "Bartholdi")))
TABLE = "whatsapp_live"
CONFIG = pathlib.Path(os.environ.get(
    "WA_TAP_CONFIG", pathlib.Path.home() / ".config/whatsapp-tap/whitelist.json"))
# Overridable so a test run cannot write into live operational state. It did
# once: ops/test_raw_lane.py put a synthetic chat title and a fake
# last_capture entry into the real state dir, which is exactly the kind of
# artefact that later gets read as evidence.
STATE = pathlib.Path(os.environ.get(
    "WA_TAP_STATE", str(pathlib.Path.home() / ".local/state/whatsapp-tap")))
STATE.mkdir(parents=True, exist_ok=True)

DB_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
TABLE_NAME_RE = re.compile(r"^[A-Za-z0-9_]{1,64}$")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[logging.FileHandler(STATE / "tap.log"), logging.StreamHandler()],
)
log = logging.getLogger("whatsapp-tap")

# Default lane. Unchanged: this is the schema the existing Bartholdi rows use.
SCHEMA = pa.schema([
    ("msg_id", pa.string()),        # WhatsApp data-id, the idempotency key
    ("chat_title", pa.string()),
    ("author", pa.string()),
    ("occurred_at", pa.string()),   # ISO 8601, local tz offset kept
    ("raw_stamp", pa.string()),     # the original "[15:32, 7/28/2026] Name:" text
    ("body", pa.string()),
    ("outgoing", pa.bool_()),
    ("quoted", pa.string()),
    ("captured_at", pa.string()),
    ("source", pa.string()),
])

# Raw lane. Nothing is dropped and nothing is normalised away: `raw_text` is the
# row exactly as WhatsApp rendered it, so a row whose stamp or body could not be
# parsed is still recoverable by hand instead of lost.
RAW_SCHEMA = pa.schema([
    ("msg_id", pa.string()),        # WhatsApp data-id, the idempotency key
    ("chat_title", pa.string()),
    ("author", pa.string()),        # "" when the row carries no stamp
    ("occurred_at", pa.string()),   # ISO 8601 local, "" when unparseable
    ("raw_stamp", pa.string()),     # "[15:32, 7/28/2026] Name:" verbatim
    ("day_divider", pa.string()),   # nearest date separator above the row
    ("body", pa.string()),          # best effort message text
    ("raw_text", pa.string()),      # FULL rendered text of the row, never dropped
    ("row_kind", pa.string()),      # text | media_or_system
    ("has_stamp", pa.bool_()),
    ("outgoing", pa.bool_()),
    ("quoted", pa.string()),
    ("prev_msg_id", pa.string()),   # row immediately above, "" if head of window
    ("is_window_top", pa.bool_()),  # was topmost rendered row when captured
    ("top_of_chat_seen", pa.bool_()),  # start-of-conversation sentinel on screen
    ("dom_len", pa.int32()),        # len(raw_text), cheap truncation check
    ("captured_at", pa.string()),
    ("source", pa.string()),
])

_lock = threading.Lock()
# msg_id -> prev_msg_id, per destination table. Guards against a later capture
# that saw the row at the top of the window (prev unknown) erasing a predecessor
# we already learned. Populated lazily from the table on first use.
_prev_cache: dict[str, dict[str, str]] = {}
app = FastAPI(title="whatsapp-tap")

# The extension posts application/json, which is a NON-SIMPLE content type, so
# the browser sends a CORS preflight OPTIONS first. Without this the preflight
# 405s, the real POST is never sent, and the failure is invisible from the page
# console: you just see an idle established socket. That cost several rounds of
# debugging. Scoped to the extension's own origin; the server is loopback only.
app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=r"^moz-extension://.*$",
    allow_methods=["POST", "OPTIONS"],
    allow_headers=["Content-Type"],
    max_age=600,
)


def config() -> dict:
    if not CONFIG.exists():
        return {}
    try:
        return json.loads(CONFIG.read_text())
    except Exception as e:                                    # never fail open
        log.error("config unreadable, failing closed: %s", e)
        return {}


def whitelist() -> list[str]:
    """Lowercased substrings. A chat is captured only if its title contains one."""
    return [s.strip().lower() for s in config().get("groups", []) if s.strip()]


def routes() -> list[dict]:
    """Per chat destinations. A configured route is itself an allow decision.

    Each entry: {"match": <lowercased substring>, "database": <tenant dir>,
                 "table": <table name>, "mode": "raw" | "default"}.

    `match_all` is the alternative to `match`: a list of tokens that must ALL
    appear in the title. WhatsApp titles are whatever the group was named, so
    "Grace Dad Brok" and "Grace, Dad & Brok" are the same chat to a human and
    two different strings to a substring test. Tokens survive that without
    widening the rule the way a single short substring would.
    """
    out = []
    for r in config().get("routes", []):
        m = (r.get("match") or "").strip().lower()
        toks = [str(x).strip().lower() for x in (r.get("match_all") or []) if str(x).strip()]
        db = (r.get("database") or "").strip()
        tb = (r.get("table") or "").strip()
        if not ((m or toks) and DB_NAME_RE.match(db) and TABLE_NAME_RE.match(tb)):
            log.error("ignoring malformed route: %s", r)
            continue
        dest = (LAKE_ROOT / db).resolve()
        # One lakehouse. A route may pick a tenant, never a path outside the lake.
        if dest.parent != LAKE_ROOT:
            log.error("route escapes the lakehouse root, refusing: %s", r)
            continue
        out.append({"match": m, "match_all": toks, "database": db, "table": tb,
                    "mode": "raw" if r.get("mode") == "raw" else "default",
                    "path": dest})
    return out


def route_for(title: str) -> dict | None:
    t = (title or "").strip().lower()
    if not t:
        return None
    for r in routes():
        if r["match"] and r["match"] in t:
            return r
        if r["match_all"] and all(tok in t for tok in r["match_all"]):
            return r
    return None


def self_name() -> str:
    """Own WhatsApp display name, used to derive outgoing."""
    return (config().get("self_name") or "").strip()


def allowed(title: str) -> bool:
    t = (title or "").strip().lower()
    if not t:
        return False
    return any(w in t for w in whitelist()) or route_for(t) is not None


class Msg(BaseModel):
    msg_id: str = Field(min_length=3, max_length=512)
    chat_title: str = Field(max_length=512)
    author: str = Field(default="", max_length=256)
    occurred_at: str = Field(default="", max_length=64)
    raw_stamp: str = Field(default="", max_length=256)
    body: str = Field(default="", max_length=20000)
    outgoing: bool = False
    quoted: str = Field(default="", max_length=4000)
    # Raw lane extras. Ignored by the default lane so the two can share a batch.
    raw_text: str = Field(default="", max_length=40000)
    day_divider: str = Field(default="", max_length=128)
    prev_msg_id: str = Field(default="", max_length=512)
    is_window_top: bool = False
    top_of_chat_seen: bool = False


class Batch(BaseModel):
    messages: list[Msg] = Field(default_factory=list, max_length=500)


def open_table(db, table: str, schema: pa.Schema):
    names = db.list_tables()
    names = getattr(names, "tables", names)               # lancedb 0.34 quirk
    if table in names:
        return db.open_table(table)
    log.info("creating %s", table)
    return db.create_table(table, schema=schema)


def prev_cache(key: str, tbl) -> dict[str, str]:
    """msg_id -> best known prev_msg_id for a raw table, loaded once."""
    if key not in _prev_cache:
        cache: dict[str, str] = {}
        try:
            df = tbl.to_pandas()[["msg_id", "prev_msg_id"]]
            cache = {str(a): str(b or "") for a, b in
                     zip(df["msg_id"], df["prev_msg_id"])}
        except Exception as e:
            log.warning("prev cache load failed for %s: %s", key, e)
        _prev_cache[key] = cache
    return _prev_cache[key]


class Probe(BaseModel):
    scans: int = 0
    rowsSeen: int = 0
    forwarded: int = 0
    lastExtractOk: bool | None = None
    title: str = Field(default="", max_length=512)
    via: str = Field(default="", max_length=32)
    topOfChat: bool = False
    scrollTop: int = 0
    dom: dict = Field(default_factory=dict)


@app.post("/probe")
def probe(p: Probe):
    """Extension liveness. Records the open chat TITLE only, never a body."""
    t = (p.title or "").strip()
    if t:
        tp = STATE / "seen_titles.json"
        seen = json.loads(tp.read_text()) if tp.exists() else {}
        e = seen.setdefault(t, {"allowed": allowed(t), "count": 0})
        e["allowed"] = allowed(t)
        e["seen_via_probe"] = True
        tp.write_text(json.dumps(seen, indent=2, ensure_ascii=False))
    (STATE / "probe.json").write_text(json.dumps(
        {**p.model_dump(), "at": dt.datetime.now().astimezone().isoformat(timespec="seconds")},
        indent=2, ensure_ascii=False))
    return {"ok": True}


def _age_seconds(iso: str) -> int | None:
    try:
        return int((dt.datetime.now().astimezone()
                    - dt.datetime.fromisoformat(iso)).total_seconds())
    except Exception:
        return None


def _last_capture() -> dict:
    p = STATE / "last_capture.json"
    return json.loads(p.read_text()) if p.exists() else {}


def _count(path: pathlib.Path, table: str) -> int:
    try:
        db = lancedb.connect(path)
        names = db.list_tables()
        names = getattr(names, "tables", names)
        return db.open_table(table).count_rows() if table in names else 0
    except Exception:
        return 0


@app.get("/health")
def health():
    """Liveness AND freshness.

    The 2026-07-30 incident: the reader died and every check stayed green,
    because a row count says nothing about whether anything is still arriving.
    `ok` now goes false when the browser side has gone quiet, and the probe and
    capture ages are the numbers to watch.
    """
    probe_p = STATE / "probe.json"
    probe_j = json.loads(probe_p.read_text()) if probe_p.exists() else None
    probe_age = _age_seconds(probe_j["at"]) if probe_j and probe_j.get("at") else None
    last = _last_capture()

    dests = [{"database": LAKE.name, "table": TABLE, "mode": "default",
              "rows": _count(LAKE, TABLE)}]
    for r in routes():
        dests.append({"database": r["database"], "table": r["table"],
                      "mode": r["mode"], "match": r["match"],
                      "rows": _count(r["path"], r["table"]),
                      "last_capture_at": last.get(f'{r["database"]}.{r["table"]}', {}).get("at"),
                      "seconds_since_last_capture": _age_seconds(
                          last.get(f'{r["database"]}.{r["table"]}', {}).get("at", ""))})

    seen = json.loads((STATE / "seen_titles.json").read_text()) \
        if (STATE / "seen_titles.json").exists() else {}
    reader_live = probe_age is not None and probe_age < 120
    return {
        "ok": reader_live,                 # false = the BROWSER side is not pushing
        "reader_live": reader_live,
        "seconds_since_probe": probe_age,
        "table": TABLE,                    # kept for the existing callers
        "rows": dests[0]["rows"],
        "destinations": dests,
        "whitelist": whitelist(),
        "routes": [{k: v for k, v in r.items() if k != "path"} for r in routes()],
        "titles_seen": seen,          # so you can copy the exact title to allow
        "extension": probe_j,
    }


@app.get("/coverage")
def coverage():
    """Chain integrity per raw route: is the capture actually complete?

    Every raw row knows the row rendered directly above it. Rendered windows are
    contiguous, so full history means: every stored predecessor is itself stored,
    and exactly one row has no predecessor (the first message in the chat).
    `unresolved_heads` above 1 is the count of places where scrolling has not yet
    joined two captured stretches.
    """
    out = []
    for r in routes():
        if r["mode"] != "raw":
            continue
        rec = {"database": r["database"], "table": r["table"], "rows": 0}
        try:
            db = lancedb.connect(r["path"])
            names = db.list_tables()
            names = getattr(names, "tables", names)
            if r["table"] not in names:
                out.append(rec | {"note": "table not created yet"})
                continue
            df = db.open_table(r["table"]).to_pandas()
            ids = set(df["msg_id"])
            heads = [m for m, p in zip(df["msg_id"], df["prev_msg_id"]) if not p]
            broken = [(m, p) for m, p in zip(df["msg_id"], df["prev_msg_id"])
                      if p and p not in ids]
            dated = sorted([d for d in df["occurred_at"] if d])
            days = sorted({d[:10] for d in dated})
            rec |= {
                "rows": int(len(df)),
                "chats": sorted(set(df["chat_title"])),
                "with_stamp": int(df["has_stamp"].sum()),
                "without_stamp": int((~df["has_stamp"]).sum()),
                "media_or_system": int((df["row_kind"] == "media_or_system").sum()),
                "oldest": dated[0] if dated else None,
                "newest": dated[-1] if dated else None,
                "days_covered": len(days),
                "first_day": days[0] if days else None,
                "last_day": days[-1] if days else None,
                "unresolved_heads": len(heads),
                "broken_links": len(broken),
                "top_of_chat_seen": bool(df["top_of_chat_seen"].any()),
                "complete": bool(len(heads) <= 1 and not broken
                                 and df["top_of_chat_seen"].any()),
            }
        except Exception as e:
            rec |= {"error": str(e)}
        out.append(rec)
    return {"ok": True, "raw_routes": out}


@app.post("/ingest")
def ingest(batch: Batch):
    if not batch.messages:
        return {"written": 0, "rejected": 0}

    if not whitelist() and not routes():
        raise HTTPException(503, "whitelist empty or unreadable, refusing to capture")

    # Record every title we are offered, allowed or not, so the operator can see
    # the exact string to whitelist. Titles only. Never bodies.
    titles_path = STATE / "seen_titles.json"
    seen = json.loads(titles_path.read_text()) if titles_path.exists() else {}

    # dest key -> rows
    buckets: dict[tuple, list[dict]] = {}
    rejected = 0
    now = dt.datetime.now().astimezone().isoformat(timespec="seconds")
    for m in batch.messages:
        t = m.chat_title.strip()
        entry = seen.setdefault(t, {"allowed": allowed(t), "count": 0})
        entry["allowed"] = allowed(t)
        entry["count"] += 1
        if not entry["allowed"]:
            rejected += 1
            continue

        r = route_for(t)
        me = self_name()
        outgoing = bool(me) and m.author.strip().lower() == me.lower()

        if r and r["mode"] == "raw":
            # RAW LANE: keep everything. A row with no stamp is a media message,
            # a system notice or a deleted message, and dropping it would put a
            # hole in a corpus whose whole point is that it is complete.
            raw_text = (m.raw_text or m.body or "").strip()
            if not raw_text and not m.raw_stamp.strip():
                rejected += 1                      # genuinely empty node, no signal
                continue
            key = (str(r["path"]), r["table"], "raw")
            buckets.setdefault(key, []).append({
                "msg_id": m.msg_id,
                "chat_title": t,
                "author": m.author.strip(),
                "occurred_at": m.occurred_at,
                "raw_stamp": m.raw_stamp,
                "day_divider": m.day_divider,
                "body": m.body,
                "raw_text": raw_text[:40000],
                "row_kind": "text" if m.body.strip() else "media_or_system",
                "has_stamp": bool(m.raw_stamp.strip()),
                "outgoing": outgoing or m.outgoing,
                "quoted": m.quoted,
                "prev_msg_id": m.prev_msg_id,
                "is_window_top": m.is_window_top,
                "top_of_chat_seen": m.top_of_chat_seen,
                "dom_len": int(len(raw_text)),
                "captured_at": now,
                "source": "firefox_dom",
            })
            continue

        # DEFAULT LANE, unchanged. Drop page chrome: real messages always carry a
        # data-pre-plain-text stamp; the encryption notice, attachment filename
        # chips and the group header do not, and were landing as empty rows.
        if not m.raw_stamp.strip():
            rejected += 1
            continue
        path = str(r["path"]) if r else str(LAKE)
        table = r["table"] if r else TABLE
        buckets.setdefault((path, table, "default"), []).append({
            "msg_id": m.msg_id,
            "chat_title": t,
            "author": m.author.strip(),
            "occurred_at": m.occurred_at,
            "raw_stamp": m.raw_stamp,
            "body": m.body,
            "outgoing": outgoing or m.outgoing,
            "quoted": m.quoted,
            "captured_at": now,
            "source": "firefox_dom",
        })
    titles_path.write_text(json.dumps(seen, indent=2, ensure_ascii=False))

    written = 0
    if buckets:
        with _lock:
            last = _last_capture()
            for (path, table, mode), rows in buckets.items():
                db = lancedb.connect(path)
                schema = RAW_SCHEMA if mode == "raw" else SCHEMA
                tbl = open_table(db, table, schema)
                if mode == "raw":
                    # Never let a later sighting at the top of the window erase a
                    # predecessor we already know: that would fake a gap in the
                    # chain /coverage relies on.
                    cache = prev_cache(f"{path}:{table}", tbl)
                    for row in rows:
                        known = cache.get(row["msg_id"], "")
                        if not row["prev_msg_id"] and known:
                            row["prev_msg_id"] = known
                        cache[row["msg_id"]] = row["prev_msg_id"]
                (tbl.merge_insert("msg_id")
                    .when_matched_update_all()
                    .when_not_matched_insert_all()
                    .execute(rows))
                written += len(rows)
                last[f"{pathlib.Path(path).name}.{table}"] = {
                    "at": now, "rows_in_batch": len(rows)}
                log.info("wrote %d to %s.%s (%s)",
                         len(rows), pathlib.Path(path).name, table, mode)
            (STATE / "last_capture.json").write_text(json.dumps(last, indent=2))
        if rejected:
            log.info("rejected %d", rejected)

    return {"written": written, "rejected": rejected}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=int(os.environ.get("WA_TAP_PORT", 8137)))
