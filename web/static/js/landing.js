/* Landing page: sign-in by email code, live stats, coins and fees. */
"use strict";

const $ = id => document.getElementById(id);
let email = "";
let resendAt = 0;

/* ------------------------------------------------------------- sign in -- */
function showCodeStep(show) {
  $("stepEmail").hidden = show;
  $("stepCode").hidden = !show;
  (show ? $("code") : $("email")).focus();
}

async function requestCode(button) {
  const res = await busy(button, () => api("/api/auth/request", { body: { email } }), "Sending…");
  if (!res) return;
  $("sentTo").textContent = email;
  resendAt = Date.now() + (res.resend_in || 10) * 1000;
  const dev = $("devCode");
  if (res.dev_code) {
    dev.classList.remove("hidden");
    dev.innerHTML = `<span class="emoji">🧪</span><div>${esc(res.notice || "")}<br>Your code: <b class="mono" style="font-size:18px;letter-spacing:.2em">${esc(res.dev_code)}</b></div>`;
  } else {
    dev.classList.add("hidden");
  }
  showCodeStep(true);
  toast(res.delivered ? "Check your inbox for the code." : "Code ready.", "ok");
}

$("stepEmail").addEventListener("submit", ev => {
  ev.preventDefault();
  email = $("email").value.trim();
  if (!/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(email)) { toast("Enter a valid email address.", "error"); $("email").focus(); return; }
  requestCode(ev.submitter || $("stepEmail").querySelector("button"));
});

$("stepCode").addEventListener("submit", async ev => {
  ev.preventDefault();
  const code = $("code").value.replace(/\D/g, "");
  if (code.length !== 6) { toast("Enter the 6-digit code.", "error"); return; }
  const res = await busy(ev.submitter || $("stepCode").querySelector("button[type=submit]"),
    () => api("/api/auth/verify", { body: { email, code } }), "Signing in…");
  if (!res) return;
  const next = new URLSearchParams(location.search).get("next");
  location.href = next && next.startsWith("/") && !next.startsWith("//") ? next : "/dashboard";
});

$("code").addEventListener("input", ev => {
  const digits = ev.target.value.replace(/\D/g, "").slice(0, 6);
  ev.target.value = digits;
  if (digits.length === 6) $("stepCode").requestSubmit();
});

$("changeEmail").addEventListener("click", ev => { ev.preventDefault(); showCodeStep(false); });

$("resend").addEventListener("click", ev => {
  ev.preventDefault();
  const wait = Math.ceil((resendAt - Date.now()) / 1000);
  if (wait > 0) { toast(`You can ask for a new code in ${wait}s.`); return; }
  requestCode(null);
});

setInterval(() => {
  const link = $("resend");
  const wait = Math.ceil((resendAt - Date.now()) / 1000);
  link.textContent = wait > 0 ? `Resend code in ${wait}s` : "Resend code";
}, 500);

/* --------------------------------------------------------------- stats -- */
function countUp(el, target, format) {
  if (!el) return;
  const reduce = window.matchMedia && matchMedia("(prefers-reduced-motion: reduce)").matches;
  if (reduce || !target) { el.textContent = format(target); return; }
  const start = performance.now();
  const step = now => {
    const t = Math.min((now - start) / 1100, 1);
    el.textContent = format(target * (1 - Math.pow(1 - t, 3)));
    if (t < 1) requestAnimationFrame(step);
  };
  requestAnimationFrame(step);
}

api("/api/stats").then(s => {
  countUp($("statDeals"), s.deals, v => Math.round(v).toLocaleString());
  countUp($("statVolume"), Number(s.volume_usd), v => "$" + Math.round(v).toLocaleString());
  countUp($("statUsers"), s.users, v => Math.round(v).toLocaleString());
}).catch(() => {});

/* ----------------------------------------------------- coins and fees -- */
const assets = CFG.assets || [];
$("coinCount").textContent = `${assets.length} coin${assets.length === 1 ? "" : "s"}`;
$("coinCards").innerHTML = assets.map(a => `
  <div class="card coin-card reveal">${coinIcon(a, "xl")}
    <div><b>${esc(a.name)} <span class="muted">${esc(a.symbol)}</span></b>
      <small>${esc(a.network_name)}${a.kind === "token" ? " · token" : ""} · ${esc(a.confirmations)} confirmations</small></div></div>`).join("")
  || `<p class="muted">Coins are being configured.</p>`;
document.querySelector("#feeTable tbody").innerHTML = assets.map(a => `
  <tr><td><span class="row" style="gap:10px">${coinIcon(a)}<b>${esc(a.symbol)}</b></span></td>
    <td>${networkBadge(a)}</td>
    <td>${Number(a.fee_percent) ? `${esc(a.fee_percent)}%` : "Free"}</td>
    <td>${a.kind === "token" ? (Number(a.network_fee) ? `${esc(a.network_fee)} ${esc(a.symbol)} flat` : "Covered") : "At cost"}</td>
    <td>${esc(a.confirmations)}</td></tr>`).join("");
document.querySelectorAll("#coinCards .reveal").forEach(el => el.classList.add("in"));
