/* Shared deal-event renderers.
 *
 * Used by the deal room (deal.js) and by the moderator case view (admin.html),
 * so a transcript looks identical to a trader and to the person judging them.
 * Requires common.js for esc/icon/fmtTime/money.
 */
const BOT = "Escrow Bot";
const SITE = (window.CFG || {}).site_name || "Escrow";

function mention(name) {
  return `<span class="mention">@${esc(name)}</span>`;
}

function kv(label, value, copy) {
  return `<div><div class="k">${esc(label)}</div>
    <div class="v"><span>${esc(value)}</span>${copy ?
      `<button class="btn btn-sm" data-copy="${esc(value)}">${icon("copy")} Copy</button>` : ""}</div></div>`;
}

function embed(opts) {
  const tone = opts.tone || "";
  const badge = opts.badge ? `<span class="badge ${opts.badgeTone || "green"}">${esc(opts.badge)}</span>` : "";
  return `<div class="embed ${tone}">
    ${opts.qr ? `<div class="qr"><img src="/api/qr?data=${encodeURIComponent(opts.qr)}" alt="Payment QR code"></div>` : ""}
    <h4><span class="t">${opts.icon ? `<span class="embed-ico">${icon(opts.icon)}</span>` : ""}${esc(opts.title || "")}</span>${badge}</h4>
    ${opts.html || ""}
    ${opts.fields ? `<div class="kv">${opts.fields.join("")}</div>` : ""}
    <div class="foot"><span class="dot"></span> ${esc(opts.footer || SITE + " Escrow")}</div>
  </div>`;
}

/* A one-line event: someone joined, confirmed, rated. */
function system(html, iconName) {
  return `<div class="embed grey system"><p>${iconName ? icon(iconName) : ""}<span>${html}</span></p></div>`;
}

