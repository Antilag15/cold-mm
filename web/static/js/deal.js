/* The deal room: event feed, action bar, live polling. */
const DEAL_CODE = window.DEAL_CODE;
const DEAL_API = `/api/deals/${encodeURIComponent(DEAL_CODE)}`;
const ME = window.ME;

let DEAL = null;
let busy = false;

/* The transcript, kept here rather than refetched. The server sends only the
   events after `lastEventId`, so a quiet poll carries no transcript at all and
   the feed grows by appending instead of being rebuilt from scratch. */
const EVENTS = [];
const seenEvents = new Set();
let lastEventId = 0;

/* ------------------------------------------------------------------ *
 *  actions
 * ------------------------------------------------------------------ */
const SCAN_BUTTON = '[data-action="payment.scan"]';
async function send(action, data = {}, button = null) {
  if (busy) return;
  busy = true;
  const label = button ? button.innerHTML : null;
  if (button) {
    button.disabled = true;
    button.innerHTML = `<span class="spin"></span> ${
      action === "payment.scan" ? "Starting the scan…" : "Working…"}`;
  }
  try {
    const res = await api(`${DEAL_API}/action`,
                          { body: Object.assign({ action, after: lastEventId }, data) });
    if (res && res.code) apply(res);
    else await refresh(true);
    if (action === "payment.scan") {
      const deal = DEAL || {};
      const span = fmtSpan(((deal.scan || {}).window_seconds || 120));
      if (deal.status === "confirming") {
        toast(`Seen — ${deal.confirmations}/${deal.required_confirmations} confirmations`, "ok");
      } else if (deal.status === "funded") {
        toast("Payment confirmed, funds are secured", "ok");
      } else {
        // The window keeps looking on the server, so leaving is safe.
        toast(`Scanning the blockchain for ${span} — you can close this page.`);
      }
    }
  } catch (err) {
    toast(err.message, "error");
  } finally {
    busy = false;
    if (button && label !== null) { button.disabled = false; button.innerHTML = label; }
  }
}

/* An icon per action, so a row of buttons can be read at a glance. */
const ACTION_ICON = {
  "deal.join": "log-in", "deal.invite": "mail", "deal.cancel": "x",
  "role.sending": "arrow-up-right", "role.receiving": "inbox", "role.reset": "refresh",
  "roles.correct": "check", "roles.incorrect": "x",
  "tos.set": "file", "tos.skip": "arrow-right", "tos.accept": "check", "tos.reject": "x",
  "amount.propose": "dollar", "amount.correct": "check", "amount.incorrect": "x",
  "payment.scan": "refresh", "dev.fund": "zap",
  "release.request": "unlock", "release.back": "arrow-left", "release.final": "check",
  "cancel.approve": "refund", "cancel.withdraw": "arrow-left",
  "payout.address": "wallet", "payout.confirm": "send",
  "dispute.open": "flag", "rate": "star",
  "admin.release": "check-circle", "admin.refund": "refund",
};

function actionButton(a) {
  const style = { primary: "btn-primary", success: "btn-success",
                  danger: "btn-danger" }[a.style] || "";
  const ico = ACTION_ICON[a.id];
  return `<button class="btn ${style}" data-action="${esc(a.id)}"
            data-kind="${esc(a.kind)}"${a.disabled ? " disabled" : ""}
            >${ico ? icon(ico) : ""}${esc(a.label)}</button>`;
}

/* A one-line "where this deal stands" strip above the buttons: a spinner while
   something is pending, a tick once it is done. */
const STRIP = {
  awaiting_partner: ["wait", "Waiting for your trading partner to join"],
  roles:         ["wait", "Waiting for both sides to pick a role"],
  role_confirm:  ["wait", "Waiting for both sides to confirm the roles"],
  tos:           ["wait", "Waiting for the terms to be agreed"],
  amount:        ["wait", "Waiting for the amount to be agreed"],
  release_confirm: ["wait", "Waiting for the sender's final confirmation"],
  payout_address:  ["wait", "Waiting for the payout address"],
  paying:        ["wait", "Broadcasting the payout transaction"],
  cancel_requested: ["warn", "Cancellation requested — the other side must agree"],
  disputed:      ["warn", "Frozen — a moderator is reviewing this deal"],
  completed:     ["done", "Deal complete — funds released to the receiver"],
  refunded:      ["done", "Deal closed — funds refunded to the sender"],
  cancelled:     ["idle", "Deal cancelled"],
  expired:       ["idle", "Ticket expired"],
  funded:        ["done", "Funds secured in escrow — safe to deliver"],
};

