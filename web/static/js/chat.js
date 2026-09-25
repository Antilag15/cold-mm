/* Deal transcript renderers, shared by the deal room and the admin case view,
 * so a moderator reads exactly what the traders saw.
 *
 * Three shapes:  chat bubbles (people), compact activity lines (small state
 * changes) and embed cards (money moments: invoice, payment, payout, dispute).
 * Every value is escaped; events from before the multi-coin release (which
 * carry amount_ltc and no symbol) render too.
 */
"use strict";

const BOT = (CFG.site_name || "Escrow") + " bot";

function mention(name) {
  return name ? `<span class="mention">@${esc(name)}</span>` : "the other trader";
}

function payoutNotes(b) {
  const notes = [];
  if (Number(b.network_fee ?? b.network_fee_ltc) > 0) notes.push(`network fee ${esc(amt(b, "network_fee"))}`);
  if (Number(b.platform_fee ?? b.platform_fee_ltc) > 0) notes.push(`escrow fee ${esc(amt(b, "platform_fee"))}`);
  if (b.excess) notes.push(`${esc(b.excess)} ${esc(b.symbol)} returned to the buyer`);
  if (!notes.length) return "";
  const text = notes.join(" · ");
  return `<p class="small muted">${text.charAt(0).toUpperCase()}${text.slice(1)}</p>`;
}

function amt(b, key = "amount") {
  const value = b[key] !== undefined && b[key] !== null ? b[key] : b[key + "_ltc"];
  if (value === undefined || value === null) return "";
  return `${value} ${b.symbol || "LTC"}`;
}

function usdOf(value) {
  return value === undefined || value === null || value === "" ? "" : ` (${money(value)})`;
}

function txLink(url, txid, label) {
  if (!txid) return "";
  const text = label || shortAddr(txid, 10);
  return url ? `<a href="${esc(url)}" target="_blank" rel="noopener noreferrer">${esc(text)} ${icon("external", "sm")}</a>`
             : `<code class="chip">${esc(text)}</code>`;
}

function kvRow(label, value, copy) {
  return `<div><div class="k">${esc(label)}</div><div class="v"><span>${esc(value)}</span>${copy
    ? `<button class="btn btn-ghost btn-sm" type="button" data-copy="${esc(value)}" aria-label="Copy ${esc(label)}">${icon("copy", "sm")}</button>` : ""}</div></div>`;
}

function embed({ tone = "", icon: ico = "info", title = "", badge = "", badgeTone = "green", html = "", fields = null }) {
  return `<div class="embed ${tone}">
    <h4><span class="t">${icon(ico)}${esc(title)}</span>${badge ? `<span class="badge ${badgeTone}">${esc(badge)}</span>` : ""}</h4>
    ${html}${fields ? `<div class="kvs">${fields.join("")}</div>` : ""}</div>`;
}

function line(html, ico = "info") {
  return `<div class="sys">${icon(ico)}<span>${html}</span></div>`;
}

