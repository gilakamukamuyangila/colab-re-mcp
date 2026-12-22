// popup.js — reads stored pairing info, offers one-click copy helpers.
const $ = (id) => document.getElementById(id);

async function load() {
  const { pairUrl, pairToken, pairTs, lastHealth } = await chrome.storage.local.get([
    "pairUrl", "pairToken", "pairTs", "lastHealth",
  ]);
  $("url").textContent = pairUrl || "(not detected yet)";
  $("token").textContent = pairToken ? pairToken.slice(0, 6) + "…" + pairToken.slice(-4) : "(not detected yet)";
  if (lastHealth) {
    const ago = Math.round((Date.now() - lastHealth.ts) / 1000);
    $("health").innerHTML = `tunnel health: <span class="${lastHealth.ok ? "ok" : "bad"}">${lastHealth.ok ? "OK" : "DOWN"}</span> (${ago}s ago)`;
  }
  window.__pair = { pairUrl, pairToken };
}

async function copy(text) {
  await navigator.clipboard.writeText(text);
}

$("copyUrl").onclick = () => copy(window.__pair.pairUrl || "");
$("copyToken").onclick = () => copy(window.__pair.pairToken || "");
$("copyPair").onclick = () =>
  copy(`pair_session(url="${window.__pair.pairUrl}", token="${window.__pair.pairToken}")`);
$("clear").onclick = async () => {
  await chrome.storage.local.remove(["pairUrl", "pairToken", "pairTs", "lastHealth"]);
  load();
};

load();
