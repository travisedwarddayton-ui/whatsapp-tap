#!/usr/bin/env python3
"""Test the routed raw lane against a THROWAWAY lakehouse root.

Synthetic input only. Nothing here touches the real lakehouse: WA_TAP_LAKE_ROOT
and WA_TAP_CONFIG are pointed at a temp dir before the server module is
imported, so a failed test cannot write into a tenant.

Run:  /mnt/projects/Deathstar-Lakehouse/.venv/bin/python ops/test_raw_lane.py
"""
import json
import os
import pathlib
import sys
import tempfile

TMP = pathlib.Path(tempfile.mkdtemp(prefix="wa-tap-test-"))
(TMP / "lance").mkdir()
CFG = TMP / "whitelist.json"
CFG.write_text(json.dumps({
    "groups": ["bartholdi"],
    "self_name": "Travis Dayton",
    "routes": [{"match": "grace dad brok", "database": "TestTenant",
                "table": "raw_chat", "mode": "raw"}],
}))
os.environ["WA_TAP_LAKE_ROOT"] = str(TMP / "lance")
os.environ["WA_TAP_LAKE"] = str(TMP / "lance" / "Bartholdi")
os.environ["WA_TAP_CONFIG"] = str(CFG)
# Live state is operational evidence. A test must never write into it.
os.environ["WA_TAP_STATE"] = str(TMP / "state")

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "server"))
import app as srv                                             # noqa: E402

fails = []


def check(name, cond, detail=""):
    print(("PASS  " if cond else "FAIL  ") + name + ("  " + detail if detail else ""))
    if not cond:
        fails.append(name)


def msg(**kw):
    base = dict(msg_id="", chat_title="Grace Dad Brok", author="", occurred_at="",
                raw_stamp="", body="", raw_text="", day_divider="",
                prev_msg_id="", is_window_top=False, top_of_chat_seen=False)
    base.update(kw)
    return srv.Msg(**base)


def ingest(msgs):
    return srv.ingest(srv.Batch(messages=msgs))


# 1. A routed chat is allowed by its route alone, an unlisted chat is not.
check("route implies allow", srv.allowed("Grace Dad Brok"))
check("unlisted chat still rejected", not srv.allowed("Random Person"))
check("existing whitelist untouched", srv.allowed("Bartholdi Tech talent pool"))

# 2. Raw lane keeps a media only row that the default lane would drop.
r = ingest([
    msg(msg_id="msg001", raw_stamp="[10:00, 8/1/2026] Dad:", occurred_at="2026-08-01T10:00:00",
        author="Dad", body="morning", raw_text="morning 10:00", is_window_top=True,
        top_of_chat_seen=True, day_divider="8/1/2026"),
    msg(msg_id="msg002", raw_text="​ 10:01", prev_msg_id="msg001", day_divider="8/1/2026"),
    msg(msg_id="msg003", raw_stamp="[10:02, 8/1/2026] Travis Dayton:", author="Travis Dayton",
        occurred_at="2026-08-01T10:02:00", body="ok", raw_text="ok 10:02", prev_msg_id="msg002"),
])
check("raw lane wrote all three rows", r["written"] == 3, str(r))

db = __import__("lancedb").connect(TMP / "lance" / "TestTenant")
t = db.open_table("raw_chat")
df = t.to_pandas()
check("media row kept, not dropped", set(df["msg_id"]) == {"msg001", "msg002", "msg003"},
      str(sorted(df["msg_id"])))
check("media row typed as media_or_system",
      df.loc[df.msg_id == "msg002", "row_kind"].iloc[0] == "media_or_system")
check("stamped row typed as text", df.loc[df.msg_id == "msg001", "row_kind"].iloc[0] == "text")
check("outgoing derived from self_name", bool(df.loc[df.msg_id == "msg003", "outgoing"].iloc[0]))
check("day divider carried onto undated row",
      df.loc[df.msg_id == "msg002", "day_divider"].iloc[0] == "8/1/2026")