function renderStrip(deal) {
  const scan = deal.scan || {};
  let tone, text, extra = "";

  if (deal.status === "awaiting_payment") {
    tone = "wait";
    text = scan.active
      ? "Scanning the blockchain for your payment"
      : `Waiting for ${deal.amount_ltc || ""} LTC at the escrow address`;
    extra = scanLine(deal);
  } else if (deal.status === "confirming") {
    tone = "wait";
    const need = deal.required_confirmations || 1;
    const have = deal.confirmations || 0;
    text = `Payment received — waiting for ${need} confirmation${need > 1 ? "s" : ""}`;
    extra = `<div class="strip-sub meter-row">
        <span class="conf">${have}/${need} confirmed</span>
        <span class="bar"><i style="width:${Math.min(have / need * 100, 100)}%"></i></span>
      </div>${scanLine(deal)}`;
  } else {
    [tone, text] = STRIP[deal.status] || ["idle", ""];
  }
  if (!text) { paint("statusStrip", ""); return; }

  const glyph = { wait: `<span class="spin"></span>`, done: icon("check-circle"),
                  warn: icon("alert"), idle: icon("info") }[tone];
  paint("statusStrip", `<div class="strip ${tone}">
      <span class="ico">${glyph}</span>
      <div><b>${esc(text)}</b>${extra}</div>
    </div>`);
}

/* Under the headline: the live scan, or when it was last looked at. The chain
   is never read on a timer, so this line always has to explain who looks. */
function scanLine(deal) {
  const scan = deal.scan || {};
  const bits = [];
  // Name the button the way the button names itself at this stage.
  const label = deal.status === "confirming"
    ? "Check for confirmations" : "Check for payments";

  if (scan.active) {
    // Server-relative, so the first paint is right even on a skewed clock;
    // tickScan() takes over from here.
    const left = (scan.until || 0) - (scan.now || 0);
    const pct = Math.max(0, Math.min(left / (scan.window_seconds || 120) * 100, 100));
    bits.push(`<div class="strip-sub scanning">
        <span class="clock" id="scanClock">${fmtClock(left)}</span>
        <span class="bar scan"><i id="scanBar" style="width:${pct}%"></i></span>
        <span class="muted" id="scanNote">looking every ${scan.poll_seconds || 15}s</span>
      </div>`);
  } else if (!scan.last_checked_at) {
    bits.push(`<div class="strip-sub muted">Not looked at yet — press
      <b>${label}</b> once you have sent the coins.</div>`);
  } else {
    // A one-off check (cancelling, a simulated payment) looks at the chain
    // without a scan window, so there may be a time but no count.
    const n = scan.checks || 0;
    const when = fmtAgo(scan.last_checked_at);
    const summary = n ? `Scanned ${n} time${n === 1 ? "" : "s"}, last ${when}`
                      : `Checked ${when}`;
    bits.push(`<div class="strip-sub muted">${summary} — press <b>${label}</b>
      to look again.</div>`);
  }

  if (scan.error) {
    bits.push(`<div class="strip-sub warnline">${icon("alert")} Blockchain lookup failed: ${
      esc(scan.error)}${scan.active ? " — still retrying" : ""}</div>`);
  }
  return bits.join("");
}

/* ------------------------------------------------------------------ *
 *  the scan countdown
 *  The window itself runs on the server; this only draws it. Both sides
 *  of the deal see the same clock, and closing the tab changes nothing.
 * ------------------------------------------------------------------ */
let scanEndsAt = 0;             // local wall-clock ms, corrected for skew
let scanNextAt = 0;
let scanTimer = null;

/* "2 minutes", "1 minute", "20 seconds" - reads right at any setting. */
function fmtSpan(seconds) {
  const s = Math.round(seconds);
  if (s < 60) return `${s} seconds`;
  const m = Math.round(s / 60);
  return `${m} minute${m === 1 ? "" : "s"}`;
}

function fmtClock(seconds) {
  const s = Math.max(0, Math.round(seconds));
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
}

