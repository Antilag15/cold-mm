/* Shared client code, loaded on every page after window.CFG.
 *
 * No inline event handlers anywhere: behaviour is attached with
 * addEventListener / delegated data-attributes, which is what lets the
 * Content-Security-Policy forbid inline script entirely.
 */
"use strict";

const CFG = window.CFG || {};
const ASSETS = Object.fromEntries((CFG.assets || []).map(a => [a.id, a]));

/* ------------------------------------------------------------- escaping -- */
function esc(value) {
  return String(value === null || value === undefined ? "" : value)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
}

function icon(name, cls = "") {
  return `<svg class="i${cls ? " " + esc(cls) : ""}" aria-hidden="true"><use href="#i-${esc(name)}"></use></svg>`;
}

/* ------------------------------------------------------------------ api -- */
function csrfToken() {
  const meta = document.querySelector('meta[name="csrf-token"]');
  return meta ? meta.content : "";
}

function setCsrf(token) {
  const meta = document.querySelector('meta[name="csrf-token"]');
  if (meta && token) meta.content = token;
}

function csrfHeaders(extra = {}) {
  return Object.assign({ "X-CSRF-Token": csrfToken() }, extra);
}

/* JSON in, JSON out. Throws an Error carrying the server's friendly
   message; `err.code` / `err.status` for callers that branch on them. */
async function api(path, options = {}) {
  const opts = Object.assign({ headers: {}, credentials: "same-origin" }, options);
  opts.headers = csrfHeaders(opts.headers);
  if (opts.body !== undefined && !(opts.body instanceof FormData) && typeof opts.body !== "string") {
    opts.headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(opts.body);
  }
  if (opts.body !== undefined && !opts.method) opts.method = "POST";
  let res;
  try {
    res = await fetch(path, opts);
  } catch (e) {
    const err = new Error("You appear to be offline. Check your connection and try again.");
    err.status = 0;
    throw err;
  }
  let data = {};
  try { data = await res.json(); } catch (e) { data = {}; }
  if (data && data.csrf) setCsrf(data.csrf);
  if (!res.ok) {
    const err = new Error(data.error || `Something went wrong (${res.status}).`);
    err.status = res.status;
    err.code = data.code;
    err.data = data;
    if (res.status === 401 && !path.startsWith("/api/auth")) {
      setTimeout(() => { location.href = "/?next=" + encodeURIComponent(location.pathname); }, 900);
    }
    throw err;
  }
  return data;
}

/* Run `run` with the button showing a spinner; errors become a toast. */
async function busy(button, run, label) {
  if (button && button.classList.contains("is-busy")) return undefined;
  const original = button ? button.innerHTML : null;
  if (button) {
    button.classList.add("is-busy");
    button.disabled = true;
    button.innerHTML = `<span class="spin" aria-hidden="true"></span> ${esc(label || "Working…")}`;
  }
  try {
    return await run();
  } catch (err) {
    toast(err.message, "error");
    return undefined;
  } finally {
    if (button && button.isConnected) {
      button.classList.remove("is-busy");
      button.disabled = false;
      button.innerHTML = original;
    }
  }
}

/* --------------------------------------------------------------- toasts -- */
function toast(message, kind = "") {
  const host = document.getElementById("toasts");
  if (!host || !message) return;
  const el = document.createElement("div");
  el.className = "toast " + kind;
  el.setAttribute("role", kind === "error" ? "alert" : "status");
  const glyph = { ok: "check-circle", error: "alert", warn: "alert" }[kind] || "info";
  el.innerHTML = icon(glyph) + "<span></span>";
  el.lastChild.textContent = message;
  host.appendChild(el);
  while (host.children.length > 4) host.firstChild.remove();
  setTimeout(() => {
    el.classList.add("leaving");
    setTimeout(() => el.remove(), 260);
  }, kind === "error" ? 7000 : 4200);
}

/* ---------------------------------------------------------------- modal -- */
const overlays = [];
document.addEventListener("keydown", ev => {
  if (ev.key === "Escape" && overlays.length) overlays[overlays.length - 1].close(null);
});

