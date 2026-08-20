#!/usr/bin/env python3
"""whatsapp-tap ingest endpoint.

Receives messages scraped from an already open WhatsApp Web tab by the Firefox
extension and writes them into the Deathstar lakehouse.

Design notes
------------
* Read only. This service never sends a WhatsApp message and the extension has
  no code path that does. The whole point is that WhatsApp only ever sees an
  ordinary Web session.
* ADDITIVE ONLY. Writes to a NEW table `whatsapp_live` inside the existing
  `Bartholdi` tenant. It never touches `conversations`, `documents` or `meta`.
  Embedding and promotion into `conversations` is a separate later job so that
  ingest stays fast and decoupled.
* Idempotent. Primary key is WhatsApp's own `data-id`, which is stable per
  message, and writes go through `merge_insert`, so replays and page reloads
  converge instead of duplicating.
* Fail closed on the whitelist, and enforced HERE as well as in the extension.
  A compromised or stale content script cannot widen the capture.
* Binds to 127.0.0.1 only.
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

LAKE = pathlib.Path(os.environ.get(
    "WA_TAP_LAKE", "/mnt/projects/Deathstar-Lakehouse/lance/Bartholdi"))
TABLE = "whatsapp_live"
CONFIG = pathlib.Path(os.environ.get(
    "WA_TAP_CONFIG", pathlib.Path.home() / ".config/whatsapp-tap/whitelist.json"))
STATE = pathlib.Path.home() / ".local/state/whatsapp-tap"
STATE.mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[logging.FileHandler(STATE / "tap.log"), logging.StreamHandler()],
)
log = logging.getLogger("whatsapp-tap")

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

_lock = threading.Lock()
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


def whitelist() -> list[str]:
    """Lowercased substrings. A chat is captured only if its title contains one."""
    if not CONFIG.exists():
        return []
    try:
        raw = json.loads(CONFIG.read_text())
        return [s.strip().lower() for s in raw.get("groups", []) if s.strip()]
    except Exception as e:                                    # never fail open
        log.error("whitelist unreadable, failing closed: %s", e)
        return []


def self_name() -> str:
    """Own WhatsApp display name, used to derive outgoing."""
    try:
        return (json.loads(CONFIG.read_text()).get("self_name") or "").strip()
    except Exception:
        return ""


def allowed(title: str) -> bool:
    t = (title or "").strip().lower()
    return bool(t) and any(w in t for w in whitelist())


class Msg(BaseModel):
    msg_id: str = Field(min_length=3, max_length=512)
    chat_title: str = Field(max_length=512)
    author: str = Field(default="", max_length=256)
    occurred_at: str = Field(default="", max_length=64)
    raw_stamp: str = Field(default="", max_length=256)
    body: str = Field(default="", max_length=20000)
    outgoing: bool = False
    quoted: str = Field(default="", max_length=4000)


class Batch(BaseModel):
    messages: list[Msg] = Field(default_factory=list, max_length=500)


def open_table(db):
    names = db.list_tables()
    names = getattr(names, "tables", names)               # lancedb 0.34 quirk
    if TABLE in names:
        return db.open_table(TABLE)
    log.info("creating %s", TABLE)
    return db.create_table(TABLE, schema=SCHEMA)


class Probe(BaseModel):
    scans: int = 0
    rowsSeen: int = 0
    forwarded: int = 0
    lastExtractOk: bool | None = None
    title: str = Field(default="", max_length=512)
    via: str = Field(default="", max_length=32)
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


@app.get("/health")
def health():
    db = lancedb.connect(LAKE)
    names = db.list_tables()
    names = getattr(names, "tables", names)
    rows = db.open_table(TABLE).count_rows() if TABLE in names else 0
    seen = json.loads((STATE / "seen_titles.json").read_text()) \
        if (STATE / "seen_titles.json").exists() else {}
    return {
        "ok": True,
        "table": TABLE,
        "rows": rows,
        "whitelist": whitelist(),
        "titles_seen": seen,          # so you can copy the exact string to allow
        "extension": json.loads((STATE / "probe.json").read_text())
                     if (STATE / "probe.json").exists() else None,
    }


@app.post("/ingest")
def ingest(batch: Batch):
    if not batch.messages:
        return {"written": 0, "rejected": 0}

    wl = whitelist()
    if not wl:
        raise HTTPException(503, "whitelist empty or unreadable, refusing to capture")

    # Record every title we are offered, allowed or not, so the operator can see
    # the exact string to whitelist. Titles only. Never bodies.
    titles_path = STATE / "seen_titles.json"
    seen = json.loads(titles_path.read_text()) if titles_path.exists() else {}

    rows, rejected = [], 0
    now = dt.datetime.now().astimezone().isoformat(timespec="seconds")
    for m in batch.messages:
        t = m.chat_title.strip()
        entry = seen.setdefault(t, {"allowed": allowed(t), "count": 0})
        entry["allowed"] = allowed(t)
        entry["count"] += 1
        if not entry["allowed"]:
            rejected += 1
            continue
        # Drop page chrome. Real messages always carry a data-pre-plain-text
        # stamp; the encryption notice, attachment filename chips and the group
        # header do not, and were landing as empty authored rows.
        if not m.raw_stamp.strip():
            rejected += 1
            continue
        me = self_name()
        outgoing = bool(me) and m.author.strip().lower() == me.lower()
        rows.append({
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
    if rows:
        with _lock:
            db = lancedb.connect(LAKE)
            tbl = open_table(db)
            (tbl.merge_insert("msg_id")
                .when_matched_update_all()
                .when_not_matched_insert_all()
                .execute(rows))
            written = len(rows)
        log.info("wrote %d, rejected %d", written, rejected)

    return {"written": written, "rejected": rejected}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=int(os.environ.get("WA_TAP_PORT", 8137)))