function scanSync(deal) {
  const scan = (deal && deal.scan) || {};
  const skew = Date.now() - (scan.now || 0) * 1000;
  scanEndsAt = scan.until ? scan.until * 1000 + skew : 0;
  scanNextAt = scan.next_at ? scan.next_at * 1000 + skew : 0;
  if (scan.active) startScanTicker(); else stopScanTicker();
}

function startScanTicker() {
  if (!scanTimer) scanTimer = setInterval(tickScan, 1000);
  tickScan();
}

function stopScanTicker() {
  if (scanTimer) { clearInterval(scanTimer); scanTimer = null; }
}

function tickScan() {
  const scan = (DEAL || {}).scan || {};
  if (!scan.active || !scanEndsAt) { stopScanTicker(); return; }
  const left = (scanEndsAt - Date.now()) / 1000;

  const clock = document.getElementById("scanClock");
  if (clock) clock.textContent = fmtClock(left);
  const bar = document.getElementById("scanBar");
  if (bar) {
    bar.style.width =
      `${Math.max(0, Math.min(left / (scan.window_seconds || 120) * 100, 100))}%`;
  }
  const note = document.getElementById("scanNote");
  if (note) {
    const n = scan.checks || 0;
    const next = scanNextAt ? Math.round((scanNextAt - Date.now()) / 1000) : 0;
    note.textContent = `checked ${n} time${n === 1 ? "" : "s"}` +
      (left <= 1 ? "" : next > 0 ? ` · next look in ${next}s` : " · looking now");
  }

  // The countdown lives in a text node of its own: reparsing the button's
  // markup once a second restarted its spinner and dropped focus from it.
  const button = document.querySelector(SCAN_BUTTON);
  if (button && !busy) {
    button.disabled = true;
    let label = button.querySelector(".scan-left");
    if (!label) {
      button.innerHTML = `<span class="spin"></span> Scanning… <span class="scan-left"></span>`;
      label = button.querySelector(".scan-left");
    }
    label.textContent = fmtClock(left);
  }

  if (left <= 0) {
    stopScanTicker();
    setTimeout(() => refresh(), 1200);   // let the worker close the window
  }
}

function renderActions(deal) {
  const actions = deal.actions || [];

  const role = (deal.viewer && deal.viewer.role) || "member";
  const waiting = {
    roles: "Pick whether you are sending or receiving",
    role_confirm: "Confirm the roles are correct",
    tos: role === "receiver"
      ? "Write the terms of this deal, or skip to use the site's default"
      : "Read the terms and accept them — only the receiver can write them",
    amount: deal.amount_usd
      ? "Confirm the amount"
      : (role === "sender"
          ? "State the deal amount in USD"
          : "Waiting for the sender to state the amount"),
    awaiting_payment: "Send the exact amount, then press Check for payments",
    confirming: "Press Check for confirmations to see how far along it is",
    funded: "Funds are secured — deliver, then the sender releases",
    release_confirm: "Sender is confirming the release",
    payout_address: "Waiting for the payout address",
    paying: "Broadcasting the payout transaction…",
    disputed: "A moderator is reviewing this deal",
  }[deal.status] || "Actions";
  setText("actionsTitle", waiting);

  paint("actions", actions.length
    ? actions.map(actionButton).join("")
    : `<span class="muted">Nothing for you to do right now.</span>`);
}

/* One delegated handler instead of one per button per render: the buttons are
   redrawn constantly, and it always reads the deal as it is right now rather
   than the one that happened to be current when the button was drawn. */
document.getElementById("actions").addEventListener("click", (ev) => {
  const button = ev.target.closest("[data-action]");
  if (!button || button.disabled || !DEAL) return;
  handleAction(button.dataset.action, button.dataset.kind, DEAL, button);
});