const RENDER = {
  "deal.created": (b, d) => embed({
    icon: "clipboard", title: "Deal opened",
    html: `<p>${mention(b.creator)} opened this deal${b.asset_label ? ` in <b>${esc(b.asset_label)}</b>` : ""}.</p>
      <p class="dim" style="white-space:pre-wrap">${esc(b.details)}</p>`,
  }),
  "guidelines": () => embed({
    tone: "amber", icon: "shield", title: "Before you start",
    html: `<ul>
      <li>Staff and the bot never message you first or ask you to pay anywhere else.</li>
      <li>Keep every agreement in this room — it is what a moderator reads in a dispute.</li>
      <li>Only pay the escrow address shown in this deal, on the network shown.</li>
      <li>Moving to calls or another app to "speed things up" is a common scam pattern.</li></ul>`,
  }),
  "invite.sent": b => line(b.username ? `Invite sent to ${mention(b.username)} — the seat is reserved for them.`
                                      : `Invite sent to ${esc(b.email)}.`, "mail"),
  "deal.joined": b => line(`${mention(b.user)} joined the deal.`, "user"),
  "roles.prompt": () => line("Both traders pick a role: <b>buyer</b> sends the money, <b>seller</b> delivers.", "users"),
  "roles.picked": b => line(`${mention(b.user)} chose <b>${esc(b.choice === "Sending" ? "Buyer (sending)" : b.choice === "Receiving" ? "Seller (receiving)" : b.choice)}</b>.`, "users"),
  "roles.summary": b => line(`Roles: ${mention(b.sender)} is the buyer, ${mention(b.receiver)} the seller. Both confirm.`, "users"),
  "roles.confirmed": b => line(`${mention(b.user)} confirmed the roles.`, "check"),
  "roles.rejected": b => line(`${mention(b.user)} said the roles are wrong — pick again.`, "refresh"),
  "tos.prompt": b => line(`${mention(b.receiver)} (seller) writes the terms, or uses the default terms.`, "file"),
  "tos.set": b => embed({
    icon: "file", title: "Terms of the deal", badge: `${b.edits_left} edits left`, badgeTone: "blue",
    html: `<p class="dim" style="white-space:pre-wrap">${esc(b.text)}</p><p class="small muted">Written by ${mention(b.user)}.</p>`,
  }),
  "tos.skipped": b => line(`${mention(b.user)} chose the site's default terms.`, "file"),
  "tos.accepted": b => line(`${mention(b.user)} accepted the terms.`, "check"),
  "tos.rejected": b => line(`${mention(b.user)} asked for different terms.`, "x"),
  "amount.prompt": () => line("The buyer states the amount in USD; the seller confirms it.", "dollar"),
  "amount.proposed": b => line(`${mention(b.user)} stated <b>${money(b.usd)}</b>${b.label ? ` in ${esc(b.label)}` : ""}.`, "dollar"),
  "amount.matched": () => "",
  "amount.confirmed": b => line(`${mention(b.user)} confirmed ${b.usd ? `<b>${money(b.usd)}</b>` : "the amount"}${b.label ? ` in ${esc(b.label)}` : ""}.`, "check"),
  "amount.rejected": b => line(`${mention(b.user)} rejected the amount — state it again.`, "x"),
  "asset.changed": b => line(`${mention(b.user)} switched the coin to <b>${esc(b.label)}</b> — the amount must be confirmed again.`, "refresh"),
  "invoice": (b, d) => embed({
    tone: "", icon: "receipt", title: `Invoice — ${b.label || "Litecoin"}`, badge: "Awaiting payment", badgeTone: "amber",
    html: `<p>${mention(b.sender)} sends <b>exactly ${esc(amt(b))}</b> to the escrow address, on <b>${esc(b.network || "Litecoin")}</b>.</p>`,
    fields: [kvRow("Escrow address", b.address, true), kvRow("Amount", amt(b), true),
             kvRow("Value", money(b.amount_usd), false),
             kvRow("Rate", `1 ${b.symbol || "LTC"} = $${b.rate}${b.price_source === "peg" ? " (peg)" : ""}`, false)]
      .concat(b.contract ? [kvRow("Token contract", b.contract, true)] : []),
  }),
  "invoice.reminder": () => "",
  "payment.detected": b => embed({
    tone: "amber", icon: "hourglass", title: "⏳ Payment detected", badge: "Confirming", badgeTone: "amber",
    html: `<p><b>${esc(amt(b))}</b>${usdOf(b.amount_usd)} reached the escrow address. Waiting for
      ${esc(b.required)} confirmations — ${txLink(b.url, b.txid)}.</p>`,
  }),
  "payment.underpaid": b => embed({
    tone: "red", icon: "alert", title: "⚠️ Payment is short",
    html: `<p>Received <b>${esc(amt(b, "received"))}</b> of <b>${esc(amt(b, "expected"))}</b>.
      ${b.shortfall ? `Send the remaining <b>${esc(b.shortfall)} ${esc(b.symbol)}</b> to the same address, or agree to cancel for a refund.`
                    : "Send the rest to the same address, or contact a moderator."}</p>`,
  }),
  "payment.received": b => embed({
    tone: "green", icon: "shield-check", title: "✅ Funds secured in escrow", badge: "Funded",
    html: `<p><b>${esc(amt(b))}</b>${usdOf(b.amount_usd)} is confirmed and held. ${mention(b.receiver)} can now deliver;
      ${mention(b.sender)} releases once it has arrived. ${txLink(b.url, b.txid, "view deposit")}</p>`,
  }),
  "payment.overpaid": b => embed({
    tone: "amber", icon: "info", title: "More than the invoice arrived",
    html: `<p><b>${esc(b.excess)} ${esc(b.symbol)}</b> extra. At release ${mention(b.sender)} chooses whether the
      receiver keeps it or it is returned.</p>`,
  }),
  "payment.dropped": () => embed({
    tone: "amber", icon: "alert", title: "Payment no longer visible",
    html: "<p>The payment that was seen dropped off the chain (replaced or reorganised). Waiting for payment again.</p>",
  }),
  "payment.wrong_asset": b => embed({
    tone: "red", icon: "alert", title: "❌ Wrong coin or network",
    html: `<p><b>${esc(b.symbol)}</b> arrived at this ${esc(b.expected)} deal address. It does not count towards the deal.
      A moderator has been alerted and can return it.</p>`,
  }),
  "payment.late": b => embed({
    tone: "red", icon: "alert", title: "⚠️ Payment after the deal closed",
    html: `<p>${esc(amt(b))} arrived after the deal was ${esc(b.previous)}. The funds are frozen and a moderator will
      return them or settle the deal with both of you. ${txLink(b.url, b.txid)}</p>`,
  }),
  "backup.reminder": () => line("Tip: add a backup contact in your profile so a moderator can reach you.", "info"),
  "backup.added": b => line(`${mention(b.user)} added a backup contact.`, "user"),
  "release.requested": b => line(`${mention(b.user)} started releasing the funds to ${mention(b.receiver)}.`, "unlock"),
  "release.aborted": b => line(`${mention(b.user)} went back — funds stay in escrow.`, "arrow-left"),
  "release.confirmed": b => embed({
    tone: "green", icon: "unlock", title: "🔓 Release confirmed",
    html: `<p>${mention(b.user)} confirmed the release. ${mention(b.receiver)} enters their payout address.
      ${b.excess === "return" ? "The overpayment goes back to the buyer." : ""}</p>`,
  }),
  "cancel.requested": b => embed({
    tone: "amber", icon: "undo", title: "Cancellation requested",
    html: `<p>${mention(b.user)} asked to cancel and refund the buyer.${b.reason && b.reason !== true ? ` <i>"${esc(b.reason)}"</i>` : ""}
      The other trader must agree, or a moderator decides.</p>`,
  }),
  "cancel.withdrawn": b => line(`${mention(b.user)} withdrew the cancellation request.`, "refresh"),
  "cancel.agreed": () => line("Both agreed to cancel — the buyer enters a refund address.", "undo"),
  "payout.prompt": b => line(`${mention(b.who)} enters the address to receive the ${esc((b.action || "").toLowerCase())}.`, "wallet"),
  "payout.address": b => {
    const network = b.network || "Litecoin";
    const type = b.type && !b.type.includes(network) ? ` (${esc(b.type)})` : "";
    return line(`Payout address set: <code class="chip">${esc(shortAddr(b.address, 10))}</code> on ${esc(network)}${type}.`, "wallet");
  },
  "payout.processing": b => line(`💸 Sending the payout to <code class="chip">${esc(shortAddr(b.address, 10))}</code><span class="dots"></span>`, "send"),
  "payout.failed": b => embed({ tone: "red", icon: "x-circle", title: "❌ Payout not sent", html: `<p>${esc(b.error)}</p>` }),
  "payout.delayed": b => embed({ tone: "amber", icon: "hourglass", title: "Payout delayed", html: `<p>${esc(b.error)}</p>` }),
  "payout.sent": b => embed({
    tone: "green", icon: "send", title: `💸 ${b.action === "Refund" ? "Refund" : "Payment"} sent`, badge: "On chain",
    html: `<p><b>${esc(amt(b))}</b> sent to <code class="chip">${esc(shortAddr(b.address, 10))}</code>. ${txLink(b.url, b.txid, "view transaction")}</p>
      ${payoutNotes(b)}`,
  }),
  "deal.closed": b => line(`Deal closed as <b>${esc(b.status === "completed" ? "released" : b.status)}</b>.`, "check-circle"),
  "rating.prompt": () => "",
  "rating": b => line(`${mention(b.user)} rated the deal ${"★".repeat(b.stars)}${"☆".repeat(5 - b.stars)}${b.comment ? ` — "${esc(b.comment)}"` : ""}`, "star"),
  "dispute.opened": b => embed({
    tone: "red", icon: "flag", title: "⚠️ Dispute opened",
    html: `<p>${mention(b.user)} asked a moderator to step in. Funds are frozen until they decide.${b.reason ? `<br><i>"${esc(b.reason)}"</i>` : ""}</p>`,
  }),
  "dispute.resolved": b => embed({
    tone: "amber", icon: "shield", title: "Moderator decision",
    html: `<p>${mention(b.moderator)} resolved the dispute with a <b>${esc(b.action)}</b>.</p>`,
  }),
  "dispute.dismissed": b => line(`${mention(b.moderator)} closed the dispute without moving funds. ${esc(b.note || "")}`, "shield"),
  "deal.cancelled": b => line(`${mention(b.user)} cancelled the deal.${b.reason ? ` "${esc(b.reason)}"` : ""}`, "x-circle"),
  "deal.expired": b => line(b.reason === "invoice"
    ? `⌛ The invoice expired unpaid. The address is still watched for ${esc(b.watch_hours || 72)}h in case a payment is on its way.`
    : "⌛ The ticket expired after a period of inactivity.", "clock"),
  "dev.simulated": b => line(`Simulated a deposit of ${esc(amt(b) || b.amount)} (test mode).`, "zap"),
  "recovery.queued": b => line(`${mention(b.moderator)} is recovering stray funds to <code class="chip">${esc(shortAddr(b.address, 10))}</code>.`, "shield"),
  "recovery.sent": b => line(`Recovered ${esc(amt(b))} — ${txLink(b.url, b.txid)}`, "send"),
};

