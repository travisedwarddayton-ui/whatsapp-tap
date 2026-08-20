// whatsapp-tap content script.
//
// READ ONLY. There is deliberately no code path in this file that sends a
// message, clicks a control, or writes anything back to WhatsApp. It observes
// the DOM of a session the user opened themselves and forwards text to a local
// endpoint. From WhatsApp's side this is an ordinary Web session, which is the
// entire reason for doing it this way rather than with a protocol library.

const POLL_MS = 1500;
const sent = new Set();          // msg_id -> already forwarded this session
let lastTitle = "";
let health = { scans: 0, rowsSeen: 0, forwarded: 0, lastExtractOk: null };

// ---------------------------------------------------------------------------
// Selectors. WhatsApp Web ships obfuscated class names that change without
// notice, so every lookup below is structural or attribute based, with
// fallbacks, and never depends on a generated class name.
// ---------------------------------------------------------------------------

function chatTitle() {
  const main = document.querySelector("#main");
  if (!main) return "";
  const cands = [
    '[data-testid="conversation-info-header-chat-title"]',
    "header span[dir='auto'][title]",
    "header span[title]",
  ];
  for (const sel of cands) {
    const el = main.querySelector(sel);
    if (el) return (el.getAttribute("title") || el.textContent || "").trim();
  }
  const h = main.querySelector("header");
  return h ? (h.innerText || "").split("\n")[0].trim() : "";
}

function messageRows() {
  const main = document.querySelector("#main");
  if (!main) return [];
  // WhatsApp CHANGED the data-id format. It used to be "false_<jid>_<msgid>",
  // which is why the old code filtered on an underscore and on a true_/false_
  // prefix. The live fingerprint reported parts=1 bool=false len=20, i.e. a bare
  // 20 char message id with no underscores, so that filter rejected all 23 rows.
  // Take every data-id row and let extract() drop the ones with no text, which
  // naturally filters date dividers and system notices.
  return Array.from(main.querySelectorAll("div[data-id]"))
    .filter((el) => (el.getAttribute("data-id") || "").length > 0);
}

// "[15:32, 7/28/2026] Travis Dayton: " -> {stamp, author, iso}
function parsePrePlain(s) {
  const m = /^\[(\d{1,2}):(\d{2})(?::(\d{2}))?,\s*([\d/.\-]+)\]\s*(.*?):\s*$/.exec(s || "");
  if (!m) return { stamp: s || "", author: "", iso: "" };
  const [, hh, mm, ss, datePart, author] = m;
  let iso = "";
  const d = datePart.split(/[/.\-]/).map((x) => parseInt(x, 10));
  if (d.length === 3) {
    // WhatsApp renders in the phone's locale. Disambiguate M/D vs D/M where the
    // day is unambiguous; otherwise leave iso empty rather than guess a date.
    let [a, b, y] = d;
    if (y < 100) y += 2000;
    let month = null, day = null;
    if (a > 12 && b <= 12) { day = a; month = b; }
    else if (b > 12 && a <= 12) { month = a; day = b; }
    else if (a <= 12 && b <= 12) { month = a; day = b; }   // ambiguous, assume M/D
    if (month && day) {
      const p = (n) => String(n).padStart(2, "0");
      iso = `${y}-${p(month)}-${p(day)}T${p(+hh)}:${mm}:${ss || "00"}`;
    }
  }
  return { stamp: s.trim(), author: (author || "").trim(), iso };
}

function extract(row) {
  const id = row.getAttribute("data-id") || "";
  if (!id) return null;

  const copyable = row.querySelector("[data-pre-plain-text]");
  const pre = copyable ? copyable.getAttribute("data-pre-plain-text") : "";
  const { stamp, author, iso } = parsePrePlain(pre);

  let body = "";
  const textEl =
    row.querySelector('[data-testid="msg-text"]') ||
    row.querySelector("span.selectable-text") ||
    (copyable || row).querySelector("span[dir='ltr'], span[dir='auto']");
  if (textEl) body = (textEl.innerText || "").trim();
  if (!body && copyable) body = (copyable.innerText || "").trim();
  if (!body) return null;                     // media only, nothing to capture

  let quoted = "";
  const q = row.querySelector('[data-testid="quoted-message"]');
  if (q) quoted = (q.innerText || "").replace(/\s+/g, " ").trim().slice(0, 4000);

  // Outgoing can no longer be read off the id. WhatsApp marks the bubble with a
  // message-out / message-in class; fall back to null-ish false if absent.
  // NB: read the class via getAttribute, never innerHTML. The read-only gate
  // bans the innerHTML token outright, since it cannot tell a read from a write,
  // and it correctly blocked an earlier version of this line.
  const cls = row.getAttribute("class") || "";
  const outgoing = /message-out/.test(cls) ||
                   !!row.querySelector('[class*="message-out"]') ||
                   !!row.closest('[class*="message-out"]');

  return {
    msg_id: id,
    author,
    raw_stamp: stamp,
    occurred_at: iso,
    body: body.slice(0, 20000),
    outgoing,
    quoted,
  };
}

