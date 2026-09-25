/* The deal room.
 *
 *   header      code, status, coin + network, expiry timer
 *   stepper     Created → Awaiting payment → Payment detected → Funded → Released
 *   stage       the one thing to do now, drawn from deal.status + deal.actions
 *   chat        transcript + composer (text, screenshots, files)
 *   sidebar     amount & fees, parties, escrow address
 *
 * The server decides which actions exist; this file only draws them and
 * asks for confirmation before anything irreversible. Live updates arrive by
 * server-sent events with polling as the fallback.
 */
"use strict";

const CODE = window.DEAL_CODE;
const API = `/api/deals/${encodeURIComponent(CODE)}`;
const ME = window.ME || {};

let DEAL = null;
let lastStatus = null;
let lastEventId = 0;
let skew = 0;                        // server clock - local clock, seconds
const EVENTS = new Map();

const $ = id => document.getElementById(id);

/* ============================================================== actions == */
function actionOf(id) {
  return DEAL && (DEAL.actions || []).find(a => a.id === id);
}

async function send(action, data = {}, button = null, label = "") {
  const run = async () => {
    const res = await api(`${API}/action`, { body: Object.assign({ action, after: lastEventId }, data) });
    apply(res);
    return res;
  };
  return button ? busy(button, run, label) : run().catch(err => { toast(err.message, "error"); });
}

/* A generic button for a server action; confirm:true actions ask first. */
function actionButton(a, extraClass = "") {
  if (!a) return "";
  const style = { primary: "btn-primary", success: "btn-success", danger: "btn-danger", secondary: "" }[a.style] || "";
  const ico = ACTION_ICON[a.id];
  return `<button class="btn ${style} ${extraClass}" type="button" data-act="${esc(a.id)}">${ico ? icon(ico) : ""}${esc(a.label)}</button>`;
}

const ACTION_ICON = {
  "deal.join": "log-in", "deal.cancel": "x", "role.reset": "refresh", "roles.correct": "check",
  "roles.incorrect": "x", "tos.skip": "arrow-right", "tos.accept": "check", "tos.reject": "x",
  "amount.correct": "check", "amount.incorrect": "x", "payment.scan": "refresh", "dev.fund": "zap",
  "release.request": "unlock", "release.back": "arrow-left", "release.final": "send",
  "cancel.approve": "undo", "cancel.withdraw": "refresh", "payout.confirm": "send",
  "dispute.open": "flag", "rate": "star", "admin.release": "send", "admin.refund": "undo",
  "admin.dismiss": "shield",
};

const CONFIRM_COPY = {
  "deal.cancel": d => d.status === "funded" || d.status === "confirming"
    ? { title: "Ask for a refund?", body: "The other trader has to agree (or a moderator decides). The funds stay in escrow until then.", ok: "Request refund", style: "btn-danger", emoji: "↩️" }
    : { title: "Cancel this deal?", body: d.deposit_address
        ? "The invoice is cancelled. If a payment is already on its way, it is still detected and frozen for a moderator to return."
        : "The ticket is closed for both of you.", ok: "Cancel deal", style: "btn-danger", emoji: "❌" },
  "release.request": d => ({ title: "Release the funds?", body: `Only continue if you have received everything that was agreed. You will confirm once more on the next step.`, ok: "Continue", style: "btn-primary", emoji: "🔓" }),
  "release.final": d => ({ title: "Final confirmation", body: `${payoutSentence(d)} goes to ${mention(d.receiver && d.receiver.username)}. <b>This cannot be reversed.</b>`, ok: "Release funds", style: "btn-success", emoji: "💸" }),
  "cancel.approve": () => ({ title: "Agree to cancel and refund?", body: "The funds go back to the buyer. This cannot be reversed once sent.", ok: "Agree to refund", style: "btn-danger", emoji: "↩️" }),
  "payout.confirm": d => ({ title: "Send the payout?", body: `Funds go to <code class="chip long">${esc(d.payout_address)}</code> on <b>${esc(d.network_name)}</b>. Double-check it — a transfer cannot be reversed.`, ok: "Yes, send it", style: "btn-success", emoji: "💸" }),
};

document.addEventListener("click", async ev => {
  const btn = ev.target.closest("[data-act]");
  if (!btn || !DEAL) return;
  const id = btn.dataset.act;
  const a = actionOf(id);
  if (!a) return;
  if (a.kind === "reason") return reasonDialog(a, btn);
  if (a.kind === "rating") return ratingDialog(a);
  if (a.kind === "admin_address") return adminDialog(a, btn);
  if (a.kind === "excess") return excessDialog(a, btn);
  if (a.kind === "asset") return coinDialog(btn);
  if (a.confirm) {
    const copy = (CONFIRM_COPY[id] || (() => ({ title: a.label, body: "Are you sure?", ok: a.label })))(DEAL);
    if (!(await confirmDialog(copy))) return;
  }
  send(id, {}, btn);
});

/* ---------------------------------------------------------- dialogs -- */
async function reasonDialog(a, btn) {
  const isDispute = a.id === "dispute.open";
  const result = await modal({
    title: isDispute ? "⚠️ Contact a moderator" : esc(a.label),
    lead: isDispute ? "The funds are frozen until a moderator reviews the deal. Explain what went wrong — they read this and the whole chat." : "",
    html: `<label class="field"><span>${isDispute ? "What happened?" : "Note"}</span>
      <textarea id="reason" maxlength="1000" placeholder="${isDispute ? disputeHint() : ""}"></textarea></label>`,
    actions: [{ label: "Cancel", value: null, style: "btn-ghost" },
              { label: isDispute ? "Open dispute" : "Submit", value: "go", style: isDispute ? "btn-danger" : "btn-primary", submit: true }],
    onSubmit: async root => {
      const reason = root.querySelector("#reason").value.trim();
      await api(`${API}/action`, { body: { action: a.id, reason, after: lastEventId } }).then(apply);
      return true;
    },
  });
  if (result && isDispute) toast("A moderator has been notified.", "ok");
}

function disputeHint() {
  const role = DEAL && DEAL.viewer && DEAL.viewer.role;
  if (role === "sender") return "e.g. I paid but the seller has not delivered what we agreed…";
  if (role === "receiver") return "e.g. I delivered everything but the buyer will not release…";
  return "What went wrong?";
}

