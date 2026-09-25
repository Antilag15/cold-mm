/* Dashboard: stats, the deal list, creating / joining a deal, profile. */
"use strict";

const ME = window.ME || {};
let DEALS = [];
let FILTER = "all";
const ACTIVE = new Set(["awaiting_partner", "roles", "role_confirm", "tos", "amount", "awaiting_payment",
  "confirming", "funded", "release_confirm", "payout_address", "paying", "cancel_requested", "disputed"]);

const $ = id => document.getElementById(id);

/* ------------------------------------------------------------- stats -- */
async function loadStats() {
  try {
    const s = await api("/api/me/stats");
    const tiles = [
      ["activity", "Open deals", s.open, "in progress"],
      ["check-circle", "Completed", s.completed, `${s.refunded} refunded · ${s.cancelled} cancelled`],
      ["coins", "Volume", money(s.volume_usd), Object.entries(s.volume_by_coin || {}).map(([k, v]) => `${v} ${k.split("-")[0]}`).join(" · ") || "released deals"],
      ["star", "Success rate", s.success_rate === null ? "—" : `${s.success_rate}%`, `${s.total_deals} deals total`],
    ];
    $("stats").innerHTML = tiles.map(([ico, k, v, d]) =>
      `<div class="card stat"><div class="k">${icon(ico, "sm")}${esc(k)}</div><div class="v">${esc(v)}</div><div class="d">${esc(d)}</div></div>`).join("");
  } catch (e) { /* the skeleton stays */ }
}

/* -------------------------------------------------------------- deals -- */
async function loadDeals(quiet = false) {
  try {
    DEALS = (await api("/api/deals")).deals;
    paintDeals();
  } catch (err) {
    if (!quiet) $("deals").innerHTML = `<div class="alert bad">${icon("alert")}<div>${esc(err.message)}</div></div>`;
  }
}

function paintDeals() {
  const term = $("search").value.trim().toLowerCase();
  const invited = DEALS.filter(d => d.invited);
  $("invites").innerHTML = invited.map(d => `
    <div class="alert info" style="margin-bottom:12px">${icon("mail")}
      <div style="flex:1"><b>@${esc(d.invited_by)}</b> invited you to a ${esc(d.asset_label)} deal — ${esc(d.details)}</div>
      <a class="btn btn-sm btn-primary" href="/deal/${encodeURIComponent(d.code)}">Open</a></div>`).join("");

  const mine = DEALS.filter(d => !d.invited);
  const counts = { all: mine.length, active: mine.filter(d => ACTIVE.has(d.status)).length };
  counts.closed = counts.all - counts.active;
  document.querySelectorAll("[data-n]").forEach(el => { el.textContent = counts[el.dataset.n]; });

  const rows = mine.filter(d => FILTER === "all" || (FILTER === "active") === ACTIVE.has(d.status))
    .filter(d => !term || [d.code, d.details, d.partner, d.asset, d.asset_label].join(" ").toLowerCase().includes(term));
  if (!rows.length) {
    $("deals").innerHTML = `<div class="empty"><div class="ico">${icon("inbox")}</div>
      <h3>${mine.length ? "Nothing matches" : "No deals yet"}</h3>
      <p class="muted">${mine.length ? "Try another filter or search." : "Open your first escrow deal, or join one with the code your partner sent."}</p>
      ${mine.length ? "" : `<div class="row"><button class="btn btn-primary" type="button" data-create>${icon("plus")} New deal</button></div>`}</div>`;
    return;
  }
  $("deals").innerHTML = rows.map(d => `
    <a class="deal-row" href="/deal/${encodeURIComponent(d.code)}">
      ${coinIcon(d.asset, "lg")}
      <span class="info"><span class="code">${esc(d.code)}</span><span class="details">${esc(d.details)}</span></span>
      <span class="partner small dim">${d.partner ? `${d.role === "sender" ? "Buying from" : d.role === "receiver" ? "Selling to" : "With"} <b>@${esc(d.partner)}</b>` : "Waiting for partner"}</span>
      <span class="amount">${d.amount_usd !== null ? money(d.amount_usd) : "—"}<small>${d.amount ? `${esc(d.amount)} ${esc(d.symbol)}` : esc(d.asset_label)}</small></span>
      <span class="state">${statusBadge(d.status)}<span class="when tiny muted">${fmtAgo(d.updated_at)}</span></span>
    </a>`).join("");
}

document.addEventListener("click", ev => {
  const f = ev.target.closest("[data-filter]");
  if (f) {
    FILTER = f.dataset.filter;
    document.querySelectorAll("[data-filter]").forEach(b => {
      b.classList.toggle("on", b === f);
      b.setAttribute("aria-selected", String(b === f));
    });
    paintDeals();
  }
  if (ev.target.closest("[data-create]")) createDeal();
});