/* modal({title, html, actions:[{label, value, style}], wide, onMount})
   resolves with the chosen action's value (null when dismissed).
   An action with `submit: true` validates via onSubmit(root) first. */
function modal({ title = "", lead = "", html = "", actions = [], wide = false, onMount, onSubmit } = {}) {
  return new Promise(resolve => {
    const back = document.createElement("div");
    back.className = "modal-back";
    const previous = document.activeElement;
    back.innerHTML = `<div class="modal${wide ? " wide" : ""}" role="dialog" aria-modal="true"
        aria-labelledby="modalTitle">
      ${title ? `<h2 id="modalTitle">${title}</h2>` : ""}
      ${lead ? `<p class="lead">${lead}</p>` : ""}
      <div class="modal-body">${html}</div>
      ${actions.length ? `<div class="modal-actions">${actions.map((a, i) =>
        `<button type="button" class="btn ${esc(a.style || "")}" data-i="${i}">${a.label}</button>`).join("")}</div>` : ""}
    </div>`;
    const root = back.querySelector(".modal");
    const entry = {
      close(value) {
        const idx = overlays.indexOf(entry);
        if (idx !== -1) overlays.splice(idx, 1);
        back.remove();
        if (previous && previous.focus) previous.focus();
        resolve(value);
      },
    };
    overlays.push(entry);
    back.addEventListener("mousedown", ev => { if (ev.target === back) entry.close(null); });
    root.querySelectorAll(".modal-actions [data-i]").forEach(btn => {
      btn.addEventListener("click", async () => {
        const action = actions[Number(btn.dataset.i)];
        if (action.submit && onSubmit) {
          const result = await busy(btn, () => onSubmit(root, action.value));
          if (result === undefined || result === false) return;
          entry.close(result);
          return;
        }
        entry.close(action.value);
      });
    });
    document.body.appendChild(back);
    if (onMount) onMount(root, value => entry.close(value));
    const focusable = root.querySelector("input, textarea, select, .modal-actions .btn:last-child");
    if (focusable) focusable.focus();
  });
}

function confirmDialog({ title, body, ok = "Confirm", style = "btn-primary", emoji = "" }) {
  return modal({
    title: (emoji ? `<span aria-hidden="true">${emoji}</span> ` : "") + esc(title),
    html: `<p class="dim">${body}</p>`,
    actions: [{ label: "Cancel", value: false, style: "btn-ghost" },
              { label: esc(ok), value: true, style }],
  });
}

/* ------------------------------------------------------------ coins UI -- */
const COIN_SYMBOL = { LTC: "c-ltc", ETH: "c-eth", SOL: "c-sol", USDT: "c-usdt", USDC: "c-usdc" };
const NETWORK_SYMBOL = { polygon: "n-polygon", bsc: "n-bsc", ethereum: "n-ethereum", solana: "n-solana", litecoin: "n-litecoin" };

function coinIcon(asset, size = "") {
  const a = typeof asset === "string" ? (ASSETS[asset] || { symbol: asset.split("-")[0] }) : (asset || {});
  const id = COIN_SYMBOL[a.symbol] || "c-ltc";
  const net = a.kind === "token" && NETWORK_SYMBOL[a.network]
    ? `<svg class="net" aria-hidden="true"><use href="#${NETWORK_SYMBOL[a.network]}"></use></svg>` : "";
  return `<span class="coin-mark"><svg class="coin ${esc(size)}" aria-hidden="true"><use href="#${id}"></use></svg>${net}</span>`;
}

function coinBadge(asset) {
  const a = typeof asset === "string" ? (ASSETS[asset] || { id: asset, symbol: asset, label: asset }) : asset;
  if (!a) return "";
  return `<span class="coin-badge">${coinIcon(a, "sm")} ${esc(a.symbol)}</span>`;
}