function handleAction(id, kind, deal, button) {
  const action = (deal.actions || []).find(a => a.id === id) || {};

  if (kind === "textarea") {
    return modal(`
      <h2>${esc(action.label)}</h2>
      <p class="muted" style="margin-top:-4px">${esc(action.hint || "")}</p>
      <textarea id="v" placeholder="${esc(action.placeholder || "")}"
        style="min-height:170px">${esc(action.value || "")}</textarea>
      <div class="modal-actions"><button class="btn" data-close>Cancel</button>
        <button class="btn btn-primary" id="ok">Save</button></div>`,
      (el, close) => {
        el.querySelector("[data-close]").onclick = close;
        el.querySelector("#ok").onclick = () => {
          close(); send(id, { text: el.querySelector("#v").value });
        };
      });
  }

  if (kind === "amount") {
    return modal(`
      <h2>Deal amount</h2>
      <p class="muted" style="margin-top:-4px">
        You are the sender, so you state the figure — your partner confirms it.
        Enter what the escrow should receive, in USD.</p>
      <label class="field"><span>Amount (USD)</span>
        <input type="number" id="v" step="0.01" min="0" placeholder="100.59"
               value="${esc(action.value || "")}"></label>
      <div class="modal-actions"><button class="btn" data-close>Cancel</button>
        <button class="btn btn-primary" id="ok">Submit amount</button></div>`,
      (el, close) => {
        el.querySelector("[data-close]").onclick = close;
        el.querySelector("#v").focus();
        el.querySelector("#ok").onclick = () => {
          close(); send(id, { amount: el.querySelector("#v").value });
        };
      });
  }

  if (kind === "address") {
    return modal(`
      <h2>Your LTC address</h2>
      <p class="muted" style="margin-top:-4px">
        Paste the Litecoin address that should receive the payout. It is validated
        before anything is sent.</p>
      <label class="field"><span>LTC address</span>
        <input type="text" id="v" placeholder="L… / M… / ltc1…"
               value="${esc(action.value || "")}"></label>
      <div class="modal-actions"><button class="btn" data-close>Cancel</button>
        <button class="btn btn-primary" id="ok">Validate address</button></div>`,
      (el, close) => {
        el.querySelector("[data-close]").onclick = close;
        el.querySelector("#v").focus();
        el.querySelector("#ok").onclick = () => {
          close(); send(id, { address: el.querySelector("#v").value.trim() });
        };
      });
  }

  if (kind === "handle" || kind === "email") {
    return modal(`
      <h2>Invite your trading partner</h2>
      <p class="muted" style="margin-top:-4px">
        Their <b>@username</b> if they already trade here — the deal is then
        reserved for that account and nobody else can take the seat. Otherwise
        an email address, and they get a link.</p>
      <label class="field"><span>Username or email</span>
        <input type="text" id="v" placeholder="@username or partner@example.com"
               value="${esc(action.value ? "@" + action.value : "")}"></label>
      <div class="muted" id="who" style="margin-top:-6px;min-height:18px"></div>
      <div class="modal-actions"><button class="btn" data-close>Cancel</button>
        <button class="btn btn-primary" id="ok">Send invite</button></div>`,
      (el, close) => {
        const field = el.querySelector("#v");
        const hint = el.querySelector("#who");
        let timer = null;
        field.addEventListener("input", () => {
          clearTimeout(timer);
          const value = field.value.trim();
          hint.textContent = "";
          if (value.length < 3) return;
          timer = setTimeout(async () => {
            try {
              const res = await api("/api/users/lookup?q=" + encodeURIComponent(value));
              hint.innerHTML = res.found
                ? `<span style="color:var(--success)">@${esc(res.username)} found —
                   ${res.deals_done} deal(s)${res.rating ? ", " + res.rating + "★" : ""}</span>`
                : (value.includes("@") && value.indexOf("@") > 0
                    ? `<span class="muted">No account yet — they will get an email invite.</span>`
                    : `<span style="color:var(--warn)">No trader with that username.</span>`);
            } catch (e) { hint.textContent = ""; }
          }, 350);
        });
        field.focus();
        el.querySelector("[data-close]").onclick = close;
        el.querySelector("#ok").onclick = () => {
          close(); send(id, { who: field.value.trim() });
        };
      });
  }

  if (kind === "reason") {
    return modal(`
      <h2>Contact a moderator</h2>
      <p class="muted" style="margin-top:-4px">
        This freezes the funds until a moderator reviews the deal. Explain what
        went wrong.</p>
      <textarea id="v" placeholder="What happened?"></textarea>
      <div class="modal-actions"><button class="btn" data-close>Cancel</button>
        <button class="btn btn-danger" id="ok">Open dispute</button></div>`,
      (el, close) => {
        el.querySelector("[data-close]").onclick = close;
        el.querySelector("#ok").onclick = () => {
          close(); send(id, { reason: el.querySelector("#v").value });
        };
      });
  }

  if (kind === "rating") {
    return modal(`
      <h2>Rate this deal</h2>
      <p class="muted" style="margin-top:-4px">1 is poor, 5 is excellent.</p>
      <div class="stars" id="stars">
        ${[1,2,3,4,5].map(n => `<button class="star" data-n="${n}">${n}</button>`).join("")}
      </div>
      <label class="field" style="margin-top:16px"><span>Comment (optional)</span>
        <input type="text" id="c" maxlength="200" placeholder="Smooth trade, fast delivery"></label>
      <div class="modal-actions"><button class="btn" data-close>Cancel</button>
        <button class="btn btn-primary" id="ok">Submit rating</button></div>`,
      (el, close) => {
        let stars = 5;
        el.querySelectorAll(".star").forEach(b => {
          if (Number(b.dataset.n) === stars) b.classList.add("sel");
          b.onclick = () => {
            stars = Number(b.dataset.n);
            el.querySelectorAll(".star").forEach(x =>
              x.classList.toggle("sel", Number(x.dataset.n) <= stars));
          };
        });
        el.querySelector("[data-close]").onclick = close;
        el.querySelector("#ok").onclick = () => {
          close(); send(id, { stars, comment: el.querySelector("#c").value });
        };
      });
  }

  if (id === "deal.cancel") {
    // Closing a ticket cannot be undone, and a funded deal turns this into a
    // refund request - either way it deserves a second look, not one click.
    const holding = ["confirming", "funded"].includes(deal.status);
    return modal(`
      <h2>${esc(action.label || "Cancel deal")}</h2>
      <p class="muted" style="margin-top:-4px">${holding
        ? "This asks your trading partner to agree to refund the sender. Nothing " +
          "moves until they agree, or a moderator decides."
        : "This closes the deal for both of you and cannot be reopened. If a " +
          "payment has already reached the escrow address, a refund request is " +
          "opened instead."}</p>
      <label class="field"><span>Reason (optional)</span>
        <input type="text" id="v" maxlength="400"
               placeholder="Let your partner know why"></label>
      <div class="modal-actions"><button class="btn" data-close>Keep the deal</button>
        <button class="btn btn-danger" id="ok">${holding ? "Request refund" : "Cancel deal"}</button></div>`,
      (el, close) => {
        el.querySelector("[data-close]").onclick = close;
        el.querySelector("#v").focus();
        el.querySelector("#ok").onclick = () => {
          close(); send(id, { reason: el.querySelector("#v").value.trim() });
        };
      });
  }

  if (id === "release.final") {
    return modal(`
      <h2>Release the funds?</h2>
      <p class="muted">You are about to release
        <b>${esc(DEAL.funded_ltc || DEAL.amount_ltc || "")} LTC</b> to
        <b>@${esc(DEAL.receiver ? DEAL.receiver.username : "")}</b>.
        Only confirm if you received everything as agreed. <b>This cannot be reversed.</b></p>
      <div class="modal-actions"><button class="btn" data-close>Go back</button>
        <button class="btn btn-success" id="ok">Final confirm release</button></div>`,
      (el, close) => {
        el.querySelector("[data-close]").onclick = close;
        el.querySelector("#ok").onclick = () => { close(); send(id); };
      });
  }

  send(id, {}, button);
}