const RENDER = {
  "deal.created": (b, d) => embed({
    icon: "clipboard", title: `Deal information — ${d.code}`,
    html: `<p>A new escrow deal has been created. Review all details below before
      proceeding. <b>If anything looks wrong, contact a moderator immediately.</b></p>
      <ul>
        <li><b>Deal ID</b> → <code class="chip">${esc(d.code)}</code></li>
        <li><b>Ticket</b> → #${esc(b.ticket)}</li>
        <li><b>Created by</b> → ${mention(b.creator)}</li>
        <li><b>Trading partner</b> → ${d.partner ? mention(d.partner.username) : "<i>waiting to join</i>"}</li>
      </ul>
      <p><b>Deal details</b><br>${esc(b.details)}</p>`,
  }),

  "guidelines": () => embed({
    icon: "alert", tone: "red", title: "Escrow guidelines",
    html: `<ul>
      <li>Official staff and the bot will never send you a direct message first.</li>
      <li>All transactions and agreements must happen inside this deal room.</li>
      <li>Verify the payment address before sending any funds.</li>
      <li>Do not move to a voice call or another platform — that is a scam pattern.</li>
    </ul>`,
  }),

  "invite.sent": (b) => system(b.username
    ? `This deal is reserved for ${mention(b.username)} — only they can join it.`
    : `Invitation emailed to ${esc(b.email)}.`, "mail"),

  "deal.joined": (b) => system(`<b>${esc(b.user)}</b> joined the deal.`, "user"),

  "roles.prompt": () => embed({
    icon: "users", title: "Choose your role",
    html: `<p>Both parties must select a role before the deal can continue.</p>
      <ul>
        <li><b>Sender</b> → the user who pays into escrow (buyer).</li>
        <li><b>Receiver</b> → the user who receives the payout (seller).</li>
      </ul>
      <p class="muted">If you are unsure which role to pick, ask a moderator —
      <b>not</b> the person you are dealing with.</p>`,
  }),

  "roles.picked": (b) => system(`<b>${esc(b.user)}</b> chose <b>${esc(b.choice)}</b>`, "users"),

  "roles.summary": (b) => embed({
    icon: "users", title: "Role confirmation",
    html: `<p>Both parties must confirm to proceed:</p>
      <ul><li><b>Sender</b> → ${esc(b.sender)}</li>
          <li><b>Receiver</b> → ${esc(b.receiver)}</li></ul>`,
  }),

  "roles.confirmed": (b) => system(`<b>${esc(b.user)}</b> confirmed the roles`, "check"),
  "roles.rejected": (b) => system(`<b>${esc(b.user)}</b> said the roles are incorrect — roles reset.`, "refresh"),

  "tos.prompt": (b) => embed({
    icon: "file", title: "Terms of service",
    html: `<p>Receiver (${mention(b.receiver)}): would you like to set custom terms
      for this transaction?</p>
      <p><b>Terms rules</b></p>
      <ul>
        <li>"No refund" alone is <b>not</b> a valid TOS — disclose all costs and requirements upfront.</li>
        <li><b>Accounts / tokens</b>: full access or not, token-only or email:pass:token, age, cap or no-cap.</li>
        <li><b>Tools / software</b>: system requirements, duration, leaked or cracked.</li>
        <li><b>Methods / guides</b>: saturation, minimum investment, tools or proxies needed, worldwide, patchable.</li>
      </ul>
      <p class="muted">You can edit the terms at most 3 times.</p>`,
  }),

  "tos.set": (b) => embed({
    icon: "file", title: "Terms of service", tone: "amber",
    html: `<p>${esc(b.text).replace(/\n/g, "<br>")}</p>
      <p class="muted">Set by ${esc(b.user)} · ${esc(b.edits_left)} edits left ·
      both parties must accept.</p>`,
  }),

  "tos.skipped": (b) => system(`<b>${esc(b.user)}</b> skipped custom terms — the default site terms apply.`, "file"),
  "tos.accepted": (b) => system(`<b>${esc(b.user)}</b> accepted the terms.`, "check"),
  "tos.rejected": (b) => system(`<b>${esc(b.user)}</b> rejected the terms — the receiver should edit them.`, "x"),

  "amount.prompt": (b, d) => embed({
    icon: "dollar", title: "Deal amount",
    html: `<p>${d.sender ? mention(d.sender.username) : "The sender"} states the
      amount the escrow should receive, in USD (e.g. 100.59) — they are the one
      paying it. ${d.receiver ? mention(d.receiver.username) : "The receiver"}
      then confirms it. The invoice is issued once both have agreed.</p>`,
  }),

  "amount.proposed": (b) => system(`<b>${esc(b.user)}</b> stated <b>${money(b.usd)}</b>`, "dollar"),

  "amount.matched": (b, d) => embed({
    icon: "dollar", title: "Confirm the amount",
    html: `<ul>
      <li><b>Amount</b> → ${money(b.usd)}</li>
      <li><b>Deal ID</b> → <code class="chip">${esc(d.code)}</code></li>
      </ul><p>Both parties must confirm to proceed.</p>`,
  }),

  "amount.confirmed": (b) => system(`<b>${esc(b.user)}</b> confirmed the amount`, "check"),
  "amount.rejected": (b) => system(`<b>${esc(b.user)}</b> rejected the amount — state it again.`, "x"),

  "invoice": (b, d) => embed({
    icon: "receipt", title: "Payment invoice", qr: `litecoin:${b.address}?amount=${b.amount_ltc}`,
    html: `<p>${mention(b.sender)} send the funds for this deal to the escrow
      address below. Copy the exact amount.</p>`,
    fields: [kv("Address", b.address, true),
             kv("Amount", `${b.amount_ltc} LTC ($${Number(b.amount_usd).toFixed(2)})`, true),
             kv("Deal ID", d.code, false)],
    footer: `1 LTC = $${Number(b.rate).toLocaleString()} · quoted for ${b.expires_minutes} min`,
  }),

  "invoice.reminder": (b) => embed({
    icon: "lock", tone: "grey", title: "Security reminder",
    html: `<p>Only ${mention(b.sender)} should send this payment. Do not share or
      forward the escrow address to anyone else.</p>
      <p class="muted">Awaiting the transaction<span class="dots"></span>
      — press <b>Check for payments</b> once you have sent it.</p>`,
  }),

  "payment.detected": (b) => embed({
    icon: "hourglass", tone: "amber", title: "Payment detected",
    badge: "Confirming", badgeTone: "amber",
    html: `<ul>
      <li><b>Status</b> → awaiting block confirmation<span class="dots"></span></li>
      <li><b>Amount</b> → <code class="chip">${esc(b.amount_ltc)} LTC</code> ($${Number(b.amount_usd||0).toFixed(2)})</li>
      <li><b>Confirmations</b> → <code class="chip">${esc(b.confirmations)}/${esc(b.required)}</code></li>
      <li><b>Transaction</b> → <a href="${esc(b.url)}" target="_blank" rel="noopener">${esc((b.txid||"").slice(0, 16))}…</a></li>
      <li><b>Sender</b> → ${mention(b.sender)}</li>
      <li><b>Receiver</b> → ${mention(b.receiver)}</li>
    </ul>`,
    footer: "Processing block receipt",
  }),

  "payment.underpaid": (b) => embed({
    icon: "alert", tone: "red", title: "Underpayment detected",
    html: `<p>Received <b>${esc(b.received_ltc)} LTC</b> but the deal expects
      <b>${esc(b.expected_ltc)} LTC</b>. Contact a moderator before continuing.</p>`,
  }),

  "payment.received": (b) => embed({
    icon: "shield-check", tone: "green", title: "Payment received", badge: "Confirmed",
    html: `<p>The payment is secured and has reached the required number of
      confirmations.</p>
      <ul>
        <li><b>Amount</b> → ${esc(b.amount_ltc)} LTC ($${Number(b.amount_usd||0).toFixed(2)})</li>
        <li><b>Confirmations</b> → ${esc(b.confirmations)}</li>
        <li><b>Transaction</b> → <a href="${esc(b.url)}" target="_blank" rel="noopener">view on explorer</a></li>
      </ul>
      <p><b>You may now proceed with the deal.</b><br>
      ${mention(b.receiver)} may now deliver to ${mention(b.sender)}.
      Once complete, the sender clicks <b>Release</b> to pay out the receiver.</p>`,
  }),

  "backup.reminder": () => embed({
    icon: "info", tone: "amber", title: "Add a backup contact",
    html: `<p>Add a backup contact (Telegram / Discord / Instagram) to your profile.
      If you lose access to your email without a backup on file, a moderator cannot
      verify you or recover funds.</p>`,
  }),

  "release.requested": (b) => embed({
    icon: "unlock", tone: "amber", title: "Confirm release",
    html: `<p>${mention(b.user)} is about to release the funds to ${mention(b.receiver)}.
      <b>Only confirm if everything was received as agreed.</b> This cannot be reversed.</p>`,
  }),

  "release.aborted": (b) => system(`<b>${esc(b.user)}</b> went back — funds stay in escrow.`, "arrow-left"),

  "release.confirmed": (b) => embed({
    icon: "check-circle", tone: "green", title: "Release confirmed by sender", badge: "Confirmed",
    html: `<p>The sender gave final confirmation for release.</p>
      <p><b>Next step:</b> ${mention(b.receiver)} provides an LTC address to receive the funds.</p>`,
  }),

  "cancel.requested": (b) => embed({
    icon: "x-circle", tone: "amber", title: "Cancellation requested",
    html: `<p>${mention(b.user)} requested to cancel this deal and refund the sender.
      ${b.reason ? "<br><b>Reason:</b> " + esc(b.reason) : ""}</p>
      <p class="muted">The other party must agree, or a moderator can decide.</p>`,
  }),

  "cancel.withdrawn": (b) => system(`<b>${esc(b.user)}</b> withdrew their cancellation request.`, "refresh"),

  "cancel.agreed": () => embed({
    icon: "refund", tone: "amber", title: "Refund agreed",
    html: `<p>Both parties agreed to cancel. The sender should now provide an LTC
      address to receive the refund.</p>`,
  }),

  "payout.prompt": (b) => embed({
    icon: "wallet", title: `${b.action} — payout address required`,
    html: `<p>${mention(b.who)} please provide the LTC address that should receive
      the funds. Double-check it: once confirmed the transaction cannot be reversed.</p>`,
  }),

  "payout.address": (b) => embed({
    icon: "wallet", title: "Confirm your LTC address",
    fields: [kv("Address", b.address, true), kv("Type", b.type, false),
             kv("Action", b.action, false)],
    html: `<p class="muted">Verify this address is correct. Once confirmed the
      transaction cannot be reversed.</p>`,
  }),

  "payout.processing": (b) => system(`Validating the address and broadcasting the transfer to <code class="chip">${esc(b.address)}</code><span class="dots"></span>`),

  "payout.failed": (b) => embed({
    icon: "x-circle", tone: "red", title: "Payout failed",
    html: `<p>${esc(b.error)}</p><p class="muted">Nothing was sent. Try again or
      contact a moderator.</p>`,
  }),

  "payout.sent": (b) => embed({
    icon: "send", tone: "green", title: "Payment released", badge: "Sent",
    fields: [kv("Amount sent", b.amount_ltc + " LTC", false),
             kv("To address", b.address, true),
             kv("Transaction", b.txid, true)],
    html: `<p><a href="${esc(b.url)}" target="_blank" rel="noopener">View on block explorer ${icon("external")}</a>
      · network fee ${esc(b.network_fee_ltc)} LTC${
        Number(b.platform_fee_ltc) > 0 ? " · service fee " + esc(b.platform_fee_ltc) + " LTC" : ""}</p>`,
  }),

  "deal.closed": (b) => embed({
    icon: "check-circle", tone: "green", title: "Deal complete", badge: "Success",
    html: `<p>Thanks for using ${esc(SITE)}. This deal is now marked as
      <b>${esc(b.status)}</b> and the transcript is stored on the deal page.</p>`,
  }),

  "rating.prompt": () => embed({
    icon: "star", title: "How was your experience?",
    html: `<p>Rate your trading partner — 1 is poor, 5 is excellent. Both sides
      rate independently and the rating shows on their profile.</p>`,
  }),

  "rating": (b) => system(`<b>${esc(b.user)}</b> rated the deal <b>${esc(b.stars)}/5</b>${
    b.comment ? ": " + esc(b.comment) : ""}`, "star"),

  "dispute.opened": (b) => embed({
    icon: "flag", tone: "red", title: "Moderator requested",
    html: `<p>${mention(b.user)} opened a dispute. The funds are frozen until a
      moderator resolves it.</p>${b.reason ? `<p><b>Reason:</b> ${esc(b.reason)}</p>` : ""}`,
  }),

  "dispute.resolved": (b) => embed({
    icon: "scale", tone: "amber", title: "Moderator decision",
    html: `<p>${mention(b.moderator)} resolved this dispute with a
      <b>${esc(b.action)}</b>.</p>`,
  }),

  "deal.cancelled": (b) => system(`<b>${esc(b.user)}</b> closed the ticket. ${esc(b.reason || "")}`, "x-circle"),
  "deal.expired": () => system("Ticket expired after inactivity.", "clock"),
  "backup.added": (b) => system(`<b>${esc(b.user)}</b> added a ${esc(b.field)} backup contact.`, "user"),
  "dev.simulated": (b) => system(`Simulated an inbound payment of ${esc(b.amount_ltc)} LTC (mock chain).`, "zap"),
};