# 3. Idempotent: the same batch twice must not duplicate.
ingest([msg(msg_id="msg001", raw_stamp="[10:00, 8/1/2026] Dad:", author="Dad",
            occurred_at="2026-08-01T10:00:00", body="morning", raw_text="morning 10:00",
            is_window_top=True, top_of_chat_seen=True)])
check("idempotent on replay", t.count_rows() == 3, f"rows={t.count_rows()}")

# 4. A later sighting at the top of the window must NOT erase a known predecessor.
#    Without the guard this fakes a hole in the chain and coverage lies.
ingest([msg(msg_id="msg003", raw_stamp="[10:02, 8/1/2026] Travis Dayton:", author="Travis Dayton",
            body="ok", raw_text="ok 10:02", prev_msg_id="", is_window_top=True)])
df = t.to_pandas()
check("predecessor preserved against window-top overwrite",
      df.loc[df.msg_id == "msg003", "prev_msg_id"].iloc[0] == "msg002",
      repr(df.loc[df.msg_id == "msg003", "prev_msg_id"].iloc[0]))

# 5. Coverage: complete chain -> complete, and a hole is reported as a break.
cov = srv.coverage()["raw_routes"][0]
check("coverage reports complete chain", cov["complete"] is True, json.dumps(cov))
check("coverage counts media rows", cov["media_or_system"] == 1)

ingest([msg(msg_id="msg009", raw_stamp="[11:00, 8/2/2026] Dad:", author="Dad",
            occurred_at="2026-08-02T11:00:00", body="later", raw_text="later 11:00",
            prev_msg_id="msg008_missing")])
cov = srv.coverage()["raw_routes"][0]
check("coverage detects a missing predecessor", cov["broken_links"] == 1, json.dumps(cov))
check("incomplete chain is not reported complete", cov["complete"] is False)

# 6. Default lane behaviour is unchanged: chrome rows still dropped, and the
#    Bartholdi destination is untouched by the routed chat.
r = ingest([srv.Msg(msg_id="bar001", chat_title="Bartholdi Tech talent pool", raw_stamp="",
                    body="chrome row")])
check("default lane still drops unstamped chrome", r["written"] == 0 and r["rejected"] == 1, str(r))
r = ingest([srv.Msg(msg_id="bar002", chat_title="Bartholdi Tech talent pool",
                    raw_stamp="[09:00, 8/1/2026] Yves Cabanac:", author="Yves Cabanac",
                    body="hi")])
bt = __import__("lancedb").connect(TMP / "lance" / "Bartholdi").open_table("whatsapp_live")
check("default lane wrote to whatsapp_live", bt.count_rows() == 1)
check("default schema unchanged (10 cols)", len(bt.schema) == 10, str(bt.schema.names))

# 7. One lakehouse: a route pointing outside the lake root is refused.
CFG.write_text(json.dumps({"groups": [], "self_name": "Travis Dayton", "routes": [
    {"match": "escape", "database": "../../../etc", "table": "x", "mode": "raw"}]}))
check("route outside the lakehouse root refused", srv.routes() == [], str(srv.routes()))
check("empty config fails closed", not srv.allowed("escape hatch"))

# 8. match_all: every token must be present, so punctuation and word order in the
#    real group title cannot silently stop the capture, and a partial match still
#    does not widen it to some other chat.
CFG.write_text(json.dumps({"groups": [], "self_name": "Travis Dayton", "routes": [
    {"match_all": ["grace", "dad", "brok"], "database": "TestTenant",
     "table": "raw_chat", "mode": "raw"}]}))
check("match_all hits the plain title", srv.allowed("Grace Dad Brok"))
check("match_all survives punctuation", srv.allowed("Grace, Dad & Brok "))
check("match_all survives word order", srv.allowed("Brok / Dad / Grace"))
check("match_all does not fire on a partial", not srv.allowed("Grace and Dad"))
check("match_all does not fire on an unrelated chat", not srv.allowed("BCN Tech"))
check("match_all resolves to the raw destination",
      srv.route_for("Grace Dad Brok")["table"] == "raw_chat")

print()
print(f"temp lake: {TMP}")
print("FAILED: " + ", ".join(fails) if fails else "ALL PASS")
sys.exit(1 if fails else 0)