/* ------------------------------------------------------------------ *
 *  rendering
 * ------------------------------------------------------------------ */
const STEPS = [
  ["Ticket opened",   d => true],
  ["Partner joined",  d => !!d.partner],
  ["Roles confirmed", d => Object.keys(d.role_confirms || {}).length === 2],
  ["Terms agreed",    d => Object.keys(d.tos_accepts || {}).length === 2],
  ["Amount agreed",   d => Object.keys(d.amount_confirms || {}).length === 2],
  ["Escrow funded",   d => ["funded","release_confirm","payout_address","paying",
                            "completed","refunded","cancel_requested","disputed"].includes(d.status)],
  ["Released",        d => ["completed","refunded"].includes(d.status)],
];

function renderSidebar(d) {
  setText("sCode", d.code);
  setText("sTicket", "#" + d.ticket);
  paint("sStatus", statusBadge(d.status));
  setText("sAmount", d.amount_usd ? money(d.amount_usd) : "—");
  setText("sLtc", d.amount_ltc ? d.amount_ltc + " LTC" : "—");
  setText("sNet", d.network);

  const party = (u, role) => u ? `<div class="party">
      <img class="avatar" alt="" src="/api/users/${encodeURIComponent(u.username)}/avatar">
      <div><div><b>@${esc(u.username)}</b>${u.id === ME.id ? " <span class='muted'>(you)</span>" : ""}</div>
      <div class="muted">${esc(role)}${u.rating ? " · " + u.rating + "★" : ""} ·
        ${u.deals_done} deals</div></div></div>` : "";
  paint("sParties",
    (d.sender ? party(d.sender, "Sender — pays") : party(d.creator, "Creator")) +
    (d.receiver ? party(d.receiver, "Receiver — delivers")
                : (d.partner ? party(d.partner, "Partner")
                : d.invited ? party(d.invited, "Invited — not joined yet")
                : `<div class="party"><div class="muted">Waiting for a partner to join.
                    <button class="btn btn-sm btn-block" style="margin-top:10px"
                      data-copy="${location.origin}/deal/${esc(d.code)}">${icon("copy")} Copy invite link</button>
                   </div></div>`)));

  paint("sProgress", STEPS.map((s, i) => {
    const done = s[1](d);
    const next = !done && STEPS.slice(0, i).every(x => x[1](d));
    return `<div class="step ${done ? "done" : next ? "now" : ""}">
      <span class="dot">${done ? icon("check") : ""}</span>${esc(s[0])}</div>`;
  }).join(""));

  if (d.deposit_address) {
    paint("sAddress", `<div class="address-box">${esc(d.deposit_address)}</div>
      <button class="btn btn-sm btn-block" style="margin-top:8px"
        data-copy="${esc(d.deposit_address)}">${icon("copy")} Copy address</button>
      ${d.funded_ltc ? `<div class="kv" style="margin-top:10px">
        <span>Held</span><b class="mono">${esc(d.funded_ltc)} LTC</b></div>
        <div class="kv"><span>Confirmations</span>
        <b class="mono">${esc(d.confirmations)}/${esc(d.required_confirmations)}</b></div>` : ""}`);
  } else {
    paint("sAddress", `<span class="muted">Issued once the amount is agreed.</span>`);
  }
}