function networkBadge(asset) {
  const a = typeof asset === "string" ? ASSETS[asset] : asset;
  if (!a) return "";
  const sym = NETWORK_SYMBOL[a.network];
  return `<span class="net-badge">${sym ? `<svg class="coin sm" aria-hidden="true"><use href="#${sym}"></use></svg>` : ""}${esc(a.network_name)}</span>`;
}

/* ----------------------------------------------------------- formatting -- */
function money(value) {
  if (value === null || value === undefined || value === "") return "—";
  return "$" + Number(value).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}

function fmtTime(ts) {
  return new Date(ts * 1000).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
}

function fmtDate(ts) {
  return new Date(ts * 1000).toLocaleDateString([], { year: "numeric", month: "short", day: "numeric" });
}

function fmtAgo(ts) {
  if (!ts) return "—";
  const diff = Math.max(0, Date.now() / 1000 - ts);
  if (diff < 45) return "just now";
  if (diff < 3600) return Math.round(diff / 60) + "m ago";
  if (diff < 86400) return Math.round(diff / 3600) + "h ago";
  return Math.round(diff / 86400) + "d ago";
}

function fmtClock(seconds) {
  const s = Math.max(0, Math.floor(seconds));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const sec = String(s % 60).padStart(2, "0");
  return h ? `${h}:${String(m).padStart(2, "0")}:${sec}` : `${m}:${sec}`;
}

function shortAddr(address, keep = 8) {
  const a = String(address || "");
  return a.length > keep * 2 + 3 ? `${a.slice(0, keep)}…${a.slice(-keep)}` : a;
}

function fileSize(bytes) {
  if (bytes < 1024) return bytes + " B";
  if (bytes < 1048576) return Math.round(bytes / 1024) + " KB";
  return (bytes / 1048576).toFixed(1) + " MB";
}

/* status -> [label, tone, emoji] */
const STATUS = {
  awaiting_partner: ["Waiting for partner", "blue", "👥"],
  roles: ["Choosing roles", "blue", "🤝"],
  role_confirm: ["Confirming roles", "blue", "🤝"],
  tos: ["Agreeing terms", "blue", "📝"],
  amount: ["Agreeing amount", "blue", "💲"],
  awaiting_payment: ["Awaiting payment", "amber", "⏳"],
  confirming: ["Payment detected", "amber", "⏳"],
  funded: ["Funded", "green", "🔒"],
  release_confirm: ["Release pending", "amber", "🔓"],
  payout_address: ["Payout address", "amber", "💸"],
  paying: ["Sending payout", "cyan", "💸"],
  cancel_requested: ["Cancel requested", "amber", "↩️"],
  disputed: ["Disputed", "red", "⚠️"],
  completed: ["Released", "green", "✅"],
  refunded: ["Refunded", "blue", "↩️"],
  cancelled: ["Cancelled", "", "❌"],
  expired: ["Expired", "", "⌛"],
};

function statusBadge(status) {
  const [label, tone] = STATUS[status] || [status, ""];
  const live = ["awaiting_payment", "confirming", "paying"].includes(status) ? " pulse" : "";
  return `<span class="badge ${tone}${live}">${esc(label)}</span>`;
}

/* ------------------------------------------------------------ clipboard -- */
async function copyText(text, label = "Copied") {
  try {
    await navigator.clipboard.writeText(text);
  } catch (e) {
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.setAttribute("readonly", "");
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    try { document.execCommand("copy"); } catch (err) { /* nothing more to try */ }
    ta.remove();
  }
  toast(label, "ok");
}

document.addEventListener("click", ev => {
  const copy = ev.target.closest("[data-copy]");
  if (copy) {
    copyText(copy.getAttribute("data-copy"), copy.getAttribute("data-copy-label") || "Copied to clipboard");
    return;
  }
  const theme = ev.target.closest("[data-theme-toggle]");
  if (theme) {
    window.setTheme(document.documentElement.getAttribute("data-theme") === "light" ? "dark" : "light");
    return;
  }
  const out = ev.target.closest("[data-logout]");
  if (out) {
    ev.preventDefault();
    api("/api/auth/logout", { method: "POST" }).catch(() => {}).finally(() => { location.href = "/"; });
  }
});