async function ratingDialog(a) {
  let stars = Number(a && a.value) || 5;
  await modal({
    title: "⭐ Rate this deal",
    lead: "Your rating shows on the other trader's profile.",
    html: `<div class="stars" id="stars" role="radiogroup" aria-label="Rating">
        ${[1, 2, 3, 4, 5].map(n => `<button type="button" class="star" role="radio" data-n="${n}" aria-label="${n} star${n > 1 ? "s" : ""}">★</button>`).join("")}
        <span class="small muted" id="starsLabel"></span>
      </div>
      <label class="field"><span>Comment (optional)</span><textarea id="comment" maxlength="500"></textarea></label>`,
    actions: [{ label: "Cancel", value: null, style: "btn-ghost" }, { label: "Submit rating", value: 1, style: "btn-primary", submit: true }],
    onMount: root => {
      const words = ["", "Poor", "Fair", "Good", "Very good", "Excellent"];
      const buttons = [...root.querySelectorAll("[data-n]")];
      const paint = (shown = stars) => {
        buttons.forEach(b => {
          const n = Number(b.dataset.n);
          b.classList.toggle("on", n <= shown);
          b.setAttribute("aria-checked", String(n === stars));
          b.tabIndex = n === stars ? 0 : -1;
        });
        root.querySelector("#starsLabel").textContent = words[shown];
      };
      buttons.forEach(b => {
        b.addEventListener("click", () => { stars = Number(b.dataset.n); paint(); });
        b.addEventListener("mouseenter", () => paint(Number(b.dataset.n)));
        b.addEventListener("mouseleave", () => paint());
        b.addEventListener("keydown", ev => {
          const step = { ArrowRight: 1, ArrowUp: 1, ArrowLeft: -1, ArrowDown: -1 }[ev.key];
          if (!step) return;
          ev.preventDefault();
          stars = Math.min(5, Math.max(1, stars + step));
          paint();
          buttons[stars - 1].focus();
        });
      });
      paint();
    },
    onSubmit: async root => {
      await api(`${API}/action`, { body: { action: "rate", stars, comment: root.querySelector("#comment").value, after: lastEventId } }).then(apply);
      toast("Thanks for rating!", "ok");
      return true;
    },
  });
}

async function adminDialog(a) {
  const release = a.id === "admin.release";
  await modal({
    title: release ? "Force release to the seller" : "Force refund to the buyer",
    lead: "Leave the address empty to ask the recipient for theirs, or enter one to send immediately.",
    html: `<label class="field"><span>${esc(DEAL.asset.symbol)} address on ${esc(DEAL.network_name)} (optional)</span>
      <input id="addr" class="mono" spellcheck="false" autocomplete="off"></label>`,
    actions: [{ label: "Cancel", value: null, style: "btn-ghost" },
              { label: release ? "Release" : "Refund", value: 1, style: release ? "btn-success" : "btn-danger", submit: true }],
    onSubmit: async root => {
      await api(`${API}/action`, { body: { action: a.id, address: root.querySelector("#addr").value.trim(), after: lastEventId } }).then(apply);
      return true;
    },
  });
}

async function excessDialog(a) {
  let choice = "receiver";
  await modal({
    title: "💸 Final confirmation",
    lead: `You sent <b>${esc(a.excess)} ${esc(a.symbol)}</b> more than the invoice. Choose where the extra goes, then release. <b>This cannot be reversed.</b>`,
    html: `<div class="choices" style="margin-bottom:14px">
        <button type="button" class="choice on" data-choice="receiver"><span class="title">🎁 Seller keeps it</span><span class="desc">Everything goes to the seller.</span></button>
        <button type="button" class="choice" data-choice="return"><span class="title">↩️ Return it to me</span><span class="desc">The extra comes back to your address.</span></button>
      </div>
      <label class="field hidden" id="retField"><span>Your ${esc(a.symbol)} address on ${esc(a.network)}</span>
        <input id="retAddr" class="mono" spellcheck="false" autocomplete="off"></label>`,
    actions: [{ label: "Cancel", value: null, style: "btn-ghost" }, { label: "Release funds", value: 1, style: "btn-success", submit: true }],
    onMount: root => root.querySelectorAll("[data-choice]").forEach(b => b.addEventListener("click", () => {
      choice = b.dataset.choice;
      root.querySelectorAll("[data-choice]").forEach(x => x.classList.toggle("on", x === b));
      root.querySelector("#retField").classList.toggle("hidden", choice !== "return");
    })),
    onSubmit: async root => {
      await api(`${API}/action`, { body: { action: "release.final", excess: choice,
        excess_address: root.querySelector("#retAddr").value.trim(), after: lastEventId } }).then(apply);
      return true;
    },
  });
}

async function coinDialog() {
  const assets = CFG.assets || [];
  let picked = DEAL.asset && DEAL.asset.id;
  await modal({
    title: "Choose the coin and network", wide: true,
    lead: "Both of you confirm the amount again after a change. Stablecoins are invoiced 1:1 with USD.",
    html: coinGrid(assets, picked),
    actions: [{ label: "Cancel", value: null, style: "btn-ghost" }, { label: "Use this coin", value: 1, style: "btn-primary", submit: true }],
    onMount: root => bindCoinGrid(root, id => { picked = id; }),
    onSubmit: async () => {
      await api(`${API}/action`, { body: { action: "asset.set", asset: picked, after: lastEventId } }).then(apply);
      return true;
    },
  });
}

function coinGrid(assets, picked) {
  return `<div class="coin-grid" role="radiogroup" aria-label="Coin">${assets.map(a => `
    <button type="button" class="coin-opt${a.id === picked ? " on" : ""}" role="radio" aria-checked="${a.id === picked}" data-coin="${esc(a.id)}">
      ${coinIcon(a, "lg")}<span class="stack-tight"><b>${esc(a.symbol)}</b><small>${esc(a.network_name)}</small></span>
    </button>`).join("")}</div>`;
}

function bindCoinGrid(root, onPick) {
  root.querySelectorAll("[data-coin]").forEach(btn => btn.addEventListener("click", () => {
    root.querySelectorAll("[data-coin]").forEach(b => { b.classList.toggle("on", b === btn); b.setAttribute("aria-checked", String(b === btn)); });
    onPick(btn.dataset.coin);
  }));
}

/* ============================================================== header == */
function renderHead(d) {
  const timerTarget = d.status === "awaiting_payment" ? d.invoice_expires_at
    : (d.phase === "created" ? d.expires_at : null);
  const timerLabel = d.status === "awaiting_payment" ? "quote expires in" : "idle ticket closes in";
  paint($("dealHead"), `
    <h1>${esc(d.code)}</h1>
    <div class="sub">${statusBadge(d.status)}
      ${d.asset ? coinBadge(d.asset) + networkBadge(d.asset) : ""}
      ${timerTarget ? `<span class="timer" title="${timerLabel}">${icon("clock", "sm")}<span data-countdown="${timerTarget}">—</span></span>` : ""}
    </div>
    <span class="spacer"></span>
    <button class="btn btn-sm" type="button" data-copy="${esc(location.origin + "/deal/" + d.code)}" data-copy-label="Invite link copied">${icon("copy", "sm")} Copy link</button>`);
}

function renderStepper(d) {
  const labels = ["Created", "Awaiting payment", "Payment detected", "Funded", "Released"];
  const order = { created: 0, awaiting_payment: 1, confirming: 2, funded: 3, released: 4 };
  const done = ["completed", "refunded"].includes(d.status);
  let at = order[d.phase];
  let reached = -1;                             // steps up to here are ✓
  let endLabel = "Released";
  let endState = "";
  if (at === undefined) {                       // refunded / cancelled / expired / disputed
    endLabel = { refunded: "Refunded", cancelled: "Cancelled", expired: "Expired", disputed: "Disputed" }[d.phase] || d.phase;
    reached = d.funded ? 3 : d.received ? 2 : d.deposit_address ? 1 : 0;
    endState = d.phase === "refunded" ? "done" : "bad";
    at = 4;
  }
  paint($("stepper"), labels.map((label, i) => {
    const last = i === 4;
    const text = last ? endLabel : label;
    let state = "";
    if (done || i < at && reached < 0 || i <= reached) state = "done";
    else if (last && endState) state = endState;
    else if (i === at && reached < 0) state = "now";
    const mark = state === "done" ? "✓" : state === "bad" ? "!" : i + 1;
    const current = state === "now" || (last && state === "bad");
    return `<li class="step ${state}" ${current ? 'aria-current="step"' : ""}><span class="dot">${mark}</span><span class="label">${esc(text)}</span></li>`;
  }).join(""));
}