/* Discord-style room name, built from the site's own name rather than a
   hard-coded one, so a renamed instance does not leak the old brand. */
function channelName(d) {
  if (["completed", "refunded", "cancelled", "expired"].includes(d.status)) {
    return `deal-${d.code.toLowerCase()}-closed`;
  }
  return d.ticket ? `${CFG.site_slug}-${d.ticket}` : d.code;
}

/* Take whatever events came with this payload. Ids only ever go up, and a
   full snapshot (what an action returns) is merged the same way as a delta. */
function mergeEvents(list) {
  const fresh = [];
  for (const ev of list || []) {
    if (seenEvents.has(ev.id)) continue;
    seenEvents.add(ev.id);
    EVENTS.push(ev);
    fresh.push(ev);
    if (ev.id > lastEventId) lastEventId = ev.id;
  }
  return fresh;
}

/* The bot embeds name the parties, so a transcript rendered before someone
   joined is out of date the moment they do. That is the only thing that forces
   a full redraw; everything else is an append. */
function partyKey(d) {
  const id = (u) => (u ? u.id : 0);
  return [d.code, id(d.partner), id(d.sender), id(d.receiver), id(d.invited)].join(":");
}

let feedKey = "";
let feedDay = "";

function eventHtml(ev, d) {
  let html = "";
  const stamp = fmtDate(ev.created_at);
  if (stamp !== feedDay) {
    feedDay = stamp;
    html += `<div class="daysep"><span>${esc(stamp)}</span></div>`;
  }
  return html + renderEvent(ev, d);
}

/* Messages are laid out after they are inserted - images arrive late, and the
   browser only measures an off-screen message when it decides to. Setting
   scrollTop once therefore lands short, so the pin is repeated on the next two
   frames, by which time the real height is known. */
function pinToBottom(feed) {
  const pin = () => { feed.scrollTop = feed.scrollHeight; };
  pin();
  requestAnimationFrame(() => { pin(); requestAnimationFrame(pin); });
  setTimeout(pin, 160);                // after a late image or font settles
}