/* ------------------------------------------------------ create a deal -- */
function feeLine(a) {
  if (!a) return "";
  const pct = Number(a.fee_percent || 0);
  const net = Number(a.network_fee || 0);
  return `${pct ? `${pct}% escrow fee on release` : "No escrow fee"} · ${a.kind === "token"
    ? (net ? `${a.network_fee} ${a.symbol} flat network fee (gas covered)` : "gas covered")
    : "network fee at cost"} · ${a.confirmations} confirmations`;
}

async function createDeal() {
  const assets = CFG.assets || [];
  if (!assets.length) { toast("No coin is available right now. Try again later.", "error"); return; }
  let picked = assets[0].id;
  const result = await modal({
    title: "Open an escrow deal", wide: true,
    lead: "Describe the trade, pick the coin, and optionally reserve the seat for your partner. Nothing is paid until you both agree the amount.",
    html: `<label class="field"><span>What is being traded?</span>
        <textarea id="details" maxlength="2000" placeholder="e.g. Logo design, 3 revisions, delivered as SVG + PNG within 5 days"></textarea></label>
      <div class="field"><span>Coin and network</span>${coinGridHtml(assets, picked)}
        <span class="help" id="feeHelp">${esc(feeLine(assets[0]))}</span></div>
      <label class="field"><span>Invite your partner (optional)</span>
        <input id="invite" placeholder="@username or partner@example.com" autocomplete="off">
        <span class="help" id="inviteHelp">A @username reserves the seat — nobody else can join.</span></label>`,
    actions: [{ label: "Cancel", value: null, style: "btn-ghost" }, { label: "Create deal", value: 1, style: "btn-primary", submit: true }],
    onMount: root => {
      root.querySelectorAll("[data-coin]").forEach(btn => btn.addEventListener("click", () => {
        picked = btn.dataset.coin;
        root.querySelectorAll("[data-coin]").forEach(b => { b.classList.toggle("on", b === btn); b.setAttribute("aria-checked", String(b === btn)); });
        root.querySelector("#feeHelp").textContent = feeLine(ASSETS[picked]);
      }));
      const invite = root.querySelector("#invite");
      let timer;
      invite.addEventListener("input", () => {
        clearTimeout(timer);
        const q = invite.value.trim();
        const help = root.querySelector("#inviteHelp");
        if (!q || q.includes("@") && !q.startsWith("@")) { help.textContent = q ? "They get an email invite." : "A @username reserves the seat — nobody else can join."; return; }
        timer = setTimeout(async () => {
          try {
            const r = await api("/api/users/lookup?q=" + encodeURIComponent(q));
            help.innerHTML = r.found ? `✅ @${esc(r.username)} · ${r.deals_done} deals${r.rating ? ` · ${r.rating}★` : ""}` : "❌ No trader with that username.";
          } catch (e) { /* ignore */ }
        }, 350);
      });
    },
    onSubmit: async root => {
      const res = await api("/api/deals", { body: {
        details: root.querySelector("#details").value.trim(),
        invite: root.querySelector("#invite").value.trim(), asset: picked } });
      location.href = res.url;
      return true;
    },
  });
  return result;
}

function coinGridHtml(assets, picked) {
  return `<div class="coin-grid" role="radiogroup" aria-label="Coin and network">${assets.map(a => `
    <button type="button" class="coin-opt${a.id === picked ? " on" : ""}" role="radio" aria-checked="${a.id === picked}" data-coin="${esc(a.id)}">
      ${coinIcon(a, "lg")}<span class="stack-tight"><b>${esc(a.symbol)}</b><small>${esc(a.network_name)}${a.kind === "token" ? " · token" : ""}</small></span>
    </button>`).join("")}</div>`;
}