/* =============================================================== stage == */
/* Repaint the stage only when what it shows has changed: a live update
   must not wipe a half-typed address or restart the scanning animation.
   Typed values and focus survive a repaint of the same stage. */
let stageHtml = "";
/* Replace an element's HTML only when it changed: avoids re-fetching
   avatars and restarting animations on every refresh. */
function paint(el, html) {
  if (!el || el._html === html) return false;
  el._html = html;
  el.innerHTML = html;
  return true;
}

function stage(html) {
  const el = $("stage");
  if (html === stageHtml) return;
  stageHtml = html;
  const statusChanged = el.dataset.status !== DEAL.status;
  const values = {};
  el.querySelectorAll("input[id], textarea[id]").forEach(i => { values[i.id] = i.value; });
  const focused = el.contains(document.activeElement) ? document.activeElement.id : "";
  el.dataset.status = DEAL.status;
  el.innerHTML = statusChanged ? `<div class="stage-enter">${html}</div>` : html;
  if (!statusChanged) {
    Object.entries(values).forEach(([id, value]) => {
      const input = document.getElementById(id);
      if (input && value) input.value = value;
    });
    if (focused && document.getElementById(focused)) document.getElementById(focused).focus();
  }
  tick();
}

/* stage() skips repaints that change nothing, so a form can survive many
   renders: bind its listeners only the first time we see it. */
function fresh(el) {
  if (!el || el.dataset.bound) return null;
  el.dataset.bound = "1";
  return el;
}

function title(emoji, text) {
  return `<h2 class="stage-title"><span class="emoji" aria-hidden="true">${emoji}</span>${text}</h2>`;
}

function otherActions(d, handled) {
  const rest = (d.actions || []).filter(a => !handled.includes(a.id));
  return rest.length ? `<div class="stage-actions">${rest.map(a => actionButton(a)).join("")}</div>` : "";
}

function renderStage(d) {
  if (d.preview) return renderPreview(d);
  const fn = STAGES[d.status] || STAGES._default;
  fn(d);
  if (d.status !== lastStatus && lastStatus !== null) celebrate(d.status);
  lastStatus = d.status;
}