function renderFeed(d, fresh) {
  const feed = document.getElementById("feed");
  const atBottom = feed.scrollHeight - feed.scrollTop - feed.clientHeight < 140;
  const key = partyKey(d);

  if (key !== feedKey) {
    feedKey = key;
    feedDay = "";
    feed.innerHTML = `<div class="feed-welcome">
        <div class="big">${icon("lock")}</div>
        <h2>${esc(d.details || "Deal room")}</h2>
        <p class="muted">The start of the deal room for
          <code class="chip">${esc(d.code)}</code>. Everything agreed here is logged
          and is what a moderator reads if there is a dispute.</p>
      </div>` + EVENTS.map(ev => eventHtml(ev, d)).join("");
  } else if (fresh.length) {
    feed.insertAdjacentHTML("beforeend",
                            fresh.map(ev => eventHtml(ev, d)).join(""));
  } else {
    return;                            // nothing changed; leave the DOM alone
  }
  if (atBottom) pinToBottom(feed);
}

/* Rewriting a panel that has not changed costs a layout, restarts every CSS
   animation inside it and re-decodes its avatars, so each panel remembers the
   HTML it last produced and skips the write when nothing moved. */
const painted = new Map();

function paint(id, html) {
  if (painted.get(id) === html) return;
  const host = document.getElementById(id);
  if (!host) return;
  painted.set(id, html);
  host.innerHTML = html;
}

function setText(id, text) {
  const host = document.getElementById(id);
  if (host && host.textContent !== text) host.textContent = text;
}

function apply(d) {
  const wasScanning = !!(DEAL && DEAL.scan && DEAL.scan.active);
  DEAL = d;
  setText("chName", channelName(d));
  setText("chTopic", d.code);
  paint("chStatus", statusBadge(d.status));

  renderFeed(d, mergeEvents(d.events));
  renderStrip(d);
  renderActions(d);
  renderSidebar(d);
  scanSync(d);

  if (wasScanning && !(d.scan || {}).active && d.status === "awaiting_payment") {
    const n = (d.scan || {}).checks || 0;
    toast(`Scan finished — ${n} look${n === 1 ? "" : "s"}, no payment yet.`);
  }
}

function stopUpdates() {
  stopScanTicker();
  stopPolling();
  if (stream) { stream.close(); stream = null; }
}

let refreshing = false;
let refreshAgain = false;

async function refresh(force = false) {
  // A burst of events (an invoice is three at once) must not become a burst of
  // requests: one runs, one more is remembered, the rest fold into it.
  if (refreshing) { refreshAgain = true; return; }
  refreshing = true;
  try {
    const d = await api(`${DEAL_API}?after=${lastEventId}`);
    apply(d);
  } catch (err) {
    if (err.status === 403 || err.status === 404) {
      document.getElementById("feed").innerHTML =
        `<div class="card" style="max-width:520px">
           <h2>Deal unavailable</h2><p class="muted">${esc(err.message)}</p>
           <a class="btn" href="/dashboard">Back to your deals</a></div>`;
      document.getElementById("actions").innerHTML = "";
      stopUpdates();
    } else if (force) {
      toast(err.message, "error");
    }
  } finally {
    refreshing = false;
    if (refreshAgain) { refreshAgain = false; setTimeout(refresh, 120); }
  }
}

/* ------------------------------------------------------------------ *
 *  composer: text + attachments (button, drag-drop, clipboard paste)
 * ------------------------------------------------------------------ */
let pending = [];               // File objects staged for the next message

function renderPending() {
  const tray = document.getElementById("tray");
  if (!pending.length) { tray.innerHTML = ""; tray.classList.add("hidden"); return; }
  tray.classList.remove("hidden");
  tray.innerHTML = pending.map((file, i) => `
    <span class="tray-item">
      ${icon(file.type.startsWith("image/") ? "image" : "file")}
      <b>${esc(file.name)}</b>
      <span class="muted">${fileSize(file.size)}</span>
      <button class="x" data-drop="${i}" title="Remove" aria-label="Remove ${esc(file.name)}">${icon("x")}</button>
    </span>`).join("");
  tray.querySelectorAll("[data-drop]").forEach(btn => {
    btn.onclick = () => { pending.splice(Number(btn.dataset.drop), 1); renderPending(); };
  });
}

