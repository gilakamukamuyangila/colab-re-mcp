// content.js — runs inside colab.research.google.com tabs.
// 1) Watches the page for the bootstrap output (PAIR_URL / PAIR_TOKEN lines)
//    and relays them to the background for storage.
// 2) On NUDGE (alarm every minute) synthesizes tiny user-activation events
//    so Colab's idle detection does not disconnect the runtime, and clicks
//    the "reconnect / keep alive" affordances if present.

const RE_URL = /https:\/\/[A-Za-z0-9-]+\.trycloudflare\.com/;
const RE_TOKEN = /PAIR_TOKEN:\s*(\S+)/;

let lastSeen = "";

function scanForPairInfo() {
  // Colab renders cell output in the DOM; scan text nodes cheaply
  const text = document.body.innerText || "";
  if (text === lastSeen) return;
  lastSeen = text;
  const mUrl = text.match(RE_URL);
  const mTok = text.match(RE_TOKEN);
  if (mUrl && mTok) {
    chrome.runtime.sendMessage(
      { type: "PAIR_INFO", url: mUrl[0], token: mTok[1] },
      () => void chrome.runtime.lastError // ignore if background asleep
    );
  }
}

function nudge() {
  const opts = { bubbles: true, cancelable: false, composed: true };
  const target = document.body || document.documentElement;
  target.dispatchEvent(new MouseEvent("mousemove", { clientX: 1, clientY: 1, ...opts }));
  target.dispatchEvent(new KeyboardEvent("keydown", { key: "Shift", ...opts }));
  target.dispatchEvent(new KeyboardEvent("keyup", { key: "Shift", ...opts }));
  // Colab-specific: poke the toolbar focus so the notebook counts as active
  const focusTarget = document.querySelector("colab-connect-button") ||
    document.querySelector("paper-button#connect") ||
    document.querySelector("#connect");
  if (focusTarget) {
    focusTarget.dispatchEvent(new MouseEvent("mousedown", opts));
    focusTarget.dispatchEvent(new MouseEvent("mouseup", opts));
  }
}

chrome.runtime.onMessage.addListener((msg, _s, sendResponse) => {
  if (msg.type === "NUDGE") {
    nudge();
    sendResponse({ ok: true, at: Date.now() });
  }
  return false;
});

// initial scan + rescan when DOM changes settle (Colab outputs stream in)
scanForPairInfo();
const mo = new MutationObserver(() => scanForPairInfo());
mo.observe(document.body, { childList: true, subtree: true, characterData: true });

// own timer as backup to the alarm (alarms can be throttled too)
setInterval(() => { scanForPairInfo(); nudge(); }, 60 * 1000);
console.log("[colab-re-mcp] content script active");