const STAGES = {
  awaiting_partner(d) {
    const invite = actionOf("deal.invite");
    stage(`${title("👥", "Invite your trading partner")}
      <p class="stage-lead">Share the link, or reserve the seat for a specific trader by <b>@username</b> — then only they can join.</p>
      <div class="copy-row"><span class="label">Invite link</span>
        <div class="copy-field"><code>${esc(location.origin + "/deal/" + d.code)}</code>
          <button class="btn btn-sm" type="button" data-copy="${esc(location.origin + "/deal/" + d.code)}">${icon("copy", "sm")} Copy</button></div></div>
      ${invite ? `<form class="row" id="inviteForm" style="align-items:flex-end">
          <label class="field" style="flex:1;margin:0"><span>Reserve for @username or email</span>
            <input id="inviteWho" value="${esc(invite.value || "")}" placeholder="@username or friend@example.com" autocomplete="off"></label>
          <button class="btn btn-primary" type="submit">${icon("mail")} ${esc(invite.label)}</button></form>` : ""}
      ${d.invited ? `<div class="alert info" style="margin-top:14px">${icon("lock")}<div>Reserved for ${mention(d.invited.username)} — nobody else can take the seat.</div></div>` : ""}
      ${coinPanel(d)}
      ${otherActions(d, ["deal.invite", "asset.set"])}`);
    const form = fresh($("inviteForm"));
    if (form) form.addEventListener("submit", ev => {
      ev.preventDefault();
      send("deal.invite", { who: $("inviteWho").value.trim() }, form.querySelector("button"), "Inviting…")
        .then(res => { if (res) toast("Invite sent", "ok"); });
    });
  },

  roles(d) {
    const picks = d.role_picks || {};
    const mine = picks[String(d.viewer.id)];
    const other = Object.entries(picks).find(([k]) => k !== String(d.viewer.id));
    stage(`${title("🤝", "Who is paying?")}
      <p class="stage-lead">The <b>buyer</b> sends the money into escrow. The <b>seller</b> delivers and gets paid. Pick your side — you both confirm next.</p>
      <div class="choices">
        <button class="choice${mine === "sending" ? " on" : ""}" type="button" data-act="role.sending">
          <span class="title">${icon("arrow-up-right")} I'm the buyer</span><span class="desc">I send the crypto into escrow and release it when I receive what I paid for.</span></button>
        <button class="choice${mine === "receiving" ? " on" : ""}" type="button" data-act="role.receiving">
          <span class="title">${icon("inbox")} I'm the seller</span><span class="desc">I deliver the goods or service and receive the crypto on release.</span></button>
      </div>
      ${other ? `<p class="small muted" style="margin-top:12px">Your partner chose <b>${other[1] === "sending" ? "buyer" : "seller"}</b>.</p>` : ""}
      ${otherActions(d, ["role.sending", "role.receiving"])}`);
  },

  role_confirm(d) {
    stage(`${title("🤝", "Confirm the roles")}
      <div class="grid grid-2">
        <div class="card flat pad-sm"><div class="small muted">Buyer (pays)</div><b>${mention(d.sender && d.sender.username)}</b></div>
        <div class="card flat pad-sm"><div class="small muted">Seller (delivers)</div><b>${mention(d.receiver && d.receiver.username)}</b></div>
      </div>
      ${(d.actions || []).some(a => a.id === "roles.correct") ? "" : `<p class="small muted" style="margin-top:12px">⏳ Waiting for your partner to confirm…</p>`}
      ${otherActions(d, [])}`);
  },

  tos(d) {
    const edit = actionOf("tos.set");
    const sellerAccepted = !!(d.receiver && (d.tos_accepts || {})[String(d.receiver.id)]);
    stage(`${title("📝", "Agree the terms")}
      <p class="stage-lead">The seller describes exactly what is delivered, when and how. The buyer accepts or asks for changes. A moderator uses these terms in a dispute.</p>
      ${d.tos_text ? `<div class="card flat pad-sm" style="white-space:pre-wrap;margin-bottom:12px">${esc(d.tos_text)}</div>`
                   : `<div class="alert info">${icon("file")}<div>${sellerAccepted
                       ? `The seller chose the site's <a href="/tos" target="_blank" rel="noopener">default terms</a>.`
                       : `No custom terms yet — the site's <a href="/tos" target="_blank" rel="noopener">default terms</a> apply if the seller skips.`}</div></div>`}
      ${(d.tos_accepts || {})[String(d.viewer.id)] ? `<p class="small muted" style="margin-top:12px">✅ You accepted these terms · ⏳ waiting for your partner…</p>` : ""}
      ${edit ? `<form id="tosForm" style="margin-top:14px"><label class="field"><span>${esc(edit.label)} <span class="muted">(${esc(edit.hint || "")})</span></span>
          <textarea id="tosText" maxlength="4000" placeholder="${esc(edit.placeholder || "")}">${esc(edit.value || "")}</textarea></label>
          <button class="btn btn-primary" type="submit">${icon("file")} Save terms</button></form>` : ""}
      ${otherActions(d, ["tos.set"])}`);
    const form = fresh($("tosForm"));
    if (form) form.addEventListener("submit", ev => {
      ev.preventDefault();
      send("tos.set", { text: $("tosText").value }, form.querySelector("button"), "Saving…");
    });
  },

  amount(d) {
    const propose = actionOf("amount.propose");
    const asset = d.asset || {};
    stage(`${title("💲", "Agree the amount and coin")}
      <p class="stage-lead">The buyer states the price in USD; ${asset.stable
        ? `${esc(asset.symbol)} is invoiced 1:1 with it`
        : `it is converted to ${esc(asset.symbol)} at the live rate when the invoice is issued`}. Both confirm.</p>
      ${coinPanel(d)}
      ${propose ? `<form id="amountForm" class="row" style="align-items:flex-end;margin-top:14px">
          <label class="field" style="flex:1;min-width:200px;margin:0"><span>Amount in USD</span>
            <span class="input-group"><span class="prefix">$</span><input id="usd" class="input has-prefix" inputmode="decimal"
              placeholder="100.00" autocomplete="off" aria-describedby="usdHint"></span></label>
          <button class="btn btn-primary" type="submit">${icon("dollar")} State amount</button></form>
          <p class="small muted" id="usdHint" style="margin-top:8px">Between ${money(CFG.min_deal_usd)} and ${money(CFG.max_deal_usd)}${asset.min_usd ? ` (${esc(asset.symbol)} minimum ${money(asset.min_usd)})` : ""}.</p>`
        : d.amount_usd ? `<div class="card flat pad-sm" style="margin-top:14px"><div class="small muted">Agreed price</div>
            <div class="row" style="justify-content:space-between"><b style="font:700 26px var(--mono)">${money(d.amount_usd)}</b>
            <span class="dim">${d.amount_estimate ? `${asset.stable ? "=" : "≈"} ${esc(d.amount_estimate)} ${esc(asset.symbol)}${asset.stable ? "" : " now"}` : ""}</span></div></div>`
        : `<p class="muted" style="margin-top:14px">⏳ Waiting for the buyer to state the amount…</p>`}
      ${d.amount_usd && (d.amount_confirms || {})[String(d.viewer.id)]
        ? `<p class="small muted" style="margin-top:12px">✅ You confirmed this amount · ⏳ waiting for your partner…</p>` : ""}
      ${feeBox(d)}
      ${otherActions(d, ["amount.propose", "asset.set"])}`);
    const form = fresh($("amountForm"));
    if (form) form.addEventListener("submit", ev => {
      ev.preventDefault();
      send("amount.propose", { amount: $("usd").value.trim() }, form.querySelector("button"), "Saving…");
    });
  },

  awaiting_payment(d) { paymentStage(d, false); },
  confirming(d) { paymentStage(d, true); },

  funded(d) {
    stage(`${success("Funds secured in escrow", `<b>${esc(d.funded)} ${esc(d.asset.symbol)}</b> is locked at the escrow address. 🔒`)}
      <div class="alert info" style="margin-top:16px">${icon("info")}<div>${d.viewer.role === "receiver"
        ? `<b>Seller:</b> deliver now. The buyer releases the funds once they have received everything.`
        : d.viewer.role === "sender" ? `<b>Buyer:</b> wait until you have received everything as agreed, then release.`
        : "Waiting for delivery and release."}</div></div>
      ${d.overpaid ? `<div class="alert warn" style="margin-top:10px"><span class="emoji">⚠️</span><div>${esc(d.overpaid)} ${esc(d.asset.symbol)} more than the invoice was paid. The buyer decides where it goes at release.</div></div>` : ""}
      ${otherActions(d, [])}`);
  },

  release_confirm(d) {
    const final = actionOf("release.final");
    stage(`${title("🔓", "Confirm the release")}
      <p class="stage-lead">${final ? "Last step. Once you confirm, the seller enters their address and the payout is sent — it cannot be undone."
                                    : "⏳ The buyer is confirming the release."}</p>
      ${otherActions(d, [])}`);
  },

  payout_address(d) {
    const input = actionOf("payout.address");
    const isRefund = d.action === "refund";
    stage(`${title("💸", isRefund ? "Where should the refund go?" : "Where should we send the funds?")}
      ${input ? `<p class="stage-lead">Paste your <b>${esc(d.asset.symbol)}</b> address on <b>${esc(d.network_name)}</b>. It is checked for the right network before anything is sent.</p>
        <form id="addrForm"><label class="field" id="addrField"><span>${esc(input.label)}</span>
          <input id="payoutAddr" class="mono" value="${esc(d.payout_address || "")}" spellcheck="false" autocomplete="off"
            placeholder="${esc(addressPlaceholder(d.asset))}" aria-describedby="addrHelp"></label>
          <p class="help small muted" id="addrHelp">${esc(networkWarning(d.asset))}</p>
          <div class="row" style="margin-top:10px"><button class="btn" type="submit">${icon("check")} Check &amp; save address</button>
          ${actionButton(actionOf("payout.confirm"))}</div></form>`
        : `<p class="stage-lead">⏳ Waiting for ${mention((isRefund ? d.sender : d.receiver || {}).username)} to enter their address.</p>`}
      ${d.payout_address && !input ? `<div class="copy-field" style="margin-top:10px"><code>${esc(d.payout_address)}</code></div>` : ""}
      ${otherActions(d, ["payout.address", "payout.confirm"])}`);
    const form = fresh($("addrForm"));
    if (!form) return;
    const field = $("payoutAddr");
    const help = $("addrHelp");
    const hint = help.textContent;
    const mark = (state, text) => {
      $("addrField").classList.toggle("invalid", state === "bad");
      $("addrField").classList.toggle("valid", state === "ok");
      field.setAttribute("aria-invalid", String(state === "bad"));
      help.classList.toggle("bad-text", state === "bad");
      help.textContent = text;
    };
    field.addEventListener("input", () => { if (help.textContent !== hint) mark("", hint); });
    form.addEventListener("submit", ev => {
      ev.preventDefault();
      const problem = addressProblem(DEAL.asset || {}, field.value.trim());
      if (problem) { mark("bad", `❌ ${problem}`); field.focus(); return; }
      busy(form.querySelector("button[type=submit]"), async () => {
        try {
          const res = await api(`${API}/action`, { body: { action: "payout.address", after: lastEventId, address: field.value.trim() } });
          apply(res);
          if (res && res.payout_address) toast("Address valid ✓ — now confirm to get paid.", "ok");
        } catch (err) {
          mark("bad", `❌ ${err.message}`);
          field.focus();
        }
      }, "Checking…");
    });
  },

  paying(d) {
    stage(`${title("💸", "Sending the payout")}
      <p class="stage-lead">The transaction is being signed and broadcast${d.asset.kind === "token" ? " (tokens first get a small gas top-up)" : ""}. This usually takes under a minute.</p>
      <div class="sending"><span class="spin"></span><span class="track"></span><span class="small muted">${esc(payoutProgress(d.payout_job))}</span></div>
      <p class="small muted" style="margin-top:12px">To <code class="chip">${esc(shortAddr(d.payout_address, 10))}</code> on ${esc(d.network_name)}</p>`);
  },

  completed(d) {
    stage(`${success("Funds released 💸", `<b>${esc(d.payout)} ${esc(d.asset.symbol)}</b> was sent to the seller.`)}
      ${payoutFacts(d)}
      ${otherActions(d, [])}`);
  },

  refunded(d) {
    stage(`${success("Refund sent ↩️", `<b>${esc(d.payout)} ${esc(d.asset.symbol)}</b> was returned to the buyer.`)}
      ${payoutFacts(d)}
      ${otherActions(d, [])}`);
  },

  cancel_requested(d) {
    const who = Object.keys(d.cancel_requests || {});
    const mine = who.includes(String(d.viewer.id));
    stage(`${title("↩️", "Cancellation requested")}
      <p class="stage-lead">${mine ? "You asked to cancel. The other trader must agree, or a moderator decides. The funds stay in escrow."
                                   : "Your partner asked to cancel and refund the buyer. Agree, or contact a moderator if you disagree."}</p>
      ${otherActions(d, [])}`);
  },

  disputed(d) {
    stage(`<div class="state-icon warn" aria-hidden="true">⚠️</div>
      <h2 class="center" style="margin-bottom:6px">${d.late_payment ? "Payment arrived after the deal closed" : "Under review by a moderator"}</h2>
      <p class="center dim" style="max-width:60ch;margin:0 auto 14px">Funds are frozen until a moderator decides. Add any evidence (screenshots, files) in the chat below.</p>
      ${d.dispute_reason ? `<div class="alert warn"><span class="emoji">📝</span><div>${esc(d.dispute_reason)}</div></div>` : ""}
      ${otherActions(d, [])}`);
  },

  cancelled(d) {
    stage(`<div class="state-icon bad" aria-hidden="true">❌</div>
      <h2 class="center" style="margin-bottom:6px">Deal cancelled</h2>
      <p class="center dim" style="max-width:60ch;margin:0 auto">${d.deposit_address
        ? "The escrow address is still watched for a while — if a payment arrives late it is frozen for a moderator to return. Do not send anything now."
        : "Nothing was paid. You can open a new deal from your dashboard."}</p>`);
  },

  expired(d) {
    stage(`<div class="state-icon bad" aria-hidden="true">⌛</div>
      <h2 class="center" style="margin-bottom:6px">${d.deposit_address ? "Invoice expired" : "Ticket expired"}</h2>
      <p class="center dim" style="max-width:60ch;margin:0 auto">${d.deposit_address
        ? "No payment arrived before the quote ran out. <b>Do not send anything to the old address.</b> A late payment is still detected and returned by a moderator."
        : "The deal was idle for too long. Open a new one from your dashboard."}</p>`);
  },

  _default(d) { stage(`${title("ℹ️", esc((STATUS[d.status] || [d.status])[0]))}${otherActions(d, [])}`); },
};