function addFiles(files) {
  const max = CFG.upload_max_files || 4;
  for (const file of files) {
    if (pending.length >= max) { toast(`At most ${max} files per message.`, "error"); break; }
    pending.push(file);
  }
  renderPending();
}

async function sendChat() {
  const input = document.getElementById("chatInput");
  const text = input.value.trim();
  if (!text && !pending.length) return;
  const staged = pending;
  input.value = "";
  pending = [];
  renderPending();

  const button = document.getElementById("chatSend");
  button.disabled = true;
  try {
    if (staged.length) {
      const form = new FormData();
      form.append("text", text);
      staged.forEach(file => form.append("files", file, file.name));
      const res = await fetch(`${DEAL_API}/message`,
                              { method: "POST", body: form });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.error || "Upload failed");
    } else {
      await api(`${DEAL_API}/message`, { body: { text } });
    }
    await refresh();
  } catch (err) {
    toast(err.message, "error");
    input.value = text;
    pending = staged;
    renderPending();
  } finally {
    button.disabled = false;
  }
}

document.getElementById("chatSend").onclick = sendChat;
document.getElementById("chatInput").addEventListener("keydown", (e) => {
  // isComposing: mid-IME Enter picks a candidate, it does not send a message.
  if (e.key === "Enter" && !e.isComposing) { e.preventDefault(); sendChat(); }
});
document.getElementById("attachBtn").onclick = () =>
  document.getElementById("fileInput").click();
document.getElementById("fileInput").addEventListener("change", (e) => {
  addFiles(e.target.files);
  e.target.value = "";
});
document.getElementById("chatInput").addEventListener("paste", (e) => {
  const files = [...(e.clipboardData?.files || [])];
  if (files.length) { e.preventDefault(); addFiles(files); }
});

const dropZone = document.querySelector(".channel");
["dragenter", "dragover"].forEach(type =>
  dropZone.addEventListener(type, (e) => {
    e.preventDefault();
    dropZone.classList.add("dropping");
  }));
["dragleave", "drop"].forEach(type =>
  dropZone.addEventListener(type, (e) => {
    e.preventDefault();
    if (type === "drop") addFiles(e.dataTransfer.files);
    if (e.target === dropZone || type === "drop") dropZone.classList.remove("dropping");
  }));

/* ------------------------------------------------------------------ *
 *  live updates: server-sent events, with polling as the safety net
 * ------------------------------------------------------------------ */
let stream = null;
let streamFailures = 0;
let pollTimer = null;
let pollMs = 0;

function startPolling(ms = 4000) {
  if (pollTimer && pollMs === ms) return;       // already at this cadence
  stopPolling();
  pollMs = ms;
  pollTimer = setInterval(() => {
    // A background tab does not need to be up to date, and the browser
    // throttles these timers anyway - better to skip the request outright.
    if (!document.hidden) refresh();
  }, ms);
}

function stopPolling() {
  if (pollTimer) clearInterval(pollTimer);
  pollTimer = null;
  pollMs = 0;
}

document.addEventListener("visibilitychange", () => {
  if (!document.hidden) refresh();              // catch up the moment it is read
});

function setLive(on) {
  const dot = document.getElementById("liveDot");
  if (dot) {
    dot.className = "live " + (on ? "on" : "off");
    dot.title = on ? "Live — updates arrive instantly"
                   : "Reconnecting — refreshing every few seconds";
  }
}

function connectStream() {
  if (!window.EventSource) { startPolling(); return; }
  try {
    stream = new EventSource(`${DEAL_API}/stream`);
  } catch (err) { startPolling(); return; }

  stream.addEventListener("ready", () => {
    streamFailures = 0;
    setLive(true);
    startPolling(30000);            // slow heartbeat catches anything missed
  });
  stream.addEventListener("change", () => refresh());
  stream.onerror = () => {
    setLive(false);
    streamFailures += 1;
    if (streamFailures >= 2) {
      stream.close();
      stream = null;
      startPolling(4000);           // give up on SSE, poll like before
    }
  };
}

window.addEventListener("beforeunload", () => { if (stream) stream.close(); });

refresh(true);
connectStream();
startPolling(15000);