function renderAttachments(list, dealCode) {
  if (!list || !list.length) return "";
  return `<div class="attachments">` + list.map(a => {
    const url = `/api/deals/${encodeURIComponent(dealCode)}/files/${a.id}`;
    if (a.kind === "image") {
      // Not lazy: the server does not know the image's dimensions, so the
      // element has no box until it loads, and an element with no box never
      // satisfies the lazy-loading heuristic - the screenshot simply never
      // appeared. Attachments are few, small and same-origin, so they load.
      return `<a class="attach-image" href="${url}" data-lightbox="${url}"
                 data-name="${esc(a.filename)}">
                <img src="${url}" alt="${esc(a.filename)}" decoding="async"></a>`;
    }
    return `<a class="attach-file" href="${url}" target="_blank" rel="noopener">
              <span class="ico">${icon("file")}</span>
              <span class="meta"><b>${esc(a.filename)}</b>
                <span class="muted">${fileSize(a.size)} · download</span></span>
            </a>`;
  }).join("") + `</div>`;
}

function avatarFor(username, extra) {
  return `<img class="avatar${extra ? " " + extra : ""}" loading="lazy" alt=""
            src="/api/users/${encodeURIComponent(username || "?")}/avatar">`;
}

function renderEvent(ev, deal) {
  if (ev.kind === "chat") {
    const staff = ev.body.staff;
    return `<div class="msg">
      ${avatarFor(ev.body.user, staff ? "staff" : "")}
      <div class="body">
        <div class="head"><span class="who${staff ? " staff" : ""}">${esc(ev.body.user)}</span>
          ${staff ? `<span class="tag staff">STAFF</span>` : ""}
          <span class="time">${fmtTime(ev.created_at)}</span></div>
        ${ev.body.text ? `<div class="text">${esc(ev.body.text)}</div>` : ""}
        ${renderAttachments(ev.body.attachments, deal.code)}
      </div></div>`;
  }
  const fn = RENDER[ev.kind];
  const html = fn ? fn(ev.body || {}, deal) : system(esc(ev.kind), "info");
  return `<div class="msg">
    <div class="avatar bot">${icon("snowflake")}</div>
    <div class="body">
      <div class="head"><span class="who bot">${BOT}</span>
        <span class="tag">APP</span>
        <span class="time">${fmtTime(ev.created_at)}</span></div>
      ${html}
    </div></div>`;
}

/* Click any inline image to view it full size. */
document.addEventListener("click", (ev) => {
  const link = ev.target.closest("[data-lightbox]");
  if (!link) return;
  ev.preventDefault();
  const url = link.getAttribute("data-lightbox");
  const name = link.getAttribute("data-name") || "";
  const back = document.createElement("div");
  back.className = "lightbox";
  back.innerHTML = `
    <div class="lightbox-bar">
      <span class="mono">${esc(name)}</span>
      <span>
        <a class="btn btn-sm" href="${url}" target="_blank" rel="noopener">${icon("external")} Open</a>
        <button class="btn btn-sm" data-close>${icon("x")} Close</button>
      </span>
    </div>
    <img src="${url}" alt="${esc(name)}">`;
  const close = () => { dropOverlay(back); back.remove(); };
  back.addEventListener("click", (e) => {
    if (e.target === back || e.target.closest("[data-close]")) close();
  });
  pushOverlay(back, close);
  document.body.appendChild(back);
});