function renderPreview(d) {
  stageHtml = "";
  $("stage").innerHTML = `<div class="stage-enter">${title("👋", "You're invited to an escrow deal")}
    <p class="stage-lead">${mention(d.creator && d.creator.username)} opened this deal${d.asset ? ` in <b>${esc(d.asset.label)}</b>` : ""}.</p>
    <div class="card flat pad-sm" style="white-space:pre-wrap">${esc(d.details)}</div>
    ${d.can_join ? `<div class="stage-actions">${actionButton((d.actions || [])[0])}</div>`
                 : `<div class="alert bad" style="margin-top:14px">${icon("lock")}<div>${esc(d.join_blocked)}</div></div>`}</div>`;
  paint($("summary"), "");
  paint($("parties"), "");
  $("chat").hidden = true;
}

/* ------------------------------------------------------- stage pieces -- */
function coinPanel(d) {
  const a = d.asset || {};
  const change = actionOf("asset.set");
  return `<div class="card flat pad-sm row" style="margin-top:14px;justify-content:space-between">
    <span class="row" style="gap:12px">${coinIcon(a, "lg")}<span><b>${esc(a.symbol)}</b> on ${esc(a.network_name)}
      <span class="small muted" style="display:block">${a.kind === "token" ? "Token" : "Native coin"} · ${esc(a.confirmations)} confirmations</span></span></span>
    ${change ? `<button class="btn btn-sm" type="button" data-act="asset.set">${icon("refresh", "sm")} Change coin</button>` : ""}</div>`;
}

function feeBox(d) {
  const f = d.fees || {};
  const a = d.asset || {};
  const pct = Number(f.fee_percent || 0);
  const net = Number(f.network_fee || 0);
  return `<div class="card flat pad-sm" style="margin-top:12px">
    <div class="kv"><span>Escrow fee</span><b>${pct ? `${pct}% of the amount, on release` : "None"}</b></div>
    <div class="kv"><span>Network fee</span><b>${a.kind === "token" ? (net ? `${esc(f.network_fee)} ${esc(a.symbol)} flat (gas is covered)` : "Covered") : "Paid from the payout at cost"}</b></div>
    ${f.receiver !== undefined ? `<div class="kv"><span>Seller receives</span><b>${esc(f.receiver)} ${esc(a.symbol)}${a.kind === "token" ? "" : " minus network fee"}</b></div>` : ""}
  </div>`;
}

/* Instant feedback for obvious format mistakes. Deliberately loose: the
   server does the real check (checksums, network, escrow's own address). */
function addressProblem(a, value) {
  if (!value) return "Paste your address first.";
  if (/\s/.test(value)) return "The address contains spaces — copy it again from your wallet.";
  const evmShaped = /^0x/i.test(value);
  if (a.family === "evm") {
    if (!evmShaped) return `That is not an EVM address. Use a ${a.network_name} (EVM) address that starts with 0x.`;
    if (!/^0x[0-9a-fA-F]{40}$/.test(value)) return "An EVM address is 0x followed by 40 hex characters — check you copied all of it.";
    return "";
  }
  if (evmShaped) return `That looks like an EVM (0x…) address. This deal pays out in ${a.symbol} on ${a.network_name}.`;
  if (a.family === "solana" && !/^[1-9A-HJ-NP-Za-km-z]{32,44}$/.test(value)) return "That is not a Solana address (32–44 base58 characters).";
  if (a.family === "litecoin" && !/^[a-zA-Z0-9]{26,90}$/.test(value)) return "That is not a Litecoin address.";
  return "";
}

function addressPlaceholder(a) {
  return { litecoin: "ltc1… or L… / M…", evm: "0x…", solana: "e.g. 7xKX…" }[a.family] || "";
}

