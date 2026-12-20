// Popup: collects settings, runs the reader inside a pathofexile.com tab
// (same origin as the trade site, so the user's own login is used and no
// cookie ever leaves the browser), then copies the result to the clipboard.
"use strict";

const $ = (id) => document.getElementById(id);
const status = (text, cls) => { const s = $("status"); s.textContent = text; s.className = cls || ""; };

chrome.storage.local.get(["account", "league"], (v) => {
  if (v.account) $("account").value = v.account;
  if (v.league) $("league").value = v.league;
});

async function poeTab() {
  const tabs = await chrome.tabs.query({ url: "https://www.pathofexile.com/*" });
  if (tabs.length) return tabs[0];
  return null;
}

$("go").addEventListener("click", async () => {
  const account = $("account").value.trim();
  const league = $("league").value.trim();
  if (!account || !league) { status("Enter your account name and league first.", "err"); return; }
  chrome.storage.local.set({ account, league });
  const tab = await poeTab();
  if (!tab) {
    await chrome.tabs.create({ url: "https://www.pathofexile.com/trade2", active: true });
    status("Opened the PoE 2 trade site. Log in there if needed, then click the extension again.", "err");
    return;
  }
  $("go").disabled = true;
  status("Reading your public stash tabs ... (this takes a few seconds per 10 stacks)");
  try {
    const [res] = await chrome.scripting.executeScript({
      target: { tabId: tab.id },
      func: readPublicCurrencyStash,
      args: [account, league],
    });
    const out = res && res.result;
    if (!out || out.error) throw new Error((out && out.error) || "No result");
    const text = JSON.stringify(out);
    await navigator.clipboard.writeText(text);
    const n = out.items.length;
    status(
      `Copied ${n} currency stack(s) from ${out.tabs.length} public tab(s).\n` +
      (out.truncated ? `Only the first ${out.fetched_ids} listings could be read (trade site limit).\n` : "") +
      `Now click "Import from Trade Site" in the app.`, "ok");
  } catch (e) {
    status("Failed: " + (e && e.message ? e.message : e), "err");
  } finally {
    $("go").disabled = false;
  }
});

// Runs INSIDE the pathofexile.com page. Must be self-contained.
async function readPublicCurrencyStash(account, league) {
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const base = "https://www.pathofexile.com/api/trade2";
  let minGapMs = 1500;
  let last = 0;

  // Honour GGG's X-Rate-Limit-* headers and Retry-After.
  async function call(url, opts) {
    for (let attempt = 0; attempt < 4; attempt++) {
      const wait = last + minGapMs - Date.now();
      if (wait > 0) await sleep(wait);
      last = Date.now();
      const r = await fetch(url, Object.assign({ credentials: "include" }, opts || {}));
      const rules = (r.headers.get("X-Rate-Limit-Rules") || "").split(",").map((s) => s.trim()).filter(Boolean);
      for (const rule of rules) {
        const lim = (r.headers.get(`X-Rate-Limit-${rule}`) || "").split(",");
        const st = (r.headers.get(`X-Rate-Limit-${rule}-State`) || "").split(",");
        lim.forEach((l, i) => {
          const [max, period] = l.split(":").map(Number);
          const [hits, , restricted] = (st[i] || "").split(":").map(Number);
          if (restricted > 0) minGapMs = Math.max(minGapMs, restricted * 1000);
          else if (max && period && hits >= max - 1) minGapMs = Math.max(minGapMs, (period * 1000) / Math.max(1, max - 1));
        });
      }
      if (r.status === 429) {
        const ra = Number(r.headers.get("Retry-After") || 60);
        if (ra > 120) throw new Error(`Rate limited by the trade site for ${ra}s. Try again later.`);
        await sleep(ra * 1000 + 500);
        continue;
      }
      if (r.status === 401 || r.status === 403) throw new Error("Not logged in on pathofexile.com (or access refused). Log in and try again.");
      if (!r.ok) {
        let msg = `HTTP ${r.status}`;
        try { const j = await r.json(); if (j && j.error && j.error.message) msg += ": " + j.error.message; } catch (e) { /* ignore */ }
        throw new Error(msg);
      }
      return r.json();
    }
    throw new Error("Rate limited repeatedly. Try again in a minute.");
  }

  try {
    const query = {
      query: {
        status: { option: "any" },
        stats: [{ type: "and", filters: [] }],
        filters: {
          type_filters: { filters: { category: { option: "currency" } } },
          trade_filters: { filters: { account: { input: account } } },
        },
      },
      sort: { indexed: "desc" },
    };
    const search = await call(`${base}/search/poe2/${encodeURIComponent(league)}`, {
      method: "POST",
      headers: { "Content-Type": "application/json", "Accept": "application/json" },
      body: JSON.stringify(query),
    });
    const ids = (search.result || []).slice(0, 200);
    const items = [];
    const tabs = new Set();
    for (let i = 0; i < ids.length; i += 10) {
      const chunk = ids.slice(i, i + 10).join(",");
      const data = await call(`${base}/fetch/${chunk}?query=${encodeURIComponent(search.id)}`);
      for (const r of data.result || []) {
        if (!r || !r.item) continue;
        const st = (r.listing && r.listing.stash) || {};
        if (st.name) tabs.add(st.name);
        items.push({
          typeLine: r.item.typeLine || r.item.baseType || r.item.name || "",
          baseType: r.item.baseType || "",
          stackSize: r.item.stackSize || 1,
          maxStackSize: r.item.maxStackSize || null,
          icon: r.item.icon || "",
          stash: st.name || "",
          x: st.x, y: st.y,
          price: (r.listing && r.listing.price) || null,
        });
      }
    }
    return {
      format: "poe2-arb-stash/1",
      source: "trade-site",
      account, league,
      fetched_at: Math.floor(Date.now() / 1000),
      total: search.total || ids.length,
      fetched_ids: ids.length,
      truncated: (search.total || 0) > ids.length,
      tabs: Array.from(tabs),
      items,
    };
  } catch (e) {
    return { error: (e && e.message) || String(e) };
  }
}