function renderAttachments(dealCode, list) {
  if (!list || !list.length) return "";
  return `<div class="attachments">${list.map(a => {
    const url = `/api/deals/${encodeURIComponent(dealCode)}/files/${encodeURIComponent(a.id)}`;
    return a.kind === "image"
      ? `<a href="${url}" target="_blank" rel="noopener"><img src="${url}" alt="${esc(a.filename)}" loading="lazy"></a>`
      : `<a class="file" href="${url}">${icon("file", "sm")} ${esc(a.filename)} <span class="muted">${fileSize(a.size)}</span></a>`;
  }).join("")}</div>`;
}

function renderEvent(ev, deal, meId) {
  const b = ev.body || {};
  if (ev.kind === "chat") {
    const mine = meId && ev.user_id === meId;
    const role = b.staff ? `<span class="tag staff">staff</span>`
      : b.role === "sender" ? `<span class="tag">buyer</span>` : b.role === "receiver" ? `<span class="tag">seller</span>` : "";
    const name = ev.username || b.user || "unknown";
    return `<div class="msg${mine ? " mine" : ""}${b.staff ? " staff" : ""}" data-id="${ev.id}">
      <img class="avatar" src="/api/users/${encodeURIComponent(name)}/avatar" alt="" loading="lazy">
      <div class="body"><div class="meta"><b>${esc(name)}</b>${role}<time datetime="${new Date(ev.created_at * 1000).toISOString()}">${fmtTime(ev.created_at)}</time></div>
        ${b.text ? `<div class="bubble">${esc(b.text)}</div>` : ""}
        ${renderAttachments(deal.code, b.attachments)}</div></div>`;
  }
  const fn = RENDER[ev.kind];
  const html = fn ? fn(b, deal) : "";
  if (!html) return "";
  return `<div class="event" data-id="${ev.id}" title="${esc(new Date(ev.created_at * 1000).toLocaleString())}">${html}</div>`;
}
