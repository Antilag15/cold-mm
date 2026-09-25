/* Moderation console: overview, cases, deals, users, payouts, wallets,
   settings, audit log and the database browser.

   Every control is a data-* hook handled by the delegated listeners at the
   bottom - no inline handlers - so the page runs under the strict CSP.
   Views are addressed by the URL hash (#deals, #deal=CODE, #user=12) so the
   back button and reloads land where the moderator was. */
const ME = window.ME || {};
const $ = id => document.getElementById(id);
const S = {
  tab: "overview", overview: null, gas: null, addresses: [], audit: [], wallet: null,
  jobState: "", dbPage: 1, dbPages: 1, settings: null, lastTab: "overview", loadedAt: 0,
};
const TABS = ["overview", "cases", "deals", "users", "payouts", "wallets", "settings", "audit", "data"];

/* A loader that fails shows a toast; it never leaves the page half-drawn. */
function run(job) {
  return Promise.resolve().then(job).catch(err => toast(err.message || "That did not load.", "error"));
}

const dealApi = code => `/api/admin/deals/${encodeURIComponent(code)}`;
const emptyRow = (cols, text) => `<tr><td colspan="${cols}" class="muted cell-pad">${text}</td></tr>`;
const loadingRow = cols => `<tr><td colspan="${cols}" class="cell-pad"><div class="skel line" style="width:40%"></div></td></tr>`;

function debounce(fn, ms = 300) {
  let t;
  return (...args) => { clearTimeout(t); t = setTimeout(() => fn(...args), ms); };
}

function assetOf(id) {
  return ASSETS[id] || { id, symbol: String(id || "").split("-")[0], label: id };
}

function coinCell(id) {
  const a = assetOf(id);
  return `<span class="row" style="gap:8px;flex-wrap:nowrap">${coinIcon(a, "sm")}<span><b>${esc(a.symbol)}</b>${a.kind === "token" ? `<small class="muted"> ${esc(a.network_name || "")}</small>` : ""}</span></span>`;
}

function netIcon(network) {
  const id = NETWORK_SYMBOL[network];
  return id ? `<svg class="coin sm" aria-hidden="true"><use href="#${id}"></use></svg>` : "";
}

function dealLink(code) {
  return `<button class="link-btn" type="button" data-open-deal="${esc(code)}"><code class="chip">${esc(code)}</code></button>`;
}

function userLink(u, fallback = "—") {
  if (!u) return `<span class="muted">${fallback}</span>`;
  const name = typeof u === "string" ? u : u.username;
  const id = typeof u === "string" ? "" : u.id;
  return id ? `<button class="link-btn mention" type="button" data-open-user="${esc(id)}">@${esc(name)}</button>`
            : `<span class="mention">@${esc(name)}</span>`;
}

function explorerLink(url, label = "explorer") {
  return url ? `<a class="small" href="${esc(url)}" target="_blank" rel="noopener">${esc(label)} ${icon("external", "sm")}</a>` : "";
}

function txLinkShort(url, txid) {
  if (!txid) return "—";
  return url ? `<a class="mono small" href="${esc(url)}" target="_blank" rel="noopener">${esc(shortAddr(txid, 6))} ${icon("external", "sm")}</a>`
             : `<span class="mono small">${esc(shortAddr(txid, 6))}</span>`;
}

function stamp() {
  S.loadedAt = Date.now() / 1000;
  $("updated").dataset.at = S.loadedAt;
  tickUpdated();
}

function tickUpdated() {
  const at = Number($("updated").dataset.at || 0);
  $("updated").textContent = at ? `Updated ${fmtAgo(at)}` : "";
}