function networkWarning(a) {
  if (!a) return "";
  if (a.family === "evm") return `⚠️ Use an address that can receive ${a.symbol} on ${a.network_name}. Exchange deposit addresses may not credit ${a.network_name} — check with your exchange.`;
  if (a.family === "solana") return "⚠️ A Solana wallet address (not a token account). A brand-new address needs at least ~0.0009 SOL.";
  return "⚠️ A Litecoin address: ltc1…, L… or M…";
}

function paymentStage(d, confirming) {
  const a = d.asset;
  const shortfall = d.shortfall;
  const need = d.required_confirmations || 1;
  const have = Math.min(d.confirmations || 0, need);
  const watch = d.watch || {};
  const qr = d.payment_uri ? `/api/qr?data=${encodeURIComponent(d.payment_uri)}` : "";
  const top = confirming
    ? `<div class="scan-status">${ring(have, need)}
        <div><h3>${shortfall ? "⚠️ Payment is short" : "⏳ Payment detected — confirming"}</h3>
          <p class="dim small" style="margin:0">${shortfall
            ? `Received <b>${esc(d.received)} ${esc(a.symbol)}</b>. Send the remaining <b>${esc(shortfall)} ${esc(a.symbol)}</b> to the same address.`
            : `<b>${esc(d.received)} ${esc(a.symbol)}</b> seen. Each block makes it safer; funds count as secured at ${need} confirmations.`}</p>
          ${d.funding_txid ? `<p class="small" style="margin:6px 0 0">${txLinkHtml(d.funding_url, d.funding_txid)}</p>` : ""}</div></div>`
    : `<div class="scan-status"><div class="radar" aria-hidden="true"><span class="core">${coinIcon(a)}</span>
          <span class="blip" style="left:26%;top:30%"></span><span class="blip" style="left:68%;top:62%;animation-delay:1.1s"></span></div>
        <div><h3>Scanning for payment<span class="dots"></span></h3>
          <p class="dim small" style="margin:0">Send the exact amount below. It is detected automatically — you can leave this page open or come back later.</p>
          <p class="tiny muted" style="margin:6px 0 0">${watch.last_checked_at ? `Last checked <span data-ago="${watch.last_checked_at}"></span>` : "First check in a few seconds"}${watch.error ? ` · <span class="warn-text">${esc(watch.error)}</span>` : ""}</p></div></div>`;
  const isSender = d.viewer.role === "sender";
  if (confirming && !shortfall) {
    // The full amount is on its way: never show a "send exactly" box that
    // could make the buyer pay a second time.
    stage(`${top}
      <hr>
      <div class="alert ok"><span class="emoji" aria-hidden="true">✅</span>
        <div><b>The full amount has been received.</b> ${isSender ? "Nothing more to send — " : ""}it is counted as
          secured once it reaches ${need} confirmations${a.block_seconds ? `, usually within ${eta(need - have, a.block_seconds)}` : ""}.</div></div>
      <div class="kv" style="margin-top:12px"><span>Escrow address</span>
        <span class="row" style="gap:6px"><code class="chip">${esc(shortAddr(d.deposit_address, 8))}</code>
          ${d.address_url ? `<a class="small" href="${esc(d.address_url)}" target="_blank" rel="noopener">explorer ${icon("external", "sm")}</a>` : ""}</span></div>
      ${otherActions(d, [])}`);
    return;
  }
  stage(`${top}
    <hr>
    <div class="pay-grid">
      <div>${qr ? `<div class="qr-box"><img src="${qr}" alt="Payment QR code for ${esc(shortfall || d.amount)} ${esc(a.symbol)}" width="220" height="220"></div>` : ""}
        <p class="tiny muted center" style="margin-top:8px">${a.kind === "token" ? "Scan with a wallet that supports EIP-681, or copy the details" : "Scan with any wallet"}</p></div>
      <div>
        <div class="copy-row"><span class="label"><span>${shortfall ? "Send the remaining" : "Send exactly"}</span>${d.amount_usd && !shortfall ? `<span class="muted">${money(d.amount_usd)}</span>` : ""}</span>
          <div class="copy-field big"><code>${esc(shortfall || d.amount)} <span class="unit">${esc(a.symbol)}</span></code>
            <button class="btn btn-sm" type="button" data-copy="${esc(shortfall || d.amount)}" data-copy-label="Amount copied">${icon("copy", "sm")} Copy</button></div></div>
        <div class="copy-row"><span class="label"><span>To this escrow address</span>${d.address_url ? `<a class="small" href="${esc(d.address_url)}" target="_blank" rel="noopener">explorer ${icon("external", "sm")}</a>` : ""}</span>
          <div class="copy-field"><code>${esc(d.deposit_address)}</code>
            <button class="btn btn-sm" type="button" data-copy="${esc(d.deposit_address)}" data-copy-label="Address copied">${icon("copy", "sm")} Copy</button></div></div>
        <div class="alert warn network-warn"><span class="emoji" aria-hidden="true">⚠️</span>
          <div>Send only <b>${esc(a.symbol)}</b> on <b>${esc(a.network_name)}</b>${a.kind === "token" ? ` (contract ${a.token_url
              ? `<a href="${esc(a.token_url)}" target="_blank" rel="noopener" title="Check the token on the explorer"><code class="chip">${esc(shortAddr(a.contract, 6))} ${icon("external", "sm")}</code></a>`
              : `<code class="chip">${esc(shortAddr(a.contract, 6))}</code>`})` : ""}.
            Other coins, tokens or networks will not be detected as payment and can only be recovered by a moderator.</div></div>
        ${isSender ? "" : `<p class="small muted" style="margin-top:10px">Only the buyer pays. Never pay an address that appears anywhere else.</p>`}
      </div>
    </div>
    ${otherActions(d, [])}`);
}

/* What the payout executor is doing, in words. */
function payoutProgress(job) {
  if (!job) return "Queued…";
  const txs = job.txs || [];
  const open = txs.find(t => t.status !== "confirmed" && t.status !== "dropped");
  if (job.last_error && !open) return "Retrying shortly…";
  if (!open) return txs.length ? "Finishing…" : "Preparing…";
  const what = { topup: "Topping up gas", fee: "Sending the fee", excess: "Returning the extra" }[open.purpose] || "Sending";
  return open.status === "signed" ? `${what}: signed…` : `${what}: waiting for the network…`;
}

/** "<b>247.40 USDT</b> (after a 2.50 USDT escrow fee and 0.10 USDT network fee)" */
function payoutSentence(d) {
  const a = d.asset || {};
  const f = d.fees || {};
  const sym = esc(a.symbol);
  if (!f.receiver) return `<b>${esc(d.amount)} ${sym}</b>`;
  const parts = [];
  if (Number(f.escrow_fee || 0)) parts.push(`a ${esc(f.escrow_fee)} ${sym} escrow fee`);
  if (Number(f.network_fee || 0)) parts.push(`${parts.length ? "" : "a "}${esc(f.network_fee)} ${sym} network fee`);
  const after = parts.length ? ` (after ${parts.join(" and ")})` : "";
  const chain = a.kind === "token" ? "" : ", minus the blockchain fee,";
  return `<b>${esc(f.receiver)} ${sym}</b>${after}${chain}`;
}

