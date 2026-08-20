// whatsapp-tap content script.
//
// READ ONLY. There is deliberately no code path in this file that sends a
// message, clicks a control, scrolls, or writes anything back to WhatsApp. It
// observes the DOM of a session the user opened themselves and forwards text to
// a local endpoint. From WhatsApp's side this is an ordinary Web session, which
// is the entire reason for doing it this way rather than with a protocol
// library. Scrolling back through history is done BY THE HUMAN; automating it
// would be a write and is forbidden.

const POLL_MS = 1500;
const OBSERVE_DEBOUNCE_MS = 200;

// msg_id -> prev_msg_id as last forwarded. A row is re-sent when we learn a
// predecessor we did not know before (it was the top of the rendered window the
// first time we saw it), because that link is what proves the capture has no
// holes. Anything else already sent is never sent twice.
const sentPrev = new Map();
let lastTitle = "";
let health = { scans: 0, rowsSeen: 0, forwarded: 0, lastExtractOk: null };
let topOfChat = false;
let scrollTop = -1;
let observer = null;
let observed = null;
let pending = null;

// Start of conversation sentinel. WhatsApp renders the encryption notice as the
// first bubble of a chat once history is loaded all the way back, so seeing it
// is the DOM's own statement that there is nothing older to fetch. Matched in
// the languages this account actually renders in.
const TOP_RE = /end-to-end encrypted|extremo a extremo|bout en bout|Ende-zu-Ende/i;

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

// The message list in DOM order, INCLUDING the nodes between messages: date
// separators and system notices carry no data-id, and they are what gives an
// undated media row its day.
function listNodes() {
  const main = document.querySelector("#main");
  if (!main) return { container: null, nodes: [] };
  // WhatsApp CHANGED the data-id format. It used to be "false_<jid>_<msgid>",
  // which is why the old code filtered on an underscore and on a true_/false_
  // prefix. The live fingerprint reported parts=1 bool=false len=20, i.e. a bare
  // 20 char message id with no underscores, so that filter rejected all rows.
  // Take every data-id row and classify afterwards.
  const first = main.querySelector("div[data-id]");
  if (!first) return { container: null, nodes: [] };
  const wrapper = first.closest("div[role='row']") || first;
  const container = wrapper.parentElement || main;
  return { container, nodes: Array.from(container.children) };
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

// A separator is a short single line with no message id: "TODAY", "YESTERDAY",
// "8/20/2026", "Monday". Matching on shape rather than on English keeps it
// working whatever locale the phone renders in.
function isSeparator(text) {
  return text.length > 0 && text.length <= 40 && text.indexOf("\n") === -1;
}

function extract(row, rawText) {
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

  let quoted = "";
  const q = row.querySelector('[data-testid="quoted-message"]');
  if (q) quoted = (q.innerText || "").replace(/\s+/g, " ").trim().slice(0, 4000);

  // Outgoing can no longer be read off the id. WhatsApp marks the bubble with a
  // message-out / message-in class; fall back to null-ish false if absent, and
  // the server then derives it from the author name.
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
    // A media only or system row has no body. It is STILL a message and is kept:
    // raw_text carries whatever WhatsApp rendered, so a corpus that claims to be
    // complete does not quietly lose every photo, voice note and deleted message.
    body: body.slice(0, 20000),
    raw_text: rawText.slice(0, 40000),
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
    "span.selectable-text": q(main, "span.selectable-text"),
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
  lastTitle = title;

  const { container, nodes } = listNodes();
  if (!container) { health.rowsSeen = 0; health.lastExtractOk = false; return; }
  attachObserver(container);

  // Scroll position is READ for progress reporting only. Nothing here moves it.
  const scroller = container.closest("[data-tab]") || container.parentElement;
  scrollTop = scroller && typeof scroller.scrollTop === "number" ? scroller.scrollTop : -1;

  let divider = "";
  let prevId = "";
  let windowTop = true;
  let seenTop = false;
  const batch = [];
  let rowCount = 0;

  for (let i = 0; i < nodes.length; i++) {
    const node = nodes[i];
    const row = (node.matches && node.matches("div[data-id]"))
      ? node
      : node.querySelector("div[data-id]");
    const text = (node.innerText || "").trim();

    if (TOP_RE.test(text) && i < 4) seenTop = true;

    if (!row) {
      if (isSeparator(text)) divider = text;      // date separator, carry it down
      continue;
    }
    rowCount += 1;

    const m = extract(row, text);
    if (!m) continue;

    // The chain. Rendered windows are contiguous slices of the conversation, so
    // recording the row directly above turns "did I get everything?" from a
    // guess into a graph check: every stored predecessor must itself be stored.
    const prev = windowTop ? "" : prevId;
    const known = sentPrev.get(m.msg_id);
    const isNew = known === undefined;
    const learnedPrev = !isNew && !known && prev;
    if (isNew || learnedPrev) {
      sentPrev.set(m.msg_id, prev);
      batch.push({
        ...m,
        chat_title: title,
        day_divider: divider,
        prev_msg_id: prev,
        is_window_top: windowTop,
        top_of_chat_seen: seenTop,
      });
    }
    prevId = m.msg_id;
    windowTop = false;
  }

  health.rowsSeen = rowCount;
  health.lastExtractOk = rowCount > 0;
  topOfChat = seenTop;

  if (batch.length) {
    // The whitelist is enforced server side as well. Sending the title and
    // letting the server decide is deliberate: it lets the operator discover
    // the exact title string to allow without the extension ever holding a
    // wider capture rule than the server does.
    browser.runtime.sendMessage({ kind: "wa-batch", messages: batch });
    health.forwarded += batch.length;
  }
}

// A 1.5s poll loses rows when you scroll back fast: the virtualised list can
// render and discard a whole screen of history between two ticks, and those
// messages are then simply absent from a corpus that claims to be complete.
// Observing the list means the scrape is driven by WhatsApp's own rendering
// instead of by a timer. Observation is a read; nothing is mutated.
function attachObserver(container) {
  if (observed === container && observer) return;
  if (observer) observer.disconnect();
  observer = new MutationObserver(() => {
    if (pending) clearTimeout(pending);
    pending = setTimeout(() => {
      pending = null;
      try { scan(); } catch (e) { console.warn("[wa-tap]", e); }
    }, OBSERVE_DEBOUNCE_MS);
  });
  observer.observe(container, { childList: true, subtree: true });
  observed = container;
  console.log("[wa-tap] observing message list");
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
  const payload = {
    ...health,
    title: lastTitle,
    topOfChat,
    scrollTop: scrollTop < 0 ? 0 : Math.round(scrollTop),
    dom: domFingerprint(),
  };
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