/* ================================================================ routing == */
function route() {
  const hash = decodeURIComponent(location.hash.replace(/^#/, ""));
  const legacy = new URLSearchParams(location.search).get("deal");
  if (legacy && !hash) { history.replaceState(null, "", `/admin#deal=${encodeURIComponent(legacy)}`); return route(); }
  if (hash.startsWith("deal=")) return showDetail(() => loadCase(hash.slice(5)));
  if (hash.startsWith("user=")) return showDetail(() => loadUser(hash.slice(5)));
  showTab(TABS.includes(hash) ? hash : "overview");
}

function go(hash) {
  S.navigated = true;
  if (location.hash === "#" + hash) route();
  else location.hash = hash;
}

function showTab(name) {
  S.tab = name;
  S.lastTab = name;
  document.querySelectorAll("#tabs [data-tab]").forEach(t => {
    const on = t.dataset.tab === name;
    t.classList.toggle("on", on);
    t.setAttribute("aria-selected", String(on));
    t.tabIndex = on ? 0 : -1;
  });
  document.querySelectorAll("[data-panel]").forEach(p => { p.hidden = p.dataset.panel !== name; });
  $("detail").hidden = true;
  $("tabs").hidden = false;
  run(LOADERS[name]);
}

function showDetail(loader) {
  document.querySelectorAll("[data-panel]").forEach(p => { p.hidden = true; });
  document.querySelectorAll("#tabs [data-tab]").forEach(t => t.classList.remove("on"));
  const view = $("detail");
  view.hidden = false;
  view.innerHTML = `<div class="skel" style="height:40px;width:40%"></div><div class="skel" style="height:260px;margin-top:14px"></div>`;
  window.scrollTo({ top: 0 });
  run(loader);
}

const LOADERS = {
  overview: loadOverview, cases: loadCases, deals: loadDeals, users: loadUsers,
  payouts: loadJobs, wallets: loadWallets, settings: loadSettings, audit: loadAudit, data: () => loadTable(1),
};

/* ============================================================== overview == */
async function loadOverview(fresh = false) {
  const o = await api("/api/admin/overview" + (fresh ? "?fresh=1" : ""));
  S.overview = o;
  stamp();
  setCount("cases", o.counts.disputes + o.counts.cancel_requests);
  setCount("payouts", o.attention.length);
  const c = o.counts;
  const tile = (label, ico, value, sub, tone = "") => `<div class="card stat${tone ? " " + tone : ""}">
      <div class="k">${icon(ico, "sm")} ${esc(label)}</div><div class="v">${value}</div><div class="d">${sub}</div></div>`;
  $("kpis").innerHTML = [
    tile("Active deals", "activity", c.active.toLocaleString(), `${c.holding} holding funds · ${c.awaiting_payment + c.confirming} awaiting payment`),
    tile("Open disputes", "flag", c.disputes.toLocaleString(),
      c.cancel_requests ? `⚠️ plus ${c.cancel_requests} refund request${c.cancel_requests === 1 ? "" : "s"}`
        : c.disputes ? "⚠️ funds frozen until decided" : "✅ nothing waiting",
      c.disputes ? "alerting" : ""),
    tile("Volume released", "coins", compactMoney(o.volume_usd), `${plural(c.completed, "deal")}${c.success_rate !== null ? ` · ${c.success_rate}% success` : ""}`),
    tile("Held in escrow", "lock", compactMoney(o.held_usd), plural(o.coins.reduce((n, x) => n + x.held_deals, 0), "deal") + " right now"),
  ].join("");
  renderAttention(o);
  renderChart(o.series);
  renderPipeline(o);
  renderCoins(o.coins);
  renderHealth(o);
  if (S.gas) renderGas(S.gas);
}

function plural(n, word) {
  return `${Number(n).toLocaleString()} ${word}${n === 1 ? "" : "s"}`;
}

function compactMoney(value) {
  const n = Number(value || 0);
  if (n >= 1e6) return "$" + (n / 1e6).toFixed(n >= 1e7 ? 1 : 2).replace(/\.0+$/, "") + "M";
  if (n >= 1e4) return "$" + (n / 1e3).toFixed(1).replace(/\.0$/, "") + "K";
  return money(n);
}

/* Tab badges after an action, without redrawing the overview. */
function refreshCounts() {
  api("/api/admin/overview?fresh=1").then(o => {
    setCount("cases", o.counts.disputes + o.counts.cancel_requests);
    setCount("payouts", o.attention.length);
  }).catch(() => null);
}

function setCount(name, n) {
  const el = document.querySelector(`[data-count="${name}"]`);
  if (!el) return;
  el.textContent = n;
  el.hidden = !n;
}

function renderAttention(o) {
  const items = [];
  if (!o.worker.alive) {
    items.push(["bad", "❌", "The watcher is not running", "Payments are not being detected and payouts are not sent. Start it with <code>python -m app.worker</code> (or enable RUN_WORKER_IN_PROCESS)." + (o.worker.at ? ` Last seen ${fmtAgo(o.worker.at)}.` : ""), ""]);
  }
  Object.entries(o.health || {}).forEach(([id, h]) => {
    if (h.blocked) items.push(["bad", "❌", `${assetOf(id).label || id} is blocked for new deals`, esc((h.problems || []).join("; ")), ""]);
    else if (!h.ok) items.push(["warn", "⚠️", `${assetOf(id).label || id}: chain check has warnings`, esc((h.problems || []).join("; ")), ""]);
  });
  if (o.counts.disputes) items.push(["warn", "⚠️", `${o.counts.disputes} dispute${o.counts.disputes === 1 ? "" : "s"} waiting for a moderator`, "Funds are frozen until someone decides.", `<button class="btn btn-sm" type="button" data-go="cases">Open cases ${icon("arrow-right", "sm")}</button>`]);
  o.attention.forEach(j => items.push([j.state === "failed" ? "bad" : "warn", j.state === "failed" ? "❌" : "⚠️",
    `Payout #${j.id} (${j.kind}) on ${esc(j.code)} ${j.state === "failed" ? "failed" : j.state === "attention" ? "needs attention" : "is retrying"}`,
    esc(j.last_error || ""), `<button class="btn btn-sm" type="button" data-open-deal="${esc(j.code)}">Open ${icon("arrow-right", "sm")}</button>`]));
  (S.gas || []).filter(g => g.low).forEach(g => items.push(["warn", "⛽", `${esc(g.name)} gas wallet is low`, `${esc(g.balance)} ${esc(g.symbol)} left (minimum ${esc(g.minimum)}). Token payouts on ${esc(g.name)} will wait until it is topped up.`, ""]));
  $("attention").innerHTML = items.length
    ? items.map(([tone, emoji, title, body, action]) => `<div class="alert ${tone}"><span class="emoji" aria-hidden="true">${emoji}</span>
        <div style="flex:1"><b>${title}</b>${body ? `<div class="small">${body}</div>` : ""}</div>${action}</div>`).join("")
    : `<div class="alert ok"><span class="emoji" aria-hidden="true">✅</span><div><b>Nothing needs you right now.</b> <span class="small">No disputes, stuck payouts or chain problems.</span></div></div>`;
}

/* A single-series column chart: one hue, thin columns with a 4px rounded
   cap, recessive hairline grid, peak labelled, hover/focus tooltip per day. */
function renderChart(series) {
  const box = $("chart");
  const W = Math.max(box.clientWidth || 600, 280);
  const H = 220;
  const pad = { l: 48, r: 8, t: 18, b: 26 };
  const values = series.map(d => d.released_usd);
  const max = Math.max(...values, 0);
  const top = niceMax(max);
  const plotW = W - pad.l - pad.r;
  const plotH = H - pad.t - pad.b;
  const band = plotW / series.length;
  const barW = Math.max(Math.min(24, band - 2), 2);
  const y = v => pad.t + plotH - (top ? v / top * plotH : 0);
  const ticks = [0, top / 2, top];
  const peak = values.indexOf(max);
  const grid = ticks.map(t => `<line class="grid-line" x1="${pad.l}" x2="${W - pad.r}" y1="${y(t)}" y2="${y(t)}"/>
      <text x="${pad.l - 8}" y="${y(t) + 4}" text-anchor="end">${esc(axisMoney(t))}</text>`).join("");
  const bars = series.map((d, i) => {
    const x = pad.l + i * band + (band - barW) / 2;
    const h = Math.max(y(0) - y(d.released_usd), d.released_usd > 0 ? 2 : 0);
    const r = Math.min(4, barW / 2, h);
    const capY = y(0) - h;
    const path = h ? `M${x},${y(0)} V${capY + r} Q${x},${capY} ${x + r},${capY} H${x + barW - r} Q${x + barW},${capY} ${x + barW},${capY + r} V${y(0)} Z` : "";
    return `<g class="col" tabindex="0" data-i="${i}" role="img" aria-label="${esc(fmtDay(d.day))}: ${esc(money(d.released_usd))} released in ${d.released} deals">
        <rect class="hit" x="${pad.l + i * band}" y="${pad.t}" width="${band}" height="${plotH}"/>
        ${path ? `<path class="bar" d="${path}"/>` : ""}</g>`;
  }).join("");
  const labelEvery = Math.ceil(series.length / Math.max(Math.floor(plotW / 70), 1));
  const last = series.length - 1;
  const xLabels = series.map((d, i) => (i === last || (i % labelEvery === 0 && last - i >= labelEvery * 0.75))
    ? `<text x="${pad.l + i * band + band / 2}" y="${H - 8}" text-anchor="middle">${esc(fmtDay(d.day, true))}</text>` : "").join("");
  const peakLabel = max > 0 ? `<text class="peak" x="${pad.l + peak * band + band / 2}" y="${y(max) - 6}" text-anchor="middle">${esc(axisMoney(max))}</text>` : "";
  box.innerHTML = `<svg class="chart" viewBox="0 0 ${W} ${H}" width="${W}" height="${H}" aria-labelledby="chartTitle chartSub">
      ${grid}<line class="axis" x1="${pad.l}" x2="${W - pad.r}" y1="${y(0)}" y2="${y(0)}"/>${bars}${peakLabel}${xLabels}</svg>
    ${max === 0 ? `<p class="viz-empty small muted">No deals released in the last 30 days.</p>` : ""}
    <div class="viz-tip" role="status" hidden></div>`;
  const tip = box.querySelector(".viz-tip");
  const show = g => {
    const d = series[Number(g.dataset.i)];
    box.querySelectorAll(".col.on").forEach(c => c.classList.remove("on"));
    g.classList.add("on");
    tip.replaceChildren();
    const strong = document.createElement("b");
    strong.textContent = money(d.released_usd);
    const line1 = document.createElement("div");
    line1.className = "small";
    line1.textContent = `${d.released} released · ${d.opened} opened`;
    const line2 = document.createElement("div");
    line2.className = "tiny muted";
    line2.textContent = fmtDay(d.day);
    tip.append(strong, line1, line2);
    tip.hidden = false;
    const rect = g.querySelector(".hit").getBBox();
    const scale = box.querySelector("svg").getBoundingClientRect().width / W;
    const left = (rect.x + rect.width / 2) * scale;
    tip.style.left = Math.min(Math.max(left, 70), box.clientWidth - 70) + "px";
  };
  const hide = () => { tip.hidden = true; box.querySelectorAll(".col.on").forEach(c => c.classList.remove("on")); };
  box.querySelectorAll(".col").forEach(g => {
    g.addEventListener("pointerenter", () => show(g));
    g.addEventListener("focus", () => show(g));
    g.addEventListener("blur", hide);
  });
  box.querySelector("svg").addEventListener("pointerleave", hide);
  $("chartTable").innerHTML = `<table class="list"><thead><tr><th>Day (UTC)</th><th class="num">Opened</th><th class="num">Released</th><th class="num">Released USD</th></tr></thead>
    <tbody>${series.slice().reverse().map(d => `<tr><td>${esc(fmtDay(d.day))}</td><td class="num">${d.opened}</td><td class="num">${d.released}</td><td class="num">${esc(money(d.released_usd))}</td></tr>`).join("")}</tbody></table>`;
}

function niceMax(v) {
  if (v <= 0) return 100;
  const p = Math.pow(10, Math.floor(Math.log10(v)));
  const n = v / p;
  const step = n <= 1 ? 1 : n <= 2 ? 2 : n <= 5 ? 5 : 10;
  return step * p;
}

function axisMoney(v) {
  if (v >= 1e6) return "$" + (v / 1e6).toFixed(1).replace(/\.0$/, "") + "M";
  if (v >= 1e3) return "$" + (v / 1e3).toFixed(1).replace(/\.0$/, "") + "K";
  return "$" + Math.round(v).toLocaleString();
}

function fmtDay(ts, short = false) {
  const d = new Date(ts * 1000);
  return d.toLocaleDateString([], short ? { month: "short", day: "numeric", timeZone: "UTC" }
                                        : { weekday: "short", month: "short", day: "numeric", timeZone: "UTC" });
}

function renderPipeline(o) {
  const c = o.counts;
  const rows = [
    ["Setting up", c.setup, "roles, terms, amount"],
    ["Awaiting payment", c.awaiting_payment, "invoice issued"],
    ["Confirming", c.confirming, "payment seen"],
    ["Holding funds", c.holding - c.cancel_requests, "funded, releasing or paying"],
    ["Refund requested", c.cancel_requests, "waiting for the other trader"],
    ["Disputed", c.disputes, "frozen for a moderator"],
  ];
  const max = Math.max(...rows.map(r => r[1]), 1);
  $("pipeline").innerHTML = `<div class="hbars" role="list">${rows.map(([label, n, hint]) => `
      <div class="hbar" role="listitem" title="${esc(hint)}"><span class="lbl">${esc(label)}</span>
        <span class="track"><i style="width:${n ? Math.max(n / max * 100, 3) : 0}%"></i></span><b class="val">${n}</b></div>`).join("")}</div>
    <div class="kv-grid" style="margin-top:14px">
      <div class="kv"><span>Released</span><b>${c.completed.toLocaleString()}</b></div>
      <div class="kv"><span>Refunded</span><b>${c.refunded.toLocaleString()}</b></div>
      <div class="kv"><span>Cancelled</span><b>${c.cancelled.toLocaleString()}</b></div>
      <div class="kv"><span>Expired</span><b>${c.expired.toLocaleString()}</b></div>
      <div class="kv"><span>Traders</span><b>${o.users.total.toLocaleString()}</b></div>
      <div class="kv"><span>New this week</span><b>${o.users.new_7d.toLocaleString()}</b></div>
      <div class="kv"><span>Active today</span><b>${o.users.active_24h.toLocaleString()}</b></div>
      <div class="kv"><span>Suspended</span><b>${o.users.banned.toLocaleString()}</b></div>
    </div>`;
}

function renderCoins(coins) {
  if (!coins.length) {
    $("coins").innerHTML = `<p class="muted small" style="padding:4px 0">No coin has been used in a released or funded deal yet.</p>`;
    return;
  }
  const max = Math.max(...coins.map(x => Number(x.volume_usd)), 1);
  $("coins").innerHTML = `<table class="list"><thead><tr><th>Coin</th><th class="num">Released</th><th>Volume</th><th class="num">Escrow fees</th><th class="num">Token network fees</th><th class="num">Held now</th></tr></thead>
    <tbody>${coins.map(x => `<tr>
      <td>${coinCell(x.asset)}</td>
      <td class="num">${x.deals}</td>
      <td style="min-width:220px"><div class="meter-row"><span class="meter"><i style="width:${Number(x.volume_usd) ? Math.max(Number(x.volume_usd) / max * 100, 2) : 0}%"></i></span>
        <span class="mono small">${esc(money(x.volume_usd))}</span></div><div class="tiny muted mono">${esc(x.volume)} ${esc(x.symbol)}</div></td>
      <td class="num">${Number(x.fee) ? `${esc(x.fee)} <small class="muted">${esc(x.symbol)}</small>` : '<span class="muted">—</span>'}</td>
      <td class="num">${x.kind === "token" ? (Number(x.network_fee) ? `${esc(x.network_fee)} <small class="muted">${esc(x.symbol)}</small>` : '<span class="muted">—</span>') : '<span class="muted" title="Native coins pay the chain fee from the payout">n/a</span>'}</td>
      <td class="num">${Number(x.held) ? `${esc(x.held)} <small class="muted">${esc(x.symbol)}</small><div class="tiny muted">${esc(money(x.held_usd))} · ${x.held_deals} deal${x.held_deals === 1 ? "" : "s"}</div>` : '<span class="muted">—</span>'}</td>
    </tr>`).join("")}</tbody></table>`;
}

function renderHealth(o) {
  const w = o.worker;
  const rows = [
    ["Watcher", w.alive ? `<span class="badge green">running</span>` : `<span class="badge red">offline</span>`,
     w.at ? `heartbeat ${fmtAgo(w.at)}${w.leader ? " · active watcher" : ""}` : "no heartbeat yet"],
    ["Network", `<span class="badge ${o.network === "mainnet" ? "green" : "amber"}">${esc(o.network)}</span>`, o.mock ? "⚠️ mock chains — nothing real moves" : "real chains"],
  ];
  const assets = Object.values(ASSETS);
  const health = o.health || {};
  const calls = o.api_calls || [];
  $("health").innerHTML = rows.map(([k, v, note]) => `<div class="kv"><span>${k}</span><span class="row" style="gap:8px">${v}<span class="tiny muted">${esc(note)}</span></span></div>`).join("")
    + `<div class="coin-health">${assets.map(a => {
        const h = health[a.id];
        const [tone, text] = !h ? ["", "not checked yet"] : h.blocked ? ["red", "blocked"] : h.ok ? ["green", "ok"] : ["amber", "warnings"];
        return `<div class="row" style="gap:8px;flex-wrap:nowrap" title="${esc(h && h.problems ? h.problems.join("; ") : "")}">${coinIcon(a, "sm")}<span class="small" style="flex:1">${esc(a.label)}</span><span class="badge ${tone}">${text}</span></div>`;
      }).join("")}</div>
    <div class="api-calls"><div class="small" style="margin-bottom:6px"><b>API requests</b> <span class="tiny muted">what watching payments costs against your providers' quotas</span></div>
      ${calls.length ? `<table class="list compact"><thead><tr><th>Provider</th><th class="num">Last hour</th><th class="num">Since start</th></tr></thead><tbody>
        ${calls.map(c => `<tr><td class="small">${esc(clientLabel(c.client))}</td><td class="num">${c.hour.toLocaleString()}</td><td class="num">${c.total.toLocaleString()}</td></tr>`).join("")}</tbody></table>`
        : '<p class="tiny muted">No outbound requests yet.</p>'}</div>`;
}

const CLIENT_LABELS = { prices: "Price feeds (CoinGecko, Coinbase, Kraken)", "ltc.esplora": "Litecoin — litecoinspace.org",
  "ltc.blockcypher": "Litecoin — BlockCypher", "ltc.blockchair": "Litecoin — Blockchair", "rpc.ethereum": "Ethereum RPC",
  "rpc.polygon": "Polygon RPC", "rpc.bsc": "BNB Smart Chain RPC", "rpc.solana": "Solana RPC", mail: "Email" };

function clientLabel(name) {
  return CLIENT_LABELS[name] || name;
}

async function loadGas(button) {
  const data = await busy(button, () => api("/api/admin/gas"), "Checking…");
  if (!data) return;
  S.gas = data.wallets;
  renderGas(S.gas);
  if (S.overview) renderAttention(S.overview);
}

function renderGas(list) {
  $("gas").innerHTML = list.length ? `<div class="stack">${list.map(g => `
    <div class="gas-row">
      <div class="row" style="gap:8px;flex-wrap:nowrap">${netIcon(g.network)}
        <b>${esc(g.name)}</b>${!g.used_by_tokens ? '<span class="badge plain">no token payouts</span>' : g.error ? '<span class="badge amber">unreachable</span>' : g.low ? '<span class="badge amber">low</span>' : '<span class="badge green">ok</span>'}</div>
      <div class="mono" style="font-size:15px">${g.balance !== null ? `${esc(g.balance)} ${esc(g.symbol)}` : "—"} <span class="tiny muted">min ${esc(g.minimum)}</span></div>
      ${g.address ? `<div class="row small" style="gap:6px"><code class="chip">${esc(shortAddr(g.address, 8))}</code>
        <button class="btn btn-ghost btn-sm" type="button" data-copy="${esc(g.address)}" data-copy-label="Gas wallet address copied" aria-label="Copy ${esc(g.name)} gas wallet address">${icon("copy", "sm")}</button>${explorerLink(g.explorer)}</div>` : ""}
      ${g.error ? `<div class="tiny warn-text">${esc(g.error)}</div>` : ""}
    </div>`).join("")}</div>
    <p class="tiny muted" style="margin-top:10px">Top up by sending the native coin to the address shown. The flat token network fee on each payout flows back to your fee address to cover it.</p>`
    : `<p class="small muted">No EVM coin is enabled, so there is no gas wallet.</p>`;
}

/* ================================================================= cases == */
async function loadCases() {
  $("caseList").innerHTML = `<div class="skel" style="height:110px"></div><div class="skel" style="height:110px"></div>`;
  const { disputes } = await api("/api/admin/disputes");
  stamp();
  setCount("cases", disputes.length);
  $("caseList").innerHTML = disputes.length ? disputes.map(d => `
    <article class="card case-card">
      <div class="row between" style="align-items:flex-start">
        <div class="stack-tight" style="min-width:0;flex:1">
          <div class="row" style="gap:8px">${dealLink(d.code)} ${statusBadge(d.status)} ${d.late ? '<span class="badge red">late payment</span>' : ""}
            <span class="small muted">⏳ waiting ${esc(fmtAgo(Date.now() / 1000 - d.opened_ago).replace(" ago", ""))}</span></div>
          <div class="row" style="gap:10px">${coinCell(d.asset)}<b class="mono">${money(d.amount_usd)}</b>
            ${d.held ? `<span class="small muted">🔒 ${esc(d.held)} ${esc(d.symbol)} held</span>` : ""}
            ${d.evidence ? `<span class="small muted">📎 ${d.evidence} file${d.evidence === 1 ? "" : "s"}</span>` : ""}
            ${d.notes ? `<span class="small muted">📝 ${d.notes} note${d.notes === 1 ? "" : "s"}</span>` : ""}</div>
          <div class="small">Buyer ${userLink(d.sender)} · Seller ${userLink(d.receiver)}</div>
          ${d.reason ? `<blockquote class="reason">${esc(d.reason)}</blockquote>` : ""}
        </div>
        <button class="btn btn-primary" type="button" data-open-deal="${esc(d.code)}">Open case ${icon("arrow-right")}</button>
      </div>
    </article>`).join("")
    : `<div class="card empty"><div class="ico">${icon("check-circle")}</div><h3>No open cases</h3><p class="muted">Nothing is waiting for a moderator right now. ✅</p></div>`;
}

/* ================================================================= deals == */
function initDealFilters() {
  $("dealStatus").innerHTML = `<option value="">All statuses</option>` +
    Object.entries(STATUS).map(([k, [label]]) => `<option value="${k}">${esc(label)}</option>`).join("");
  $("dealAsset").innerHTML = `<option value="">All coins</option>` +
    Object.values(ASSETS).map(a => `<option value="${esc(a.id)}">${esc(a.label)}</option>`).join("");
}

async function loadDeals() {
  $("dealRows").innerHTML = loadingRow(8);
  const params = new URLSearchParams();
  if ($("dealSearch").value.trim()) params.set("q", $("dealSearch").value.trim());
  if ($("dealStatus").value) params.set("status", $("dealStatus").value);
  if ($("dealAsset").value) params.set("asset", $("dealAsset").value);
  if ($("dealArchived").checked) params.set("archived", "1");
  const { deals } = await api("/api/admin/deals?" + params);
  stamp();
  $("dealRows").innerHTML = deals.length ? deals.map(d => `
    <tr class="${d.archived ? "dim-row" : ""}">
      <td>${dealLink(d.code)}${d.archived ? ' <span class="badge plain">archived</span>' : ""}</td>
      <td>${coinCell(d.asset)}</td>
      <td>${d.sender ? `<span class="mention">@${esc(d.sender)}</span>` : '<span class="muted">—</span>'}</td>
      <td>${d.receiver ? `<span class="mention">@${esc(d.receiver)}</span>` : '<span class="muted">—</span>'}</td>
      <td class="num">${d.amount_usd ? money(d.amount_usd) : "—"}${d.amount ? `<div class="tiny muted">${esc(d.amount)} ${esc(d.symbol)}</div>` : ""}</td>
      <td class="num">${d.received ? `${esc(d.received)} <small class="muted">${esc(d.symbol)}</small>` : '<span class="muted">—</span>'}</td>
      <td>${statusBadge(d.status)}</td>
      <td class="small muted" title="${esc(new Date(d.updated_at * 1000).toLocaleString())}">${esc(fmtAgo(d.updated_at))}</td>
    </tr>`).join("") : emptyRow(8, "No deals match.");
}

/* ================================================================= users == */
async function loadUsers() {
  $("userRows").innerHTML = loadingRow(9);
  const q = $("userSearch").value.trim();
  const { users } = await api("/api/admin/users" + (q ? "?q=" + encodeURIComponent(q) : ""));
  stamp();
  $("userRows").innerHTML = users.length ? users.map(u => `
    <tr>
      <td>${userLink(u)}${u.is_admin ? ' <span class="badge blue">staff</span>' : ""}</td>
      <td class="small muted">${esc(u.email)}</td>
      <td class="num">${u.deals_done}</td>
      <td class="num">${money(u.volume_usd)}</td>
      <td>${u.rating ? `${u.rating}★` : '<span class="muted">—</span>'}</td>
      <td class="num">${u.open_deals}</td>
      <td class="small muted">${esc(fmtDate(u.joined))}</td>
      <td class="small muted">${esc(fmtAgo(u.last_seen))}</td>
      <td>${u.banned ? `<span class="badge red" title="${esc(u.banned_reason || "")}">suspended</span>` : '<span class="badge green">active</span>'}</td>
    </tr>`).join("") : emptyRow(9, "No users match.");
}

/* =============================================================== payouts == */
const JOB_TONE = { queued: "blue", running: "cyan pulse", done: "green", attention: "amber", failed: "red" };
const JOB_LABEL = { queued: "Queued", running: "Running", done: "Done", attention: "Needs attention", failed: "Failed" };

async function loadJobs() {
  $("jobRows").innerHTML = loadingRow(9);
  const { jobs } = await api("/api/admin/payouts" + (S.jobState ? "?state=" + S.jobState : ""));
  stamp();
  if (!S.jobState) setCount("payouts", jobs.filter(j => j.state === "attention" || j.state === "failed").length);
  $("jobRows").innerHTML = jobs.length ? jobs.map(j => `
    <tr>
      <td class="num">${j.id}</td>
      <td>${dealLink(j.code)}</td>
      <td class="small">${esc(j.kind)}</td>
      <td>${coinCell(j.asset)}</td>
      <td><span class="badge ${JOB_TONE[j.state] || ""}">${esc(JOB_LABEL[j.state] || j.state)}</span>
        ${j.last_error ? `<div class="tiny muted clamp" title="${esc(j.last_error)}">${esc(j.last_error)}</div>` : ""}</td>
      <td>${(j.txs || []).length ? j.txs.map(t => `<div class="tiny">${esc(t.purpose)} · ${esc(t.status)} · ${txLinkShort(t.url, t.txid)}</div>`).join("") : '<span class="muted small">none yet</span>'}</td>
      <td class="num">${j.attempts}</td>
      <td class="small muted">${esc(fmtAgo(j.updated_at))}</td>
      <td>${j.state === "attention" || j.state === "failed" ? `<button class="btn btn-sm" type="button" data-retry="${j.id}">${icon("refresh", "sm")} Retry</button>` : ""}</td>
    </tr>`).join("") : emptyRow(9, S.jobState ? "No payouts in this state." : "No payouts yet.");
}

async function retryJob(id, button) {
  const ok = await confirmDialog({ title: `Retry payout #${id}?`, emoji: "🔁", ok: "Retry now",
    body: "The payout continues from its last recorded step. Transactions already broadcast are checked, never sent twice." });
  if (!ok) return;
  const done = await busy(button, () => api(`/api/admin/payouts/${id}/retry`, { body: {} }), "Retrying…");
  if (done) { toast(`Payout #${id} queued again`, "ok"); refreshCounts(); run(loadJobs); }
}

/* =============================================================== wallets == */
async function loadWallets() {
  const [w, a] = await Promise.all([api("/api/admin/wallet"), api("/api/admin/wallet/addresses")]);
  S.wallet = w;
  S.addresses = a.addresses;
  stamp();
  const NAMES = { litecoin: "Litecoin", evm: "EVM chains", solana: "Solana" };
  $("families").innerHTML = w.families.map(f => `
    <section class="card">
      <div class="card-head between"><h3>${esc(NAMES[f.family] || f.family)}</h3>
        ${f.configured ? '<span class="badge green">wallet set</span>' : '<span class="badge red">no wallet</span>'}</div>
      <div class="stack-tight">${f.assets.map(x => `<div class="row" style="gap:8px;flex-wrap:nowrap">${coinIcon(assetOf(x.id), "sm")}<span class="small" style="flex:1">${esc(x.label)}</span>
        ${x.enabled ? '<span class="badge green">on</span>' : `<span class="badge plain" title="${esc(x.reason || "")}">off</span>`}</div>`).join("")}</div>
      <div class="kv" style="margin-top:12px"><span>Fee address</span>${f.fee_address
        ? `<span class="row" style="gap:4px"><code class="chip">${esc(shortAddr(f.fee_address, 6))}</code><button class="btn btn-ghost btn-sm" type="button" data-copy="${esc(f.fee_address)}" aria-label="Copy fee address">${icon("copy", "sm")}</button></span>`
        : '<span class="small muted" title="Set FEE_ADDRESS_… in .env">not set — no fees charged</span>'}</div>
      ${f.family === "litecoin" && w.xpub ? `<div class="kv"><span>Derivation</span><code class="small">${esc(w.path)}/0/n</code></div>
        <div class="kv"><span>Providers</span><span class="small">${esc(w.provider)}</span></div>
        <details class="small" style="margin-top:8px"><summary>Account xpub (watch-only)</summary><div class="copy-field" style="margin-top:6px"><code class="small">${esc(w.xpub)}</code>
          <button class="btn btn-ghost btn-sm" type="button" data-copy="${esc(w.xpub)}" aria-label="Copy xpub">${icon("copy", "sm")}</button></div></details>` : ""}
    </section>`).join("");
  $("keyNotice").innerHTML = w.keys_exposed
    ? `<div class="alert bad"><span class="emoji" aria-hidden="true">⚠️</span><div><b>Private key export is ON.</b> Anyone with this session can take every deal's coins. Each reveal is audited with your name and IP. Turn it off with <code>WALLET_EXPOSE_KEYS=false</code> when you are done.</div></div>`
    : `<div class="alert info">${icon("lock")}<div><b>Private key export is off.</b> Addresses are shown, keys are not. For a one-off key use <code>tools/wallet_tool.py key &lt;DEAL&gt; --private</code> on the server — it never puts a key in a browser.</div></div>`;
  renderAddresses();
}

function renderAddresses() {
  const term = $("addrSearch").value.trim().toLowerCase();
  const family = $("addrFamily").value;
  const rows = S.addresses.filter(a => (!family || a.family === family) && (!term
    || (a.address || "").toLowerCase().includes(term) || (a.code || "").toLowerCase().includes(term)
    || String(a.index) === term));
  const exposed = S.wallet && S.wallet.keys_exposed;
  $("addrRows").innerHTML = rows.length ? rows.slice(0, 500).map(a => `
    <tr class="${a.archived ? "dim-row" : ""}">
      <td>${coinCell(a.asset)}</td>
      <td class="num">${a.index}</td>
      <td><span class="row" style="gap:4px;flex-wrap:nowrap"><code class="chip" title="${esc(a.path)}">${esc(shortAddr(a.address || a.derived, 8))}</code>
        <button class="btn btn-ghost btn-sm" type="button" data-copy="${esc(a.address || a.derived)}" aria-label="Copy address">${icon("copy", "sm")}</button>${explorerLink(a.explorer, "")}</span>
        ${!a.matches_wallet ? '<span class="badge red">not from this seed</span>' : ""}</td>
      <td>${a.code ? dealLink(a.code) : '<span class="muted small">no deal</span>'}</td>
      <td>${statusBadge(a.status)}</td>
      <td data-bal-cell="${esc(a.family)}:${a.index}"><button class="btn btn-sm" type="button" data-balance="${esc(a.code || "")}" data-family="${esc(a.family)}" data-index="${a.index}">Check</button></td>
      <td>${exposed ? `<button class="btn btn-sm btn-danger" type="button" data-reveal="${esc(a.family)}" data-index="${a.index}">${icon("key", "sm")} Key</button>` : ""}</td>
    </tr>`).join("") : emptyRow(7, "No addresses issued yet.");
}

async function checkAddress(btn) {
  const cell = btn.closest("td");
  cell.innerHTML = '<span class="spin" aria-label="Checking"></span>';
  try {
    const code = btn.dataset.balance;
    const b = code ? await api(`${dealApi(code)}/balance`)
                   : await api(`/api/admin/wallet/balance/${btn.dataset.index}?family=${encodeURIComponent(btn.dataset.family)}`);
    cell.innerHTML = Number(b.balance) > 0 ? `<b class="mono">${esc(b.balance)}</b> <small class="muted">${esc(b.symbol)}</small>` : '<span class="muted small">empty</span>';
  } catch (err) {
    cell.innerHTML = `<span class="small warn-text" title="${esc(err.message)}">unavailable</span>`;
  }
}

async function revealKey(family, index) {
  const entry = S.addresses.find(a => a.family === family && a.index === index) || {};
  await modal({
    title: "🔑 Reveal private key", wide: true,
    html: `<div class="alert bad"><span class="emoji" aria-hidden="true">⚠️</span><div>This key alone can spend everything at <code>${esc(entry.address || "")}</code>.
        It cannot be revoked — the only fix for a leak is moving the coins. Reveal it only on a machine you trust; never paste it into a chat or website.</div></div>
      <p class="small muted" style="margin-top:12px">${esc(family)} · derivation <code>${esc(entry.path || "")}</code>${entry.code ? ` · deal <code>${esc(entry.code)}</code>` : ""}. This reveal is written to the audit log with your name and IP.</p>
      <div id="keyOut"></div>`,
    actions: [{ label: "Close", value: null, style: "btn-ghost" }, { label: "Show the key", value: 1, style: "btn-danger", submit: true }],
    onSubmit: async root => {
      const res = await api("/api/admin/wallet/key", { body: { family, index } });
      const out = root.querySelector("#keyOut");
      out.innerHTML = `<label class="field"><span>Private key</span><input class="mono" readonly id="pk" value="${esc(res.private_key)}"></label>
        <div class="row"><button class="btn btn-sm" type="button" data-copy="${esc(res.private_key)}" data-copy-label="Key copied">${icon("copy", "sm")} Copy key</button><span class="small muted" id="pkTimer">hides in 60s</span></div>`;
      root.querySelector(".modal-actions [data-i='1']").remove();
      let left = 60;
      const timer = setInterval(() => {
        left -= 1;
        const label = root.querySelector("#pkTimer");
        if (!label || !root.isConnected) return clearInterval(timer);
        label.textContent = `hides in ${left}s`;
        if (left <= 0) { clearInterval(timer); out.innerHTML = '<p class="small muted">Key hidden again.</p>'; }
      }, 1000);
      return false;                       // keep the dialog open
    },
  });
}

/* ============================================================== settings == */
async function loadSettings() {
  const s = await api("/api/admin/settings");
  S.settings = s;
  stamp();
  $("feeFields").innerHTML = s.assets.map(a => `
    <label class="setting-row"><span class="row" style="gap:8px;flex-wrap:nowrap">${coinIcon(assetOf(a.id), "sm")}<span>${esc(a.label)}${a.enabled ? "" : ' <span class="badge plain">off</span>'}</span></span>
      <span class="input-group suffix"><input class="input" type="number" min="0" max="20" step="0.01" inputmode="decimal"
        data-setting="fee_percent.${esc(a.id)}" data-current="${esc(a.fee_percent)}" value="${esc(a.fee_percent)}" placeholder="${esc(a.default)}"
        aria-label="Escrow fee for ${esc(a.label)} in percent"><span class="suffix-text">%</span></span>
      <span class="tiny muted">default ${esc(a.default)}%</span></label>`).join("");
  $("confFields").innerHTML = s.networks.map(n => `
    <label class="setting-row"><span>${esc(n.name)}</span>
      <input class="input" type="number" min="1" max="500" step="1" inputmode="numeric"
        data-setting="confirmations.${esc(n.id)}" data-current="${n.confirmations}" value="${n.confirmations}" placeholder="${n.default}"
        aria-label="Confirmations required on ${esc(n.name)}">
      <span class="tiny muted">default ${n.default}</span></label>`).join("");
}

async function saveSettings(form) {
  const changes = {};
  const lines = [];
  form.querySelectorAll("[data-setting]").forEach(input => {
    const value = input.value.trim();
    if (value === input.dataset.current) return;
    changes[input.dataset.setting] = value === "" ? null : value;
    const [kind, target] = input.dataset.setting.split(".");
    const net = ((S.settings && S.settings.networks) || []).find(n => n.id === target);
    const name = kind === "fee_percent" ? `${assetOf(target).label} escrow fee` : `${net ? net.name : target} confirmations`;
    lines.push(`<li><b>${esc(name)}</b>: ${esc(input.dataset.current)} → ${value === "" ? "default" : esc(value)}${kind === "fee_percent" && value !== "" ? "%" : ""}</li>`);
  });
  if (!lines.length) { toast("Nothing changed.", ""); return; }
  const ok = await confirmDialog({ title: "Save these settings?", emoji: "⚙️", ok: "Save",
    body: `<ul style="margin:0;padding-left:18px">${lines.join("")}</ul><p class="small muted" style="margin-top:10px">They apply to invoices issued from now on. Each change is written to the audit log.</p>` });
  if (!ok) return;
  const saved = await busy(form.querySelector("button[type=submit]"), () => api("/api/admin/settings", { body: { changes } }), "Saving…");
  if (saved) { toast("Settings saved ✓", "ok"); run(loadSettings); }
}

/* ================================================================= audit == */
async function loadAudit() {
  $("auditRows").innerHTML = loadingRow(6);
  const { audit } = await api("/api/admin/audit");
  S.audit = audit;
  stamp();
  renderAudit();
}

function renderAudit() {
  const term = $("auditSearch").value.trim().toLowerCase();
  const rows = S.audit.filter(a => !term || [a.moderator, a.action, a.target_type, a.target_id, a.detail]
    .some(v => String(v || "").toLowerCase().includes(term)));
  $("auditRows").innerHTML = rows.length ? rows.map(a => `
    <tr>
      <td class="small muted" title="${esc(new Date(a.created_at * 1000).toLocaleString())}">${esc(fmtAgo(a.created_at))}</td>
      <td>${esc(a.moderator)}</td>
      <td><code class="chip">${esc(a.action)}</code></td>
      <td class="small">${a.target_type === "deal" ? dealLink(a.target_id) : `${esc(a.target_type)} <span class="mono">${esc(a.target_id)}</span>`}</td>
      <td class="small muted wrap-text">${esc(a.detail)}</td>
      <td class="tiny muted mono">${esc(a.ip || "")}</td>
    </tr>`).join("") : emptyRow(6, "Nothing logged yet.");
}

/* ================================================================== data == */
async function loadTable(page) {
  S.dbPage = Math.max(1, page || S.dbPage);
  const table = $("dbTable").value;
  const q = $("dbSearch").value.trim();
  $("dbRows").innerHTML = loadingRow(6);
  const data = await api(`/api/admin/db/${table}?page=${S.dbPage}` + (q ? "&q=" + encodeURIComponent(q) : ""));
  S.dbPages = data.pages;
  stamp();
  if (!data.rows.length) {
    $("dbHead").innerHTML = "";
    $("dbRows").innerHTML = emptyRow(1, "No rows.");
  } else {
    $("dbHead").innerHTML = "<tr>" + data.columns.map(c => `<th>${esc(c.replace(/_/g, " "))}</th>`).join("") + "</tr>";
    $("dbRows").innerHTML = data.rows.map(row => "<tr>" + data.columns.map(c => `<td class="wrap-text">${formatCell(c, row[c])}</td>`).join("") + "</tr>").join("");
  }
  $("dbCount").textContent = `${data.total.toLocaleString()} row(s) · page ${data.page} of ${data.pages}`;
  document.querySelector('[data-db-page="-1"]').disabled = data.page <= 1;
  document.querySelector('[data-db-page="1"]').disabled = data.page >= data.pages;
}

function formatCell(column, value) {
  if (value === null || value === undefined || value === "") return '<span class="muted">—</span>';
  if (/_at$/.test(column) && typeof value === "number" && value > 1e9) {
    return `<span title="${esc(new Date(value * 1000).toISOString())}">${esc(fmtAgo(value))}</span>`;
  }
  if (column === "code" || column === "deal") return dealLink(value);
  if (column === "status") return statusBadge(value);
  if (/_cents$/.test(column) && typeof value === "number") return money(value / 100);
  if (["banned", "is_admin", "staff"].includes(column)) return value ? "yes" : "no";
  const text = String(value);
  return esc(text.length > 160 ? text.slice(0, 160) + "…" : text);
}

/* ============================================================= case view == */
async function loadCase(code) {
  const data = await api(`${dealApi(code)}/case`);
  const d = data.deal;
  const a = d.asset || assetOf("");
  stamp();
  const person = (u, role) => u ? `
    <div class="party-card">
      <div class="row between"><span>${userLink(u)} <span class="small muted">${role}</span></span>${u.banned ? '<span class="badge red">suspended</span>' : ""}</div>
      <div class="small muted">${esc(u.email)}</div>
      <div class="small">${u.deals_done} completed · ${u.rating ? u.rating + "★" : "no rating"} · joined ${esc(fmtDate(u.joined))}</div>
      <div class="tiny muted">last active ${esc(fmtAgo(u.last_seen))}</div>
    </div>` : `<div class="party-card muted small">No ${role} yet.</div>`;
  const deposits = data.deposits.length ? data.deposits.map(x => `
    <div class="dep-row">
      <div class="row between"><b class="mono">${esc(x.amount)} ${esc(x.raw_units ? "units" : x.symbol)}</b>
        <span class="row" style="gap:6px">${x.wrong_asset ? '<span class="badge red">wrong token</span>' : ""}${x.other_network ? `<span class="badge amber">on ${esc(x.network)}</span>` : ""}<span class="badge plain">${esc(x.status)}</span></span></div>
      <div class="tiny muted">${x.confirmations} conf · ${txLinkShort(x.url, x.txid)}${x.token ? ` · token ${x.token_url ? `<a href="${esc(x.token_url)}" target="_blank" rel="noopener"><code>${esc(shortAddr(x.token, 6))}</code></a>` : `<code>${esc(shortAddr(x.token, 6))}</code>`}` : ""}</div>
    </div>`).join("") : '<p class="small muted">No deposits seen.</p>';
  const jobs = data.payouts.length ? data.payouts.map(j => `
    <div class="dep-row"><div class="row between"><span class="small"><b>#${j.id}</b> ${esc(j.kind)} · ${coinCell(j.asset)}</span><span class="badge ${JOB_TONE[j.state] || ""}">${esc(JOB_LABEL[j.state] || j.state)}</span></div>
      ${(j.txs || []).map(t => `<div class="tiny">${esc(t.purpose)} · ${esc(t.status)} · ${txLinkShort(t.url, t.txid)}</div>`).join("")}
      ${j.last_error ? `<div class="tiny warn-text">${esc(j.last_error)}</div>` : ""}
      ${j.state === "attention" || j.state === "failed" ? `<button class="btn btn-sm" type="button" data-retry="${j.id}" style="margin-top:6px">${icon("refresh", "sm")} Retry</button>` : ""}</div>`).join("") : "";
  const wrong = data.deposits.find(x => x.wrong_asset || x.other_network);
  $("detail").innerHTML = `
    <div class="row between" style="margin-bottom:14px">
      <button class="btn btn-sm btn-ghost" type="button" data-back>${icon("arrow-left", "sm")} Back</button>
      <a class="btn btn-sm" href="/deal/${encodeURIComponent(d.code)}" target="_blank" rel="noopener">${icon("message", "sm")} Open deal room ${icon("external", "sm")}</a>
    </div>
    <div class="deal-head" style="margin-bottom:6px"><h1>${esc(d.code)}</h1>
      <div class="sub">${statusBadge(d.status)} ${d.asset ? coinBadge(d.asset) + networkBadge(d.asset) : ""}${d.late_payment ? ' <span class="badge red">late payment</span>' : ""}${d.wrong_asset ? ' <span class="badge red">wrong token/network</span>' : ""}</div></div>
    <p class="muted" style="margin:0 0 16px;white-space:pre-wrap">${esc(d.details)}</p>
    ${d.dispute_reason ? `<div class="alert warn" style="margin-bottom:16px"><span class="emoji" aria-hidden="true">⚠️</span><div><b>Dispute reason</b><div>${esc(d.dispute_reason)}</div></div></div>` : ""}
    <div class="case-grid">
      <div class="stack">
        <section class="card"><div class="card-head">${icon("message")}<h3>Transcript</h3><span class="small muted">${d.events.length} entries</span></div>
          <div class="feed case-feed" id="caseFeed"></div></section>
        ${data.attachments.length ? `<section class="card"><div class="card-head">${icon("paperclip")}<h3>Evidence (${data.attachments.length})</h3></div>
          <div class="evidence">${data.attachments.map(f => f.kind === "image"
            ? `<a class="ev-img" href="${esc(f.url)}" target="_blank" rel="noopener"><img src="${esc(f.url)}" alt="${esc(f.filename)}" loading="lazy"><span class="tiny">${esc(f.filename)} · @${esc(f.by)}</span></a>`
            : `<a class="ev-file" href="${esc(f.url)}" target="_blank" rel="noopener">${icon("file")}<span><b class="small">${esc(f.filename)}</b><span class="tiny muted"> ${esc(fileSize(f.size))} · @${esc(f.by)}</span></span></a>`).join("")}</div></section>` : ""}
        <section class="card"><div class="card-head">${icon("activity")}<h3>Moderator actions on this deal</h3></div>
          ${data.audit.length ? `<div class="stack-tight">${data.audit.map(x => `<div class="small"><code class="chip">${esc(x.action)}</code> by ${esc(x.moderator)} · ${esc(fmtAgo(x.created_at))}${x.detail ? `<div class="tiny muted">${esc(x.detail)}</div>` : ""}</div>`).join("")}</div>` : '<p class="small muted">None yet.</p>'}</section>
      </div>
      <div class="stack">
        ${data.resolvable || data.dismissable ? `<section class="card decide"><div class="card-head">${icon("scale")}<h3>Decide</h3></div>
          <p class="small muted" style="margin-top:-6px">Moves real coins. Cannot be undone once sent.</p>
          ${data.resolvable ? `<div class="stack-tight">
            <button class="btn btn-success btn-block" type="button" data-resolve="release">${icon("send")} Release to seller</button>
            <button class="btn btn-block" type="button" data-resolve="refund">${icon("undo")} Refund the buyer</button></div>` : ""}
          ${data.dismissable ? `<button class="btn btn-ghost btn-block" type="button" data-dismiss style="margin-top:8px">${icon("shield")} Dismiss dispute (no funds move)</button>` : ""}
        </section>` : `<section class="card"><div class="card-head">${icon("scale")}<h3>Decide</h3></div><p class="small muted" style="margin:0">${d.status === "paying" ? "A payout is being sent right now." : "Nothing to release or refund in this state."}</p></section>`}
        <section class="card"><div class="card-head">${icon("coins")}<h3>Money</h3></div>
          <div class="kv"><span>Price</span><b>${money(d.amount_usd)}</b></div>
          <div class="kv"><span>Invoice</span><b class="mono">${d.amount ? `${esc(d.amount)} ${esc(a.symbol)}` : "—"}</b></div>
          <div class="kv"><span>Received</span><b class="mono">${d.received ? `${esc(d.received)} ${esc(a.symbol)}` : "—"}</b></div>
          <div class="kv"><span>Confirmations</span><b class="mono">${d.confirmations || 0}/${d.required_confirmations}</b></div>
          ${d.shortfall ? `<div class="kv"><span>Short by</span><b class="mono warn-text">${esc(d.shortfall)} ${esc(a.symbol)}</b></div>` : ""}
          ${d.overpaid ? `<div class="kv"><span>Overpaid by</span><b class="mono warn-text">${esc(d.overpaid)} ${esc(a.symbol)}</b></div>` : ""}
          ${d.payout ? `<div class="kv"><span>Paid out</span><b class="mono">${esc(d.payout)} ${esc(a.symbol)}</b></div>` : ""}
          ${d.fee_paid ? `<div class="kv"><span>Escrow fee</span><b class="mono">${esc(d.fee_paid)} ${esc(a.symbol)}</b></div>` : ""}
          ${d.deposit_address ? `<div class="small muted" style="margin-top:10px">Escrow address ${explorerLink(d.address_url)}</div>
            <div class="copy-field"><code class="small">${esc(d.deposit_address)}</code><button class="btn btn-ghost btn-sm" type="button" data-copy="${esc(d.deposit_address)}" aria-label="Copy escrow address">${icon("copy", "sm")}</button></div>
            <button class="btn btn-sm" type="button" data-check-deal style="margin-top:8px">${icon("radar", "sm")} Check balance on-chain</button><div class="small" id="chainOut" style="margin-top:6px"></div>` : ""}
          ${d.payout_address ? `<div class="small muted" style="margin-top:10px">Payout address</div><code class="chip long">${esc(d.payout_address)}</code>` : ""}
          ${d.payout_txid ? `<div class="small" style="margin-top:6px">Payout ${txLinkShort(d.payout_url, d.payout_txid)}</div>` : ""}
        </section>
        <section class="card"><div class="card-head">${icon("inbox")}<h3>Deposits</h3></div>${deposits}</section>
        ${jobs ? `<section class="card"><div class="card-head">${icon("send")}<h3>Payouts</h3></div>${jobs}</section>` : ""}
        <section class="card"><div class="card-head">${icon("users")}<h3>Traders</h3></div>
          <div class="stack-tight">${person(data.sender, "buyer")}${person(data.receiver, "seller")}</div></section>
        ${d.deposit_address ? `<section class="card"><div class="card-head">${icon("undo")}<h3>Recover funds</h3></div>
          <p class="small muted" style="margin-top:-6px">For coins the deal will not pay out itself: a payment after it closed, a coin sent on another EVM network, or the wrong token.</p>
          <form id="recoverForm" class="stack-tight">
            <label class="field"><span>Chain / coin</span><select class="input" id="recAsset">${data.recovery_assets.map(x => `<option value="${esc(x.id)}"${(wrong ? x.id === wrong.asset : x.id === (d.asset && d.asset.id)) ? " selected" : ""}>${esc(x.label)}</option>`).join("")}</select></label>
            ${a.family === "evm" ? `<label class="field"><span>Token contract (only for a wrong token)</span><input class="input mono" id="recToken" placeholder="0x…" value="${esc(wrong && wrong.token ? wrong.token : "")}"></label>` : ""}
            <label class="field"><span>Send to address</span><input class="input mono" id="recAddress" placeholder="${esc(a.family === "evm" ? "0x…" : "")}" autocomplete="off"></label>
            <button class="btn" type="submit">${icon("send", "sm")} Queue recovery…</button>
          </form></section>` : ""}
        <section class="card"><div class="card-head">${icon("file")}<h3>Private notes</h3></div>
          <p class="small muted" style="margin-top:-6px">Traders never see these.</p>
          <form id="noteForm"><textarea class="input" id="noteText" rows="3" maxlength="2000" placeholder="What did you find?"></textarea>
            <button class="btn btn-sm btn-primary" type="submit" style="margin-top:8px">Save note</button></form>
          <div id="noteList" class="stack-tight" style="margin-top:12px">${renderNotes(data.notes)}</div></section>
        <section class="card danger-zone"><div class="card-head">${icon("trash")}<h3>Housekeeping</h3></div>
          <div class="row">${data.archived
            ? `<button class="btn btn-sm" type="button" data-restore>Restore</button><button class="btn btn-sm btn-danger" type="button" data-delete="purge">Delete forever…</button>`
            : `<button class="btn btn-sm btn-danger" type="button" data-delete="archive">Archive deal…</button>`}</div></section>
      </div>
    </div>`;
  $("caseFeed").innerHTML = d.events.map(ev => renderEvent(ev, d, ME.id)).join("") || '<p class="small muted">No messages.</p>';
  $("detail").dataset.code = d.code;
  $("detail").dataset.holds = String(["funded", "release_confirm", "payout_address", "paying", "cancel_requested", "disputed"].includes(d.status));
  document.title = `${d.code} · Moderation`;
}

function renderNotes(notes) {
  return notes.length ? notes.map(n => `<div class="note"><div class="small" style="white-space:pre-wrap">${esc(n.note)}</div>
      <div class="tiny muted">${esc(n.moderator)} · ${esc(fmtAgo(n.created_at))}</div></div>`).join("")
    : '<p class="small muted">No notes yet.</p>';
}

async function resolveDeal(action) {
  const code = $("detail").dataset.code;
  const release = action === "release";
  await modal({
    title: release ? "💸 Force release to the seller" : "↩️ Force refund to the buyer",
    lead: "Leave the address empty to ask the recipient for theirs in the deal room. With an address the payout is sent straight away.",
    html: `<label class="field"><span>Recipient address (optional)</span><input class="input mono" id="resAddr" autocomplete="off" spellcheck="false"></label>
      <label class="check"><input type="checkbox" id="resSure"> I have read the transcript and evidence, and this cannot be undone.</label>`,
    actions: [{ label: "Cancel", value: null, style: "btn-ghost" },
              { label: release ? "Release" : "Refund", value: 1, style: release ? "btn-success" : "btn-danger", submit: true }],
    onSubmit: async root => {
      if (!root.querySelector("#resSure").checked) throw new Error("Tick the box to confirm.");
      await api(`/api/deals/${encodeURIComponent(code)}/action`, { body: { action: "admin." + action, address: root.querySelector("#resAddr").value.trim() } });
      toast(release ? "Release started ✓" : "Refund started ✓", "ok");
      return true;
    },
  }).then(done => { if (done) { refreshCounts(); run(() => loadCase(code)); } });
}

async function dismissDispute() {
  const code = $("detail").dataset.code;
  await modal({
    title: "🛡️ Dismiss the dispute",
    lead: "The deal goes back to where the traders can finish it themselves. No funds move.",
    html: `<label class="field"><span>Note to the traders (optional)</span><textarea class="input" id="disNote" maxlength="300" rows="3"></textarea></label>`,
    actions: [{ label: "Cancel", value: null, style: "btn-ghost" }, { label: "Dismiss dispute", value: 1, style: "btn-primary", submit: true }],
    onSubmit: async root => {
      await api(`/api/deals/${encodeURIComponent(code)}/action`, { body: { action: "admin.dismiss", reason: root.querySelector("#disNote").value.trim() } });
      toast("Dispute dismissed", "ok");
      return true;
    },
  }).then(done => { if (done) { refreshCounts(); run(() => loadCase(code)); } });
}

async function checkDealBalance(btn) {
  const code = $("detail").dataset.code;
  const out = $("chainOut");
  const b = await busy(btn, () => api(`${dealApi(code)}/balance`), "Checking…");
  if (!b) return;
  out.innerHTML = (b.empty ? `<span class="ok-text">✅ Empty — 0 ${esc(b.symbol)}</span>`
    : `<b>${esc(b.balance)} ${esc(b.symbol)}</b> <span class="muted">(${esc(b.confirmed)} confirmed)</span>`)
    + (b.belongs_to_wallet ? "" : `<div class="warn-text small">⚠️ This address was not derived from the current wallet seed.</div>`);
}

async function recover(form) {
  const code = $("detail").dataset.code;
  const asset = form.querySelector("#recAsset").value;
  const token = form.querySelector("#recToken") ? form.querySelector("#recToken").value.trim() : "";
  const address = form.querySelector("#recAddress").value.trim();
  if (!address) { toast("Enter the address to send the funds to.", "error"); return; }
  const ok = await confirmDialog({ title: "Queue this recovery?", emoji: "↩️", ok: "Queue recovery", style: "btn-danger",
    body: `Everything of <b>${esc(assetOf(asset).label)}</b>${token ? ` (token <code>${esc(shortAddr(token, 6))}</code>)` : ""} at this deal's address goes to <code class="chip">${esc(address)}</code>. The deal's status does not change. This is audited and cannot be undone once sent.` });
  if (!ok) return;
  const res = await busy(form.querySelector("button[type=submit]"),
    () => api(`${dealApi(code)}/recover`, { body: { asset, token, address } }), "Queueing…");
  if (res) { toast(`Recovery queued (job #${res.job})`, "ok"); run(() => loadCase(code)); }
}

async function addNote(form) {
  const code = $("detail").dataset.code;
  const box = form.querySelector("#noteText");
  if (!box.value.trim()) return;
  const res = await busy(form.querySelector("button"), () => api(`${dealApi(code)}/notes`, { body: { note: box.value } }), "Saving…");
  if (res) { box.value = ""; $("noteList").innerHTML = renderNotes(res.notes); toast("Note saved", "ok"); }
}

async function deleteDeal(mode) {
  const code = $("detail").dataset.code;
  const holds = $("detail").dataset.holds === "true";
  const purge = mode === "purge";
  let verified = false;
  await modal({
    title: purge ? `Delete ${esc(code)} forever` : `Archive ${esc(code)}`,
    lead: purge ? "Erases the deal, its transcript and evidence. Cannot be undone." : "Hidden from everyone but recoverable; the transcript is kept.",
    html: `<div class="card flat pad-sm"><div class="row between"><b class="small">Escrow address balance</b><button class="btn btn-sm" type="button" id="delCheck">Check on-chain</button></div>
        <div class="small muted" id="delOut" style="margin-top:6px">Not checked — nothing queries the chain unless you press the button.</div></div>
      ${holds ? `<div class="alert warn" style="margin-top:12px"><span class="emoji" aria-hidden="true">⚠️</span><div>This deal's status says it may hold funds. Deleting it removes the record of which key controls its address.</div></div>
        <label class="check" style="margin-top:10px"><input type="checkbox" id="delForce"> Delete it anyway</label>` : ""}
      <label class="field" style="margin-top:12px"><span>Reason (for the audit log)</span><input class="input" id="delReason" placeholder="test data"></label>`,
    actions: [{ label: "Cancel", value: null, style: "btn-ghost" }, { label: purge ? "Delete forever" : "Archive", value: 1, style: "btn-danger", submit: true }],
    onMount: root => root.querySelector("#delCheck").addEventListener("click", async ev => {
      const out = root.querySelector("#delOut");
      const b = await busy(ev.currentTarget, () => api(`${dealApi(code)}/balance`), "Checking…");
      if (!b) return;
      verified = true;
      out.innerHTML = b.empty ? `<span class="ok-text">✅ Empty — safe to delete.</span>` : `<span class="bad-text">Holds ${esc(b.balance)} ${esc(b.symbol)}. Move it first.</span>`;
    }),
    onSubmit: async root => {
      const force = !!(root.querySelector("#delForce") && root.querySelector("#delForce").checked);
      if (holds && !force) throw new Error("Tick 'Delete it anyway' to confirm.");
      const res = await api(dealApi(code), { method: "DELETE", body: { purge, force, check_chain: verified, reason: root.querySelector("#delReason").value } });
      toast(`${code} ${res.mode || "deleted"}`, "ok");
      return true;
    },
  }).then(done => { if (done) { if (purge) go(S.lastTab); else run(() => loadCase(code)); } });
}

async function restoreDeal() {
  const code = $("detail").dataset.code;
  const res = await run(() => api(`${dealApi(code)}/restore`, { body: {} }));
  if (res) { toast(`${code} restored`, "ok"); run(() => loadCase(code)); }
}

/* ============================================================= user view == */
async function loadUser(id) {
  const { user: u, stats: s, deals } = await api(`/api/admin/users/${encodeURIComponent(id)}`);
  stamp();
  const linked = [["Telegram", u.telegram], ["Discord", u.discord], ["Instagram", u.instagram]].filter(x => x[1]);
  const tile = (label, value, sub = "") => `<div class="card stat"><div class="k">${esc(label)}</div><div class="v">${value}</div>${sub ? `<div class="d">${sub}</div>` : ""}</div>`;
  $("detail").innerHTML = `
    <div class="row between" style="margin-bottom:14px"><button class="btn btn-sm btn-ghost" type="button" data-back>${icon("arrow-left", "sm")} Back</button></div>
    <div class="profile-head">
      <img class="avatar xl" src="${esc(u.avatar_url)}" alt="">
      <div style="flex:1;min-width:0"><h1>@${esc(u.username)} ${u.is_admin ? '<span class="badge blue">staff</span>' : ""} ${u.banned ? '<span class="badge red">suspended</span>' : '<span class="badge green">active</span>'}</h1>
        <div class="small muted">${esc(u.email)} · joined ${esc(fmtDate(u.created_at))} · last active ${esc(fmtAgo(u.last_seen))} · last sign-in ${esc(fmtAgo(u.last_login))}</div>
        ${u.banned && u.banned_reason ? `<div class="small bad-text" style="margin-top:4px">Reason: ${esc(u.banned_reason)}</div>` : ""}
        ${linked.length ? `<div class="row" style="gap:6px;margin-top:8px">${linked.map(([k, v]) => `<span class="chip">${esc(k)}: ${esc(v)}</span>`).join("")}</div>` : '<div class="tiny muted" style="margin-top:6px">No linked accounts.</div>'}</div>
      ${u.is_admin || u.id === ME.id ? "" : `<div class="row">${u.banned
        ? `<button class="btn" type="button" data-ban="0" data-user="${u.id}" data-name="${esc(u.username)}">${icon("undo", "sm")} Unban</button>`
        : `<button class="btn btn-danger" type="button" data-ban="1" data-user="${u.id}" data-name="${esc(u.username)}">${icon("ban", "sm")} Suspend…</button>`}
        <button class="btn btn-ghost" type="button" data-delete-user="${u.id}" data-name="${esc(u.username)}">${icon("trash", "sm")} Delete…</button></div>`}
    </div>
    <div class="grid grid-4 stat-grid" style="margin-top:18px">
      ${tile("Deals", s.total_deals.toLocaleString(), `${s.open} open · ${s.deals_sent} as buyer · ${s.deals_received} as seller`)}
      ${tile("Completed", s.completed.toLocaleString(), `${s.refunded} refunded · ${s.cancelled} cancelled`)}
      ${tile("Disputed", s.disputed.toLocaleString(), s.disputed ? "⚠️ has been in a dispute" : "never disputed")}
      ${tile("Success rate", s.success_rate === null ? "—" : s.success_rate + "%", u.rating ? `${u.rating}★ from ${u.rating_count} rating${u.rating_count === 1 ? "" : "s"}` : "no ratings yet")}
    </div>
    <div class="admin-grid" style="margin-top:14px">
      <section class="card"><div class="card-head">${icon("coins")}<h3>Volume</h3></div>
        <div class="kv"><span>Total released</span><b>${money(s.volume_usd)}</b></div>
        <div class="kv"><span>Paid as buyer</span><b>${money(s.volume_sent_usd)}</b></div>
        <div class="kv"><span>Received as seller</span><b>${money(s.volume_received_usd)}</b></div>
        <div class="kv"><span>Largest deal</span><b>${money(s.largest_deal_usd)}</b></div>
        ${Object.keys(s.volume_by_coin).length ? `<div class="stack-tight" style="margin-top:10px">${Object.entries(s.volume_by_coin).map(([id, v]) => `<div class="row between">${coinCell(id)}<span class="mono small">${esc(v)} ${esc(assetOf(id).symbol)}</span></div>`).join("")}</div>` : ""}
      </section>
      <section class="card"><div class="card-head">${icon("clipboard")}<h3>Deal history</h3><span class="small muted">${deals.length}</span></div>
        <div class="table-wrap"><table class="list"><thead><tr><th>Deal</th><th>Coin</th><th class="num">Amount</th><th>Status</th><th>Updated</th></tr></thead><tbody>
        ${deals.length ? deals.map(d => `<tr><td>${dealLink(d.code)}</td><td>${coinCell(d.asset)}</td><td class="num">${d.amount_usd ? money(d.amount_usd) : "—"}</td><td>${statusBadge(d.status)}</td><td class="small muted">${esc(fmtAgo(d.updated_at))}</td></tr>`).join("") : emptyRow(5, "No deals.")}
        </tbody></table></div>
      </section>
    </div>`;
  document.title = `@${u.username} · Moderation`;
}

async function banUser(btn) {
  const id = btn.dataset.user;
  const name = btn.dataset.name;
  if (btn.dataset.ban === "0") {
    const res = await busy(btn, () => api(`/api/admin/users/${id}/ban`, { body: { banned: false } }), "Reinstating…");
    if (res) { toast(`@${name} reinstated`, "ok"); run(() => loadUser(id)); }
    return;
  }
  await modal({
    title: `🚫 Suspend @${esc(name)}`,
    lead: "They are signed out at once and cannot sign back in. Deals holding coins must be resolved first — the server refuses otherwise.",
    html: `<label class="field"><span>Reason (kept internally)</span><input class="input" id="banReason" placeholder="Scam attempt on CMM-…"></label>`,
    actions: [{ label: "Cancel", value: null, style: "btn-ghost" }, { label: "Suspend account", value: 1, style: "btn-danger", submit: true }],
    onSubmit: async root => {
      await api(`/api/admin/users/${id}/ban`, { body: { banned: true, reason: root.querySelector("#banReason").value } });
      toast(`@${name} suspended`, "ok");
      return true;
    },
  }).then(done => { if (done) run(() => loadUser(id)); });
}

async function deleteUser(btn) {
  const id = btn.dataset.deleteUser;
  const name = btn.dataset.name;
  await modal({
    title: `Delete @${esc(name)}`,
    lead: "Removes the account permanently. Refused if they appear in any deal — suspend them instead so the record stays intact.",
    html: `<label class="field"><span>Reason (for the audit log)</span><input class="input" id="delUserReason" placeholder="test account"></label>`,
    actions: [{ label: "Cancel", value: null, style: "btn-ghost" }, { label: "Delete account", value: 1, style: "btn-danger", submit: true }],
    onSubmit: async root => {
      await api(`/api/admin/users/${id}`, { method: "DELETE", body: { reason: root.querySelector("#delUserReason").value } });
      toast(`@${name} deleted`, "ok");
      return true;
    },
  }).then(done => { if (done) go("users"); });
}

/* ========================================================= bulk cleanup == */
const CLEANUP_SAFE = ["completed", "refunded", "cancelled", "expired", "awaiting_partner", "roles", "role_confirm", "tos", "amount", "awaiting_payment"];
const CLEANUP_FUNDED = ["funded", "release_confirm", "payout_address", "paying", "cancel_requested", "disputed"];

async function cleanupDeals() {
  const pick = (s, checked, funded) => `<label class="check${funded ? " funded-opt" : ""}"${funded ? " hidden" : ""}><input type="checkbox" class="cst" value="${s}"${checked ? " checked" : ""}> ${statusBadge(s)}${funded ? ' <span class="tiny muted">checked empty first</span>' : ""}</label>`;
  await modal({
    title: "Bulk delete deals", wide: true,
    lead: "Only statuses that cannot hold funds are offered unless you allow more. Preview first.",
    html: `<div class="check-grid">${CLEANUP_SAFE.map(s => pick(s, ["completed", "refunded", "cancelled", "expired"].includes(s), false)).join("")}${CLEANUP_FUNDED.map(s => pick(s, false, true)).join("")}</div>
      <div class="stack-tight" style="margin-top:12px">
        <label class="check"><input type="checkbox" id="cPurge"> Permanently erase (otherwise archive, which is reversible)</label>
        <label class="check"><input type="checkbox" id="cChain"> Check each escrow address on-chain first (slower)</label>
        <label class="check"><input type="checkbox" id="cForce"> Also offer statuses that say they hold funds</label></div>
      <div id="cPreview" class="small" style="margin-top:12px"></div>`,
    actions: [{ label: "Cancel", value: null, style: "btn-ghost" }, { label: "Preview", value: "dry", style: "", submit: true }, { label: "Delete them", value: "go", style: "btn-danger", submit: true }],
    onMount: root => {
      root.querySelector("#cForce").addEventListener("change", ev => root.querySelectorAll(".funded-opt").forEach(el => { el.hidden = !ev.target.checked; }));
      root.querySelector(".modal-actions [data-i='2']").hidden = true;
    },
    onSubmit: async (root, value) => {
      const opts = { statuses: [...root.querySelectorAll(".cst:checked")].filter(c => !c.closest("[hidden]")).map(c => c.value),
        purge: root.querySelector("#cPurge").checked, check_chain: root.querySelector("#cChain").checked, force: root.querySelector("#cForce").checked };
      if (value === "dry") {
        const res = await api("/api/admin/deals/cleanup", { body: { ...opts, dry_run: true } });
        root.querySelector("#cPreview").innerHTML = `<b>${res.would_delete} deal(s)</b> would be ${res.purge ? "permanently erased" : "archived"}.`
          + (res.blocked.length ? `<div class="warn-text">${res.blocked.length} skipped because they may hold funds.</div>` : "");
        root.querySelector(".modal-actions [data-i='2']").hidden = !res.would_delete;
        return false;
      }
      const res = await api("/api/admin/deals/cleanup", { body: { ...opts, dry_run: false, reason: "bulk cleanup" } });
      toast(`${res.deleted} deal(s) ${res.purge ? "erased" : "archived"}`, "ok");
      return true;
    },
  }).then(done => { if (done) run(loadDeals); });
}

async function cleanupUsers() {
  await modal({
    title: "Bulk delete accounts",
    lead: "Deletes every account that appears in no deal. Moderators, you, and anyone attached to a deal are always skipped.",
    html: `<label class="field"><span>Only names or emails containing (optional)</span><input class="input" id="uPattern" placeholder="example.com"></label><div id="uPreview" class="small"></div>`,
    actions: [{ label: "Cancel", value: null, style: "btn-ghost" }, { label: "Preview", value: "dry", style: "", submit: true }, { label: "Delete them", value: "go", style: "btn-danger", submit: true }],
    onMount: root => { root.querySelector(".modal-actions [data-i='2']").hidden = true; },
    onSubmit: async (root, value) => {
      const pattern = root.querySelector("#uPattern").value.trim();
      if (value === "dry") {
        const res = await api("/api/admin/users/cleanup", { body: { pattern, dry_run: true } });
        root.querySelector("#uPreview").innerHTML = `<b>${res.would_delete} account(s)</b> would be deleted.`
          + (res.eligible.length ? `<div class="muted">${res.eligible.slice(0, 8).map(u => "@" + esc(u.username)).join(", ")}${res.eligible.length > 8 ? ` +${res.eligible.length - 8} more` : ""}</div>` : "")
          + (res.blocked.length ? `<div class="warn-text">${res.blocked.length} skipped.</div>` : "");
        root.querySelector(".modal-actions [data-i='2']").hidden = !res.would_delete;
        return false;
      }
      const res = await api("/api/admin/users/cleanup", { body: { pattern, dry_run: false, reason: "bulk cleanup" } });
      toast(`${res.deleted} account(s) deleted`, "ok");
      return true;
    },
  }).then(done => { if (done) run(loadUsers); });
}

/* =============================================================== wiring == */
document.addEventListener("click", ev => {
  const t = ev.target;
  const hit = sel => t.closest(sel);
  let el;
  if ((el = hit("#tabs [data-tab]"))) return go(el.dataset.tab);
  if ((el = hit("[data-go]"))) return go(el.dataset.go);
  if ((el = hit("[data-open-deal]"))) return go("deal=" + el.dataset.openDeal);
  if ((el = hit("[data-open-user]"))) return go("user=" + el.dataset.openUser);
  if (hit("[data-back]")) return S.navigated ? history.back() : go(S.lastTab);
  if (hit("[data-refresh]")) {
    if (!$("detail").hidden) return route();
    return run(() => S.tab === "overview" ? loadOverview(true) : LOADERS[S.tab]());
  }
  if ((el = hit("[data-toggle-table]"))) {
    const open = $("chartTable").hidden;
    $("chartTable").hidden = !open;
    el.setAttribute("aria-expanded", String(open));
    return;
  }
  if ((el = hit("[data-gas]"))) return run(() => loadGas(el));
  if ((el = hit("[data-job-state]"))) {
    S.jobState = el.dataset.jobState;
    document.querySelectorAll("[data-job-state]").forEach(b => { b.classList.toggle("on", b === el); b.setAttribute("aria-checked", String(b === el)); });
    return run(loadJobs);
  }
  if ((el = hit("[data-retry]"))) return run(() => retryJob(el.dataset.retry, el));
  if ((el = hit("[data-balance]"))) return checkAddress(el);
  if ((el = hit("[data-reveal]"))) return run(() => revealKey(el.dataset.reveal, Number(el.dataset.index)));
  if ((el = hit("[data-resolve]"))) return run(() => resolveDeal(el.dataset.resolve));
  if (hit("[data-dismiss]")) return run(dismissDispute);
  if ((el = hit("[data-check-deal]"))) return run(() => checkDealBalance(el));
  if ((el = hit("[data-delete]"))) return run(() => deleteDeal(el.dataset.delete));
  if (hit("[data-restore]")) return run(restoreDeal);
  if ((el = hit("[data-ban]"))) return run(() => banUser(el));
  if ((el = hit("[data-delete-user]"))) return run(() => deleteUser(el));
  if (hit("[data-cleanup-deals]")) return run(cleanupDeals);
  if (hit("[data-cleanup-users]")) return run(cleanupUsers);
  if ((el = hit("[data-db-page]"))) return run(() => loadTable(S.dbPage + Number(el.dataset.dbPage)));
  if (hit("[data-export]")) {
    const q = $("dbSearch").value.trim();
    location.href = `/api/admin/db/${$("dbTable").value}/export.csv` + (q ? "?q=" + encodeURIComponent(q) : "");
    return;
  }
  if (hit("[data-backup]")) { toast("Preparing a snapshot…"); location.href = "/api/admin/db/backup"; }
});

document.addEventListener("submit", ev => {
  const form = ev.target;
  const handlers = {
    dealFilters: () => run(loadDeals), userFilters: () => run(loadUsers), dbForm: () => run(() => loadTable(1)),
    settingsForm: () => run(() => saveSettings(form)), recoverForm: () => run(() => recover(form)), noteForm: () => run(() => addNote(form)),
  };
  if (handlers[form.id]) { ev.preventDefault(); handlers[form.id](); }
});

/* Arrow keys move between tabs (WAI-ARIA tabs pattern). */
$("tabs").addEventListener("keydown", ev => {
  const step = { ArrowRight: 1, ArrowLeft: -1 }[ev.key];
  if (!step) return;
  const tabs = [...document.querySelectorAll("#tabs [data-tab]")];
  const at = tabs.indexOf(document.activeElement);
  if (at < 0) return;
  const next = tabs[(at + step + tabs.length) % tabs.length];
  next.focus();
  go(next.dataset.tab);
});

const refilter = debounce(() => run(loadDeals));
$("dealSearch").addEventListener("input", refilter);
["dealStatus", "dealAsset", "dealArchived"].forEach(id => $(id).addEventListener("change", () => run(loadDeals)));
$("userSearch").addEventListener("input", debounce(() => run(loadUsers)));
$("addrSearch").addEventListener("input", renderAddresses);
$("addrFamily").addEventListener("change", renderAddresses);
$("auditSearch").addEventListener("input", renderAudit);
$("dbTable").addEventListener("change", () => run(() => loadTable(1)));
window.addEventListener("hashchange", route);
window.addEventListener("resize", debounce(() => { if (S.overview && S.tab === "overview" && $("detail").hidden) renderChart(S.overview.series); }, 150));

/* The overview and the case queue refresh themselves while visible; a
   moderator reading a case or a table does not want it moving underneath. */
setInterval(() => {
  tickUpdated();
  if (document.hidden || !$("detail").hidden) return;
  if (S.tab === "overview" && Date.now() / 1000 - S.loadedAt > 30) run(() => loadOverview());
  if (S.tab === "cases" && Date.now() / 1000 - S.loadedAt > 30) run(loadCases);
}, 5000);

initDealFilters();
route();