/* --------------------------------------------------------------- nav UI -- */
function initNav() {
  const theme = document.documentElement.getAttribute("data-theme");
  document.querySelectorAll("[data-theme-toggle] use").forEach(use =>
    use.setAttribute("href", theme === "light" ? "#i-moon" : "#i-sun"));

  const toggle = document.getElementById("navToggle");
  const sheet = document.getElementById("navSheet");
  if (toggle && sheet) {
    const set = open => { sheet.hidden = !open; toggle.setAttribute("aria-expanded", String(open)); };
    toggle.addEventListener("click", () => set(sheet.hidden));
    sheet.querySelectorAll("a").forEach(a => a.addEventListener("click", () => set(false)));
    document.addEventListener("click", ev => {
      if (!sheet.hidden && !sheet.contains(ev.target) && !toggle.contains(ev.target)) set(false);
    });
  }
  initBell();
}

/* notifications bell */
function initBell() {
  const bell = document.getElementById("bell");
  if (!bell) return;
  const wrap = bell.parentElement;
  let open = null;

  const paintCount = n => {
    let dot = bell.querySelector(".dot");
    if (n > 0) {
      if (!dot) { dot = document.createElement("span"); dot.className = "dot"; bell.appendChild(dot); }
      dot.textContent = n > 9 ? "9+" : String(n);
      bell.setAttribute("aria-label", `Notifications, ${n} unread`);
    } else if (dot) {
      dot.remove();
      bell.setAttribute("aria-label", "Notifications");
    }
  };

  const refresh = () => api("/api/notifications").then(d => paintCount(d.unread)).catch(() => {});

  bell.addEventListener("click", async ev => {
    ev.stopPropagation();
    if (open) { open.remove(); open = null; return; }
    open = document.createElement("div");
    open.className = "popover";
    open.innerHTML = `<div class="popover-head"><b>Notifications</b>
      <button class="btn btn-ghost btn-sm" type="button" data-read-all>Mark all read</button></div>
      <div class="popover-list"><div class="skel line" style="margin:14px"></div></div>`;
    wrap.appendChild(open);
    try {
      const data = await api("/api/notifications");
      const list = open.querySelector(".popover-list");
      list.innerHTML = data.items.length ? data.items.map(n => `
        <a class="note-item${n.read ? "" : " unread"}" href="${n.deal ? "/deal/" + encodeURIComponent(n.deal) : "#"}">
          <b>${esc(n.title)}</b><span>${esc(n.body)}</span><time>${fmtAgo(n.created_at)}</time></a>`).join("")
        : `<div class="empty" style="padding:28px"><span class="muted">Nothing yet — updates about your deals appear here.</span></div>`;
      paintCount(data.unread);
    } catch (e) { /* keep the skeleton */ }
    open.querySelector("[data-read-all]").addEventListener("click", async () => {
      const d = await api("/api/notifications/read", { body: {} }).catch(() => null);
      if (d) { paintCount(d.unread); open.querySelectorAll(".unread").forEach(x => x.classList.remove("unread")); }
    });
  });
  document.addEventListener("click", ev => {
    if (open && !open.contains(ev.target)) { open.remove(); open = null; }
  });
  refresh();
  setInterval(() => { if (!document.hidden) refresh(); }, 60000);
}

/* reveal-on-scroll (landing) */
function initReveal() {
  const items = document.querySelectorAll(".reveal");
  if (!items.length) return;
  if (!("IntersectionObserver" in window)) { items.forEach(el => el.classList.add("in")); return; }
  const io = new IntersectionObserver(entries => entries.forEach(entry => {
    if (entry.isIntersecting) { entry.target.classList.add("in"); io.unobserve(entry.target); }
  }), { rootMargin: "0px 0px -8% 0px" });
  items.forEach(el => io.observe(el));
}

document.addEventListener("DOMContentLoaded", () => { initNav(); initReveal(); });
