/* Shared helpers. Loaded on every page, after window.CFG is set. */

const CFG = window.CFG || {};

async function api(path, options = {}) {
  const opts = Object.assign({ headers: {} }, options);
  if (opts.body !== undefined && typeof opts.body !== "string") {
    opts.headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(opts.body);
    opts.method = opts.method || "POST";
  }
  const res = await fetch(path, opts);
  let data = null;
  try { data = await res.json(); } catch (e) { data = {}; }
  if (!res.ok) {
    const err = new Error(data.error || `Request failed (${res.status})`);
    err.status = res.status;
    err.data = data;
    throw err;
  }
  return data;
}

/* Run an async action with the button showing a spinner, and always put the
   button back the way it was - every call site was repeating this by hand. */
async function withSpinner(button, label, run) {
  if (!button) return run();
  const original = button.innerHTML;
  button.disabled = true;
  button.innerHTML = `<span class="spin"></span> ${esc(label)}`;
  try {
    return await run();
  } catch (err) {
    toast(err.message, "error");
  } finally {
    button.disabled = false;
    button.innerHTML = original;
  }
}

/* An icon from the sprite in web/partials/icons.html (inlined in every page).
   Names are always ours, but they pass through esc() like everything else. */
function icon(name, cls = "") {
  return `<svg class="i${cls ? " " + esc(cls) : ""}" aria-hidden="true">` +
         `<use href="#i-${esc(name)}"></use></svg>`;
}

const TOAST_ICON = { ok: "check-circle", error: "alert" };

function toast(message, kind = "") {
  let host = document.getElementById("toasts");
  if (!host) {
    host = document.createElement("div");
    host.id = "toasts";
    document.body.appendChild(host);
  }
  const el = document.createElement("div");
  el.className = "toast " + kind;
  el.setAttribute("role", kind === "error" ? "alert" : "status");
  el.innerHTML = icon(TOAST_ICON[kind] || "info") + "<span></span>";
  el.lastChild.textContent = message;
  host.appendChild(el);
  setTimeout(() => el.remove(), kind === "error" ? 6000 : 3800);
}

function esc(value) {
  return String(value === null || value === undefined ? "" : value)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
}

/* A value written into an onclick="" is parsed twice - once as HTML, then as
   JavaScript. esc() only makes the first pass safe, so a quote that survives
   it lands inside the JS string literal and breaks the handler. This produces
   the literal itself, then escapes it for the attribute. */
function jsArg(value) {
  return esc(JSON.stringify(
    String(value === null || value === undefined ? "" : value)));
}

function prefersReducedMotion() {
  return window.matchMedia
    && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
}

function initial(name) {
  return (name || "?").trim().charAt(0).toUpperCase();
}

function fmtTime(ts) {
  const d = new Date(ts * 1000);
  return d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
}

function fmtDate(ts) {
  return new Date(ts * 1000).toLocaleDateString([], {
    year: "numeric", month: "long", day: "numeric" });
}

function fmtAgo(ts) {
  const diff = Math.max(0, Date.now() / 1000 - ts);
  if (diff < 60) return "just now";
  if (diff < 3600) return Math.floor(diff / 60) + "m ago";
  if (diff < 86400) return Math.floor(diff / 3600) + "h ago";
  return Math.floor(diff / 86400) + "d ago";
}