function eta(blocks, seconds) {
  const total = Math.max(blocks, 0) * seconds;
  if (total < 60) return "a minute";
  const minutes = Math.ceil(total / 60);
  return minutes < 60 ? `${minutes} minutes` : `${Math.ceil(minutes / 60)} hours`;
}

function ring(have, need) {
  const r = 54;
  const c = 2 * Math.PI * r;
  const pct = need ? have / need : 1;
  return `<div class="ring" role="img" aria-label="${have} of ${need} confirmations">
    <svg viewBox="0 0 132 132"><circle class="track" cx="66" cy="66" r="${r}" fill="none" stroke-width="10"/>
      <circle class="bar" cx="66" cy="66" r="${r}" fill="none" stroke-width="10" stroke-dasharray="${c.toFixed(1)}" stroke-dashoffset="${(c * (1 - pct)).toFixed(1)}"/></svg>
    <div class="label"><b>${have}/${need}</b><small>confirmations</small></div></div>`;
}

function success(heading, body) {
  const colours = ["#5ee1ff", "#8b7cff", "#34d399", "#fbbf24"];
  const burst = Array.from({ length: 12 }, (_, i) => {
    const angle = (i / 12) * Math.PI * 2;
    return `<i style="--x:${Math.round(Math.cos(angle) * 70)}px;--y:${Math.round(Math.sin(angle) * 70)}px;background:${colours[i % 4]}"></i>`;
  }).join("");
  return `<div class="success">
    <svg class="check-anim" viewBox="0 0 96 96" aria-hidden="true"><circle cx="48" cy="48" r="45"/><path d="M28 50l13 13 27-29"/></svg>
    <span class="burst" aria-hidden="true">${burst}</span>
    <h2>${heading}</h2><p class="dim" style="margin:0">${body}</p></div>`;
}

function payoutFacts(d) {
  return `<div class="card flat pad-sm" style="margin-top:16px">
    <div class="kv"><span>Sent</span><b>${esc(d.payout)} ${esc(d.asset.symbol)}</b></div>
    ${Number(d.fee_paid) ? `<div class="kv"><span>Escrow fee</span><b>${esc(d.fee_paid)} ${esc(d.asset.symbol)}</b></div>` : ""}
    <div class="kv"><span>Network fee</span><b>${d.network_fee_paid ? `${esc(d.network_fee_paid)} ${esc(d.asset.kind === "token" ? d.asset.symbol : d.asset.native_symbol)}` : "None"}</b></div>
    <div class="kv"><span>To</span><b class="mono small">${esc(d.payout_address)}</b></div>
    ${d.payout_txid ? `<div class="kv"><span>Transaction</span><b>${txLinkHtml(d.payout_url, d.payout_txid)}</b></div>` : ""}</div>`;
}

function txLinkHtml(url, txid) {
  return url ? `<a href="${esc(url)}" target="_blank" rel="noopener noreferrer">${esc(shortAddr(txid, 8))} ${icon("external", "sm")}</a>`
             : `<code class="chip">${esc(shortAddr(txid, 8))}</code>`;
}

function celebrate(status) {
  if (status === "funded") toast("✅ Payment confirmed — funds are secured in escrow.", "ok");
  else if (status === "confirming") toast("⏳ Payment detected! Waiting for confirmations.", "ok");
  else if (status === "completed") toast("💸 Funds released.", "ok");
  else if (status === "refunded") toast("↩️ Refund sent.", "ok");
  else if (status === "disputed") toast("⚠️ The deal is frozen for a moderator.", "warn");
  else if (status === "expired") toast("⌛ The invoice expired.", "warn");
}

/* ============================================================= sidebar == */
function renderSidebar(d) {
  if (d.preview) return;
  const a = d.asset || {};
  const f = d.fees || {};
  paint($("summary"), `<div class="card-head">${icon("receipt")}<h3>Summary</h3></div>
    <div class="kv"><span>Coin</span><b class="row" style="gap:6px;justify-content:flex-end">${coinIcon(a, "sm")} ${esc(a.symbol)} · ${esc(a.network_name)}</b></div>
    <div class="kv"><span>Price</span><b>${d.amount_usd !== null && d.amount_usd !== undefined ? money(d.amount_usd) : "—"}</b></div>
    <div class="kv"><span>Invoice</span>${d.amount ? `<b class="mono">${esc(d.amount)} ${esc(a.symbol)}</b>` : "<b>—</b>"}</div>
    ${d.price_usd ? `<div class="kv"><span>Rate</span><b class="mono">$${Number(d.price_usd).toLocaleString(undefined, { maximumFractionDigits: 4 })}</b></div>` : ""}
    <div class="kv"><span>Escrow fee</span><b>${Number(f.fee_percent) ? `${esc(f.fee_percent)}%` : "None"}</b></div>
    ${a.kind === "token" && Number(f.network_fee) ? `<div class="kv"><span>Network fee</span><b>${esc(f.network_fee)} ${esc(a.symbol)}</b></div>` : ""}
    ${f.receiver ? `<div class="kv"><span>Seller gets</span><b class="mono"${a.kind === "token" ? "" : ' title="Minus the blockchain fee for the payout"'}>${a.kind === "token" ? "" : "≈ "}${esc(f.receiver)} ${esc(a.symbol)}</b></div>` : ""}
    <div class="kv"><span>Ticket</span><b class="mono">#${esc(d.ticket)}</b></div>`);

  const person = (u, role) => u ? `<div class="party"><img class="avatar" src="${esc(u.avatar_url)}" alt="">
      <div class="who"><b>@${esc(u.username)}${u.id === d.viewer.id ? ' <span class="muted small">(you)</span>' : ""}</b>
        <span>${u.deals_done} deal${u.deals_done === 1 ? "" : "s"}${u.rating ? ` · ${u.rating}★` : ""}</span></div>
      ${role ? `<span class="badge plain role-tag">${role}</span>` : ""}</div>` : "";
  const people = d.sender || d.receiver
    ? person(d.sender, "Buyer") + person(d.receiver, "Seller")
    : person(d.creator, "Creator") + (d.partner ? person(d.partner, "Partner")
        : `<p class="small muted" style="margin:8px 0 0">⏳ Waiting for a partner to join${d.invited ? ` (reserved for @${esc(d.invited.username)})` : ""}.</p>`);
  paint($("parties"), `<div class="card-head">${icon("users")}<h3>Traders</h3></div>${people}`);

  const info = $("escrowInfo");
  if (d.deposit_address) {
    info.hidden = false;
    paint(info, `<div class="card-head">${icon("lock")}<h3>Escrow address</h3></div>
      <div class="copy-field"><code class="small">${esc(d.deposit_address)}</code>
        <button class="btn btn-ghost btn-sm" type="button" data-copy="${esc(d.deposit_address)}" aria-label="Copy escrow address">${icon("copy", "sm")}</button></div>
      <div class="small" style="margin-top:10px;display:grid;gap:6px">
        ${d.address_url ? `<a href="${esc(d.address_url)}" target="_blank" rel="noopener">View on explorer ${icon("external", "sm")}</a>` : ""}
        ${d.funding_txid ? `<span class="muted">Deposit: ${txLinkHtml(d.funding_url, d.funding_txid)}</span>` : ""}
        ${d.payout_txid ? `<span class="muted">Payout: ${txLinkHtml(d.payout_url, d.payout_txid)}</span>` : ""}
        <span class="muted">${esc(d.required_confirmations)} confirmations required</span></div>`);
  } else {
    info.hidden = true;
  }
}

