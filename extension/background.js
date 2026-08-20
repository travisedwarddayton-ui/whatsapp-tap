// Forwards batches from the content script to the local ingest endpoint.
// Lives in the background so the POST carries the extension's host permission
// and is never subject to the WhatsApp page's CSP.

console.log("[wa-tap:bg] background script loaded");   // if this is absent, the background never ran

const ENDPOINT = "http://127.0.0.1:8137/ingest";
const PROBE = "http://127.0.0.1:8137/probe";
let queue = [];
let flushing = false;

async function flush() {
  if (flushing || queue.length === 0) return;
  flushing = true;
  const batch = queue.splice(0, 200);
  try {
    const r = await fetch(ENDPOINT, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ messages: batch }),
    });
    if (!r.ok) throw new Error("HTTP " + r.status);
    const j = await r.json();
    console.log("[wa-tap] wrote", j.written, "rejected", j.rejected);
  } catch (e) {
    // Put them back and retry on the next tick. Losing messages silently would
    // be worse than a slow queue, because you would believe you were covered.
    queue = batch.concat(queue);
    console.warn("[wa-tap] ingest failed, will retry:", e.message);
  } finally {
    flushing = false;
  }
}

browser.runtime.onMessage.addListener((msg) => {
  if (msg && msg.kind === "wa-batch" && Array.isArray(msg.messages)) {
    queue = queue.concat(msg.messages);
  } else if (msg && msg.kind === "wa-health") {
    console.log("[wa-tap:bg] health received, posting probe");
    fetch(PROBE, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(msg.health),
    }).then((r) => console.log("[wa-tap:bg] probe ->", r.status))
      .catch((e) => console.error("[wa-tap:bg] PROBE FETCH FAILED:", e && e.message));
  }
});

setInterval(flush, 3000);