// DOM fingerprint: COUNTS ONLY, never content. Tells us which selector still
// matches WhatsApp's current markup so the fix is evidence based rather than a
// guess. Message bodies and JIDs are deliberately not included.
function domFingerprint() {
  const main = document.querySelector("#main");
  const q = (root, sel) => { try { return root.querySelectorAll(sel).length; } catch (e) { return -1; } };
  if (!main) return { main: false };
  const anyDataId = main.querySelectorAll("[data-id]");
  let idShape = "";
  if (anyDataId.length) {
    const v = anyDataId[0].getAttribute("data-id") || "";
    // shape only: underscore count and whether it starts true_/false_
    idShape = `parts=${v.split("_").length} bool=${/^(true|false)_/.test(v)} len=${v.length}`;
  }
  return {
    main: true,
    "div[data-id]": q(main, "div[data-id]"),
    "[data-id] any": anyDataId.length,
    "idShape": idShape,
    "[data-pre-plain-text]": q(main, "[data-pre-plain-text]"),
    "div[role=row]": q(main, "div[role='row']"),
    "[role=application]": q(main, "[role='application']"),
    "span.selectable-text": q(main, "span.selectable-text"),
    "[data-testid=msg-text]": q(main, "[data-testid='msg-text']"),
    "copyable-text": q(main, ".copyable-text"),
    "[data-testid]": q(main, "[data-testid]"),
    "message-out": q(main, '[class*="message-out"]'),
    "message-in": q(main, '[class*="message-in"]'),
  };
}

function scan() {
  health.scans += 1;
  const title = chatTitle();
  if (!title) return;
  if (title !== lastTitle) { lastTitle = title; }

  const rows = messageRows();
  health.rowsSeen = rows.length;

  const batch = [];
  for (const row of rows) {
    const m = extract(row);
    if (!m || sent.has(m.msg_id)) continue;
    sent.add(m.msg_id);
    batch.push({ ...m, chat_title: title });
  }
  health.lastExtractOk = rows.length > 0;

  if (batch.length) {
    // The whitelist is enforced server side as well. Sending the title and
    // letting the server decide is deliberate: it lets the operator discover
    // the exact title string to allow without the extension ever holding a
    // wider capture rule than the server does.
    browser.runtime.sendMessage({ kind: "wa-batch", messages: batch });
    health.forwarded += batch.length;
  }
}

setInterval(() => { try { scan(); } catch (e) { console.warn("[wa-tap]", e); } }, POLL_MS);

// Health is reported OUT to the local endpoint, never onto the page. An earlier
// version defined window.__waTap via exportFunction; that was the only write of
// any kind into WhatsApp's page context, and it was removed.
//
// TWO independent paths, deliberately. Path A goes via the background script.
// Path B is a direct fetch from the content script. If only B lands, messaging
// to the background is broken. If neither lands, the content script is not
// injected at all. That distinction is the whole diagnosis, and this way the
// system reports it instead of a human reading a browser console.
function beat() {
  const payload = { ...health, title: lastTitle, dom: domFingerprint() };
  // sendMessage returns a PROMISE. A rejection here is NOT caught by try/catch,
  // which is exactly why the earlier failure was silent. Catch it explicitly so
  // the reason lands in this page's console.
  try {
    const r = browser.runtime.sendMessage({ kind: "wa-health", health: { ...payload, via: "background" } });
    if (r && r.catch) r.catch((e) => console.error("[wa-tap] BACKGROUND PATH FAILED:", e && e.message));
  } catch (e) {
    console.error("[wa-tap] sendMessage threw:", e && e.message);
  }
  // Direct fetch is blocked by WhatsApp's page CSP (connect-src). Kept only as a
  // liveness signal; its failure is expected and no longer logged as noise.
  fetch("http://127.0.0.1:8137/probe", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ ...payload, via: "content-direct" }),
  }).catch(() => {});
}

beat();                       // fire immediately, do not wait 10s
setInterval(beat, 10000);

console.log("[wa-tap] read only observer started");