/* ================================================================ feed == */
function renderFeed(d, fresh) {
  const feed = $("feed");
  if (!feed) return;
  const atBottom = feed.scrollHeight - feed.scrollTop - feed.clientHeight < 80;
  if (!feed.dataset.ready) { feed.innerHTML = ""; feed.dataset.ready = "1"; }
  const html = fresh.map(ev => renderEvent(ev, d, ME.id)).join("");
  if (html) feed.insertAdjacentHTML("beforeend", html);
  if (!feed.children.length) feed.innerHTML = `<p class="muted small center">No messages yet.</p>`;
  if (atBottom || fresh.some(ev => ev.user_id === ME.id)) feed.scrollTop = feed.scrollHeight;
}

/* =============================================================== apply == */
function apply(d) {
  if (!d || !d.code) return;
  if (d.now) skew = d.now - Date.now() / 1000;
  const fresh = [];
  (d.events || []).forEach(ev => {
    if (!EVENTS.has(ev.id)) { EVENTS.set(ev.id, ev); fresh.push(ev); }
  });
  if (d.last_event_id) lastEventId = Math.max(lastEventId, d.last_event_id);
  DEAL = d;
  document.title = `${d.code} · ${(STATUS[d.status] || [d.status])[0]} — ${CFG.site_name}`;
  renderHead(d);
  renderStepper(d);
  renderStage(d);
  renderSidebar(d);
  if (!d.preview) renderFeed(d, fresh);
  tick();
}

let refreshing = false;
let again = false;
async function refresh() {
  if (refreshing) { again = true; return; }
  refreshing = true;
  try {
    apply(await api(`${API}?after=${lastEventId}`));
  } catch (err) {
    if (err.status === 403 || err.status === 404) {
      $("stage").innerHTML = `<div class="state-icon bad" aria-hidden="true">🔒</div><h2 class="center">Deal unavailable</h2>
        <p class="center muted">${esc(err.message)}</p><div class="row" style="justify-content:center"><a class="btn" href="/dashboard">Back to your deals</a></div>`;
      stopLive();
    }
  } finally {
    refreshing = false;
    if (again) { again = false; setTimeout(refresh, 150); }
  }
}

/* countdowns */
function tick() {
  const now = Date.now() / 1000 + skew;
  document.querySelectorAll("[data-ago]").forEach(el => { el.textContent = fmtAgo(Number(el.dataset.ago) - skew); });
  document.querySelectorAll("[data-countdown]").forEach(el => {
    const left = Number(el.dataset.countdown) - now;
    el.textContent = left > 0 ? fmtClock(left) : "expired";
    el.closest(".timer") && el.closest(".timer").classList.toggle("late", left < 300);
  });
}
setInterval(tick, 1000);

/* ================================================================ live == */
let stream = null;
let pollTimer = null;
let failures = 0;

function setLive(on) {
  $("liveDot").className = "live-dot" + (on ? " on" : "");
  $("liveText").textContent = on ? "live" : "refreshing";
}

function poll(ms) {
  clearInterval(pollTimer);
  pollTimer = setInterval(() => { if (!document.hidden) refresh(); }, ms);
}

function connect() {
  if (!window.EventSource) { poll(5000); return; }
  stream = new EventSource(`${API}/stream`);
  stream.addEventListener("ready", () => { failures = 0; setLive(true); poll(30000); });
  stream.addEventListener("change", () => refresh());
  stream.onerror = () => {
    setLive(false);
    failures += 1;
    if (failures >= 2 && stream) {
      stream.close();
      stream = null;
      poll(5000);
      setTimeout(connect, 60000);         // try live updates again later
    }
  };
}

function stopLive() {
  if (stream) stream.close();
  clearInterval(pollTimer);
}

document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });
window.addEventListener("beforeunload", () => { if (stream) stream.close(); });

/* ============================================================ composer == */
let staged = [];

function paintTray() {
  const tray = $("tray");
  if (!staged.length) { tray.classList.add("hidden"); tray.innerHTML = ""; return; }
  tray.classList.remove("hidden");
  tray.innerHTML = staged.map((f, i) => `<span class="tray-item">${icon(f.type.startsWith("image/") ? "image" : "file", "sm")}
    ${esc(f.name)} <span class="muted">${fileSize(f.size)}</span>
    <button class="icon-btn" type="button" data-drop="${i}" aria-label="Remove ${esc(f.name)}" style="width:26px;height:26px">${icon("x", "sm")}</button></span>`).join("");
  tray.querySelectorAll("[data-drop]").forEach(b => b.addEventListener("click", () => { staged.splice(Number(b.dataset.drop), 1); paintTray(); }));
}

function stage_files(list) {
  const max = CFG.upload_max_files || 4;
  for (const file of list) {
    if (staged.length >= max) { toast(`At most ${max} files per message.`, "error"); break; }
    if (file.size > (CFG.upload_max_mb || 8) * 1048576) { toast(`${file.name} is larger than ${CFG.upload_max_mb} MB.`, "error"); continue; }
    staged.push(file);
  }
  paintTray();
}

function initComposer() {
  const form = $("composer");
  const input = $("chatInput");
  const autosize = () => { input.style.height = "auto"; input.style.height = Math.min(input.scrollHeight, 140) + "px"; };
  input.addEventListener("input", autosize);
  input.addEventListener("keydown", ev => {
    if (ev.key === "Enter" && !ev.shiftKey) { ev.preventDefault(); form.requestSubmit(); }
  });
  $("attachBtn").addEventListener("click", () => $("fileInput").click());
  $("fileInput").addEventListener("change", ev => { stage_files(ev.target.files); ev.target.value = ""; });
  input.addEventListener("paste", ev => {
    const files = [...(ev.clipboardData || {}).files || []];
    if (files.length) { ev.preventDefault(); stage_files(files); }
  });
  const chat = $("chat");
  chat.addEventListener("dragover", ev => { ev.preventDefault(); chat.classList.add("dragging"); });
  chat.addEventListener("dragleave", () => chat.classList.remove("dragging"));
  chat.addEventListener("drop", ev => { ev.preventDefault(); chat.classList.remove("dragging"); stage_files(ev.dataTransfer.files); });

  form.addEventListener("submit", async ev => {
    ev.preventDefault();
    const text = input.value.trim();
    if (!text && !staged.length) return;
    const files = staged;
    const button = $("chatSend");
    const ok = await busy(button, async () => {
      if (files.length) {
        const body = new FormData();
        body.append("text", text);
        files.forEach(f => body.append("files", f, f.name));
        await api(`${API}/message`, { method: "POST", body });
      } else {
        await api(`${API}/message`, { body: { text } });
      }
      return true;
    }, "Sending");
    if (ok) {
      input.value = "";
      autosize();
      staged = [];
      paintTray();
      refresh();
    }
  });
}

/* ================================================================ boot == */
initComposer();
refresh().then(connect);
poll(15000);
