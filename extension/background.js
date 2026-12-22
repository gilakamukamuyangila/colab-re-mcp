// background.js — service worker (MV3)
// Anti-AFK strategy: a periodic alarm keeps the Colab tab from being
// throttled/discarded, and the content script nudges the Colab UI
// (keyboard/mouse events into the page) every few minutes.
// It also stores the last seen PAIR_URL / PAIR_TOKEN so the popup can
// offer one-click copy for MCP pairing.

chrome.runtime.onInstalled.addListener(() => {
  chrome.alarms.create("colab-keepalive", { periodInMinutes: 1 });
  console.log("[colab-re-mcp] installed; keepalive alarm every 1 min");
});

chrome.alarms.onAlarm.addListener(async (alarm) => {
  if (alarm.name !== "colab-keepalive") return;
  // find the Colab tab and ping it so its timer keeps running
  const tabs = await chrome.tabs.query({ url: "https://colab.research.google.com/*" });
  for (const tab of tabs) {
    try {
      await chrome.tabs.sendMessage(tab.id, { type: "NUDGE" });
    } catch (e) {
      /* tab may not have the content script loaded; ignore */
    }
    // optional: health-check the last tunnel URL if we have one
    const { pairUrl, pairToken } = await chrome.storage.local.get(["pairUrl", "pairToken"]);
    if (pairUrl) {
      try {
        const res = await fetch(pairUrl + "/health", {
          headers: { Authorization: "Bearer " + pairToken },
        });
        await chrome.storage.local.set({ lastHealth: { ok: res.ok, ts: Date.now() } });
      } catch (e) {
        await chrome.storage.local.set({ lastHealth: { ok: false, ts: Date.now() } });
      }
    }
  }
});

// content script relays pairing strings found on the page
chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  if (msg.type === "PAIR_INFO" && msg.url && msg.token) {
    chrome.storage.local.set({ pairUrl: msg.url, pairToken: msg.token, pairTs: Date.now() });
    sendResponse({ ok: true });
  }
  return false;
});