async function joinDeal() {
  await modal({
    title: "Join a deal",
    lead: "Paste the deal code or link your partner sent you.",
    html: `<label class="field"><span>Deal code</span><input id="code" class="mono" placeholder="${esc(CFG.deal_prefix || "CMM")}-12-ABCD…" autocomplete="off"></label>`,
    actions: [{ label: "Cancel", value: null, style: "btn-ghost" }, { label: "Open deal", value: 1, style: "btn-primary", submit: true }],
    onSubmit: async root => {
      let code = root.querySelector("#code").value.trim();
      const m = code.match(/\/deal\/([^/?#]+)/);
      if (m) code = decodeURIComponent(m[1]);
      if (!code) throw new Error("Enter the deal code.");
      await api(`/api/deals/${encodeURIComponent(code)}`);
      location.href = `/deal/${encodeURIComponent(code)}`;
      return true;
    },
  });
}

/* ------------------------------------------------------------ profile -- */
async function openProfile() {
  const [me, stats] = await Promise.all([api("/api/me"), api("/api/me/stats").catch(() => ({}))]);
  const u = me.user;
  const volume = Object.entries(stats.volume_by_coin || {});
  await modal({
    title: "Your profile", wide: true,
    html: `<div class="tabs" role="tablist"><button class="tab on" type="button" data-tab="p">Profile</button><button class="tab" type="button" data-tab="s">Settings</button></div>
      <div data-pane="p">
        <div class="row" style="gap:16px;margin-bottom:16px"><img class="avatar" src="${esc(u.avatar_url)}?t=${Date.now()}" alt="" style="width:64px;height:64px">
          <div><h3>@${esc(u.username)}</h3><div class="small muted">Member since ${fmtDate(u.created_at)}${u.rating ? ` · ${u.rating}★ from ${u.rating_count}` : ""}</div></div></div>
        <div class="grid grid-3">
          <div class="card flat stat"><div class="k">Completed</div><div class="v">${stats.completed ?? 0}</div></div>
          <div class="card flat stat"><div class="k">Volume</div><div class="v">${money(stats.volume_usd || 0)}</div></div>
          <div class="card flat stat"><div class="k">Success rate</div><div class="v">${stats.success_rate === null || stats.success_rate === undefined ? "—" : stats.success_rate + "%"}</div></div>
        </div>
        ${volume.length ? `<div style="margin-top:14px">${volume.map(([k, v]) => `<div class="kv"><span class="row" style="gap:8px">${coinIcon(k, "sm")}${esc(k)}</span><b class="mono">${esc(v)}</b></div>`).join("")}</div>` : ""}
      </div>
      <div data-pane="s" hidden>
        <form id="avatarForm" class="row" style="margin-bottom:16px"><img class="avatar" src="${esc(u.avatar_url)}" alt="" id="avatarImg" style="width:56px;height:56px">
          <label class="btn btn-sm">${icon("image", "sm")} Upload photo<input type="file" accept="image/*" id="avatarFile" class="sr-only"></label></form>
        <label class="field"><span>Username</span><input id="uname" value="${esc(u.username)}" maxlength="20" autocomplete="off"></label>
        <p class="small muted" style="margin-top:-6px">Backup contacts let a moderator reach you if you lose access to your email.</p>
        <div class="grid grid-3">
          <label class="field"><span>Telegram</span><input id="telegram" value="${esc(u.telegram)}" placeholder="@handle"></label>
          <label class="field"><span>Discord</span><input id="discord" value="${esc(u.discord)}" placeholder="name"></label>
          <label class="field"><span>Instagram</span><input id="instagram" value="${esc(u.instagram)}" placeholder="@handle"></label>
        </div>
        <button class="btn btn-primary" type="button" id="saveProfile">${icon("check")} Save</button>
      </div>`,
    actions: [{ label: "Close", value: null, style: "btn-ghost" }],
    onMount: root => {
      root.querySelectorAll("[data-tab]").forEach(t => t.addEventListener("click", () => {
        root.querySelectorAll("[data-tab]").forEach(x => x.classList.toggle("on", x === t));
        root.querySelectorAll("[data-pane]").forEach(p => { p.hidden = p.dataset.pane !== t.dataset.tab; });
      }));
      root.querySelector("#saveProfile").addEventListener("click", ev => busy(ev.currentTarget, async () => {
        const body = {};
        ["telegram", "discord", "instagram"].forEach(k => { body[k] = root.querySelector("#" + k).value.trim(); });
        const name = root.querySelector("#uname").value.trim();
        if (name && name !== u.username) body.username = name;
        await api("/api/me", { body });
        toast("Profile saved", "ok");
        if (body.username) setTimeout(() => location.reload(), 600);
      }, "Saving…"));
      root.querySelector("#avatarFile").addEventListener("change", async ev => {
        const file = ev.target.files[0];
        if (!file) return;
        const form = new FormData();
        form.append("photo", file);
        try {
          await api("/api/me/avatar", { method: "POST", body: form });
          root.querySelector("#avatarImg").src = `${u.avatar_url}?t=${Date.now()}`;
          toast("Photo updated", "ok");
        } catch (err) { toast(err.message, "error"); }
      });
    },
  });
  if (location.hash === "#profile") history.replaceState(null, "", location.pathname);
}

/* --------------------------------------------------------------- boot -- */
$("createBtn").addEventListener("click", createDeal);
$("joinBtn").addEventListener("click", joinDeal);
$("profileBtn").addEventListener("click", openProfile);
$("search").addEventListener("input", paintDeals);
if (location.hash === "#profile") openProfile();
if (location.hash === "#new") createDeal();
loadStats();
loadDeals();
setInterval(() => { if (!document.hidden) loadDeals(true); }, 20000);
document.addEventListener("visibilitychange", () => { if (!document.hidden) loadDeals(true); });