function money(value) {
  if (value === null || value === undefined) return "-";
  return "$" + Number(value).toLocaleString(undefined,
    { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}

/* The LTC rate, always with cents - "$62.3" read like a truncated number. */
function fmtRate(usd) {
  return "$" + Number(usd).toLocaleString(undefined,
    { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}

function fileSize(bytes) {
  if (bytes < 1024) return bytes + " B";
  if (bytes < 1048576) return Math.round(bytes / 1024) + " KB";
  return (bytes / 1048576).toFixed(1) + " MB";
}

/* Paint the shared nav price pill, if the page has one. */
function loadNavPrice() {
  const el = document.getElementById("price");
  if (!el) return;
  api("/api/price")
    .then(p => { el.textContent = p.usd ? `1 LTC = ${fmtRate(p.usd)}` : ""; })
    .catch(() => {});
}

async function copyText(text, label = "Copied") {
  try {
    await navigator.clipboard.writeText(text);
    toast(label, "ok");
  } catch (e) {
    const ta = document.createElement("textarea");
    ta.value = text;
    document.body.appendChild(ta);
    ta.select();
    document.execCommand("copy");
    ta.remove();
    toast(label, "ok");
  }
}

document.addEventListener("click", (ev) => {
  const btn = ev.target.closest("[data-copy]");
  if (btn) copyText(btn.getAttribute("data-copy"), "Copied to clipboard");
});

/* ---------------------------------------------------------------- overlays */
/* One Escape handler for the whole page instead of one per overlay: the old
   per-overlay listener was only removed when Escape closed it, so every modal
   dismissed by a click left its listener behind for the life of the page. */
const overlayStack = [];

function pushOverlay(node, onClose) {
  overlayStack.push({ node, onClose });
}

function closeTopOverlay() {
  const top = overlayStack.pop();
  if (top) top.onClose();
}

function dropOverlay(node) {
  const i = overlayStack.findIndex(o => o.node === node);
  if (i !== -1) overlayStack.splice(i, 1);
}

document.addEventListener("keydown", (ev) => {
  if (ev.key === "Escape" && overlayStack.length) closeTopOverlay();
});

function modal(html, onMount) {
  const back = document.createElement("div");
  back.className = "modal-back";
  back.setAttribute("role", "dialog");
  back.setAttribute("aria-modal", "true");
  back.innerHTML = `<div class="modal">${html}</div>`;

  const close = () => { dropOverlay(back); back.remove(); };
  back.addEventListener("click", (ev) => { if (ev.target === back) close(); });
  pushOverlay(back, close);

  document.body.appendChild(back);
  if (onMount) onMount(back.querySelector(".modal"), close);
  return back;
}

/* ------------------------------------------------------------------- nav */
/* Below 640px the desktop nav links are hidden; this is what replaces them. */
function initNavMenu() {
  const toggle = document.getElementById("navToggle");
  const sheet = document.getElementById("navSheet");
  if (!toggle || !sheet) return;

  const setOpen = (open) => {
    sheet.hidden = !open;
    toggle.setAttribute("aria-expanded", String(open));
    toggle.classList.toggle("on", open);
    toggle.setAttribute("aria-label", open ? "Close the menu" : "Open the menu");
  };

  toggle.onclick = () => setOpen(sheet.hidden);
  sheet.querySelectorAll("a").forEach(a => a.onclick = () => setOpen(false));
  document.addEventListener("click", (ev) => {
    if (!sheet.hidden && !sheet.contains(ev.target) && !toggle.contains(ev.target)) {
      setOpen(false);
    }
  });
  document.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape" && !sheet.hidden) setOpen(false);
  });
}

document.addEventListener("DOMContentLoaded", () => {
  const slot = document.getElementById("themeSlot");
  if (slot) slot.innerHTML = themeButton();
  initNavMenu();
  loadNavPrice();
});

/* --------------------------------------------------------------- statuses */
async function logout() {
  // Leave either way: a failed request must not strand someone on a page
  // they asked to sign out of.
  try { await api("/api/auth/logout", { method: "POST" }); } catch (e) { /* ignore */ }
  location.href = "/";
}

const STATUS_LABEL = {
  awaiting_partner: ["Waiting for partner", "grey"],
  roles: ["Choosing roles", "blue"],
  role_confirm: ["Confirming roles", "blue"],
  tos: ["Terms of service", "blue"],
  amount: ["Setting amount", "blue"],
  awaiting_payment: ["Awaiting payment", "amber"],
  confirming: ["Confirming on-chain", "amber"],
  funded: ["Funds secured", "green"],
  release_confirm: ["Release pending", "amber"],
  payout_address: ["Awaiting payout address", "amber"],
  paying: ["Sending payout", "amber"],
  cancel_requested: ["Cancellation requested", "amber"],
  disputed: ["Disputed", "red"],
  completed: ["Completed", "green"],
  refunded: ["Refunded", "grey"],
  cancelled: ["Cancelled", "grey"],
  expired: ["Expired", "grey"],
};

function statusBadge(status) {
  const [label, tone] = STATUS_LABEL[status] || [status, "grey"];
  return `<span class="badge ${tone}">${esc(label)}</span>`;
}
