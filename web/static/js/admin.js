/* Moderation console: disputes queue, case view, deals, users,
   wallet, database browser and the audit log. */
const ME = window.ME;
let dbPage = 1;

/* Every loader below talks to the network, so every call site has to survive
   the network being unhappy. Without this a failed tab load was an unhandled
   promise rejection and the console just sat there looking broken. */
function run(job) {
  return Promise.resolve()
    .then(job)
    .catch(err => toast(err.message || "That did not load.", "error"));
}

/* Deal codes reach these URLs from the ?deal= deep link as well as from our
   own rows, so they are always encoded. */
function adminDealApi(code) {
  return `/api/admin/deals/${encodeURIComponent(code)}`;
}

/* ------------------------------------------------------------------ tabs */
const LOADERS = {
  disputes: () => loadDisputes(),
  deals: () => loadDeals(),
  users: () => loadUsers(),
  wallet: () => loadAddresses(),
  data: () => loadTable(1),
  audit: () => loadAudit(),
};

document.querySelectorAll(".tab").forEach(tab => {
  tab.onclick = () => {
    document.querySelectorAll(".tab").forEach(t => t.classList.toggle("on", t === tab));
    const name = tab.dataset.tab;
    document.querySelectorAll("[data-panel]").forEach(p =>
      p.classList.toggle("hidden", p.dataset.panel !== name));
    const load = LOADERS[name];
    if (load) run(load);
  };
});

function ago(seconds) {
  if (seconds < 3600) return Math.max(1, Math.round(seconds / 60)) + "m";
  if (seconds < 86400) return Math.round(seconds / 3600) + "h";
  return Math.round(seconds / 86400) + "d";
}

/* -------------------------------------------------------------- disputes */
async function loadDisputes() {
  const { disputes } = await api("/api/admin/disputes");
  const badge = document.getElementById("dcount");
  badge.textContent = disputes.length;
  badge.classList.toggle("hidden", !disputes.length);

  document.getElementById("disputeList").innerHTML = disputes.length ? disputes.map(d => `
    <div class="card tight">
      <div class="row" style="justify-content:space-between;align-items:flex-start">
        <div>
          <div style="margin-bottom:4px">
            <code class="chip">${esc(d.code)}</code> ${statusBadge(d.status)}
            <span class="muted">waiting ${ago(d.opened_ago)}</span>
          </div>
          <div style="font-size:14px">
            <b>${money(d.amount_usd)}</b>
            ${d.held_ltc ? `<span class="muted"> · ${esc(d.held_ltc)} LTC held</span>` : ""}
            ${d.evidence ? `<span class="muted"> · ${d.evidence} file(s) of evidence</span>` : ""}
            ${d.notes ? `<span class="muted"> · ${d.notes} note(s)</span>` : ""}
          </div>
          <div class="muted" style="margin-top:5px">
            ${d.sender ? esc(d.sender.username) + " (sender)" : "—"} vs
            ${d.receiver ? esc(d.receiver.username) + " (receiver)" : "—"}
          </div>
          ${d.reason ? `<div style="margin-top:7px;font-size:13.5px">
             <b>Reason:</b> ${esc(d.reason)}</div>` : ""}
        </div>
        <button class="btn btn-primary" onclick="openCase(${jsArg(d.code)})">Open case ${icon("arrow-right")}</button>
      </div>
    </div>`).join("") :
    `<div class="card"><div class="empty"><div class="empty-ico">${icon("check-circle")}</div><h3>No open disputes</h3><p class="muted">Nothing is waiting for a moderator right now.</p></div></div>`;
}

/* ------------------------------------------------------------- case view */
/* Called from inline onclick handlers, so it reports its own failures. */
function openCase(code) {
  return run(() => loadCase(code));
}

async function loadCase(code) {
  const data = await api(`${adminDealApi(code)}/case`);
  const d = data.deal;
  // The case view lives in the disputes panel, so show that tab first —
  // it is reachable from any deal row, not just open disputes.
  document.querySelectorAll(".tab").forEach(t =>
    t.classList.toggle("on", t.dataset.tab === "disputes"));
  document.querySelectorAll("[data-panel]").forEach(p =>
    p.classList.toggle("hidden", p.dataset.panel !== "disputes"));
  document.getElementById("queueView").classList.add("hidden");
  const view = document.getElementById("caseView");
  view.classList.remove("hidden");

  const trader = (u, role) => u ? `
    <div class="trader-card">
      <div class="name">${esc(u.username)} <span class="muted">— ${esc(role)}</span></div>
      <div class="muted">${esc(u.email)}</div>
      <div style="margin-top:6px">${u.deals_done} completed · ${money(u.volume_usd)} volume
        · ${u.rating ? u.rating + "★" : "no rating"}</div>
      ${u.banned ? `<div class="badge red" style="margin-top:7px">suspended</div>` : `
        <button class="btn btn-sm btn-danger" style="margin-top:8px"
          onclick="banUser(${u.id}, ${jsArg(u.username)}, true)">Suspend</button>`}
    </div>` : "";

  view.innerHTML = `
    <button class="btn btn-sm" onclick="closeCase()">${icon("arrow-left")} Back to queue</button>
    <div class="row" style="margin:18px 0 6px"><h2 style="font-size:24px">Case <span class="mono">${esc(d.code)}</span></h2> ${statusBadge(d.status)}</div>
    <p class="muted" style="margin:0 0 18px">${esc(d.details)}</p>

    <div class="case-grid">
      <div>
        <h3 class="label-h">Full transcript</h3>
        <div class="case-feed" id="caseFeed"></div>

        ${data.attachments.length ? `
          <h3 class="label-h" style="margin-top:18px">Evidence (${data.attachments.length})</h3>
          <div class="evidence">${data.attachments.map(a => a.kind === "image"
            ? `<a class="attach-image" href="${a.url}" data-lightbox="${a.url}"
                  data-name="${esc(a.filename)}"><img src="${a.url}" alt=""></a>`
            : `<a class="attach-file" href="${a.url}" target="_blank" rel="noopener">
                 <span class="ico">${icon("file")}</span><span class="meta"><b>${esc(a.filename)}</b>
                 <span class="muted">by ${esc(a.by)}</span></span></a>`).join("")}
          </div>` : ""}
      </div>

      <div>
        <div class="card tight" style="margin-bottom:12px">
          <h3 class="label-h">${icon("coins")} On-chain facts</h3>
          <div class="kv-line"><span>Amount</span><b class="mono">${money(d.amount_usd)}</b></div>
          <div class="kv-line"><span>Held</span><b class="mono">${esc(d.funded_ltc || "0")} LTC</b></div>
          <div class="kv-line"><span>Confirmations</span><b class="mono">${d.confirmations}/${d.required_confirmations}</b></div>
          <div class="muted" style="margin-top:8px">Escrow address</div>
          <div class="mono" style="font-size:11.5px;word-break:break-all">${esc(d.deposit_address || "—")}</div>
          ${d.funding_txid ? `<div class="muted" style="margin-top:8px">Funding tx</div>
            <div class="mono" style="font-size:11.5px;word-break:break-all">${esc(d.funding_txid)}</div>` : ""}
        </div>

        ${trader(data.sender, "sender, paid in")}
        ${trader(data.receiver, "receiver, delivers")}

        ${RESOLVABLE.includes(d.status) ? `
        <div class="card tight" style="margin-bottom:12px">
          <h3 class="label-h">${icon("scale")} Decide</h3>
          <p class="muted" style="margin:0 0 12px">This moves real coins and cannot be undone.</p>
          <button class="btn btn-success btn-block" style="margin-bottom:8px"
            onclick="resolve(${jsArg(d.code)},'release')">${icon("check-circle")} Release to receiver</button>
          <button class="btn btn-block"
            onclick="resolve(${jsArg(d.code)},'refund')">${icon("refund")} Refund the sender</button>
        </div>` : `
        <div class="card tight" style="margin-bottom:12px">
          <h3 class="label-h">${icon("scale")} Decide</h3>
          <p class="muted" style="margin:0">This deal is <b>${esc(d.status)}</b> —
            ${d.status === "paying"
              ? "a payout is being broadcast right now."
              : "there is nothing to release or refund."}</p>
        </div>`}

        <div class="card tight">
          <h3 class="label-h">${icon("file")} Moderator notes</h3>
          <p class="muted" style="margin:0 0 10px">Private — traders never see these.</p>
          <textarea id="noteText" placeholder="What did you find?" style="min-height:80px"></textarea>
          <button class="btn btn-sm btn-primary btn-block" style="margin-top:8px"
            onclick="addNote(${jsArg(d.code)})">Save note</button>
          <div id="noteList" style="margin-top:12px">${renderNotes(data.notes)}</div>
        </div>
      </div>
    </div>`;

  document.getElementById("caseFeed").innerHTML =
    d.events.map(ev => renderEvent(ev, d)).join("");
}

function renderNotes(notes) {
  if (!notes.length) return `<span class="muted">No notes yet.</span>`;
  return notes.map(n => `<div class="note">${esc(n.note)}
    <div class="who">${esc(n.moderator)} · ${fmtAgo(n.created_at)}</div></div>`).join("");
}

function closeCase() {
  document.getElementById("caseView").classList.add("hidden");
  document.getElementById("queueView").classList.remove("hidden");
  run(loadDisputes);
}

async function addNote(code) {
  const box = document.getElementById("noteText");
  if (!box.value.trim()) return;
  try {
    const { notes } = await api(`${adminDealApi(code)}/notes`,
                                { body: { note: box.value } });
    box.value = "";
    document.getElementById("noteList").innerHTML = renderNotes(notes);
    toast("Note saved", "ok");
  } catch (err) { toast(err.message, "error"); }
}

function resolve(code, action) {
  modal(`
    <h2>${action === "release" ? "Force release" : "Force refund"} — ${esc(code)}</h2>
    <p class="muted" style="margin-top:-4px">
      Leave the address empty to let the receiving party submit their own.
      Entering one broadcasts the payout immediately and cannot be reversed.</p>
    <label class="field"><span>Destination LTC address (optional)</span>
      <input type="text" id="addr" placeholder="L… / M… / ltc1…"></label>
    <div class="modal-actions"><button class="btn" data-close>Cancel</button>
      <button class="btn btn-primary" id="ok">Confirm ${esc(action)}</button></div>`,
    (el, close) => {
      el.querySelector("[data-close]").onclick = close;
      el.querySelector("#ok").onclick = async (ev) => {
        const btn = ev.currentTarget;
        btn.disabled = true; btn.innerHTML = '<span class="spin"></span> Working…';
        try {
          await api(`/api/deals/${encodeURIComponent(code)}/action`, { body: {
            action: "admin." + action, address: el.querySelector("#addr").value.trim() } });
          toast("Done", "ok"); close(); closeCase(); run(loadDeals);
        } catch (err) {
          toast(err.message, "error");
          btn.disabled = false; btn.textContent = "Confirm " + action;
        }
      };
    });
}

/* ------------------------------------------------------------- deals tab */
const HOLDS_FUNDS = ["funded", "release_confirm", "payout_address", "paying",
                     "cancel_requested", "disputed"];
/* Everything that holds funds except `paying`: that one already has a
   broadcast in flight, and the server refuses to resolve it. */
const RESOLVABLE = HOLDS_FUNDS.filter(s => s !== "paying");

async function loadDeals() {
  const status = document.getElementById("dealFilter").value;
  const archived = document.getElementById("showArchived").checked;
  const query = [status ? "status=" + status : "", archived ? "archived=1" : ""]
    .filter(Boolean).join("&");
  const { deals } = await api("/api/admin/deals" + (query ? "?" + query : ""));
  document.getElementById("dealRows").innerHTML = deals.length ? deals.map(d => `
    <tr${d.archived ? ' style="opacity:.55"' : ""}>
      <td><a href="/deal/${esc(d.code)}"><code class="chip">${esc(d.code)}</code></a>
        ${d.archived ? '<span class="badge grey">archived</span>' : ""}</td>
      <td>${d.sender ? esc(d.sender) : "—"}</td>
      <td>${d.receiver ? esc(d.receiver) : "—"}</td>
      <td>${d.amount_usd ? money(d.amount_usd) : "—"}</td>
      <td>${d.funded_ltc ? esc(d.funded_ltc) + " LTC" : "—"}</td>
      <td>${statusBadge(d.status)}</td>
      <td style="white-space:nowrap">
        <button class="btn btn-sm" onclick="openCase(${jsArg(d.code)})">View chat</button>
        ${HOLDS_FUNDS.includes(d.status) ? `${RESOLVABLE.includes(d.status) ? `
          <button class="btn btn-sm btn-success" onclick="resolve(${jsArg(d.code)},'release')">Release</button>
          <button class="btn btn-sm" onclick="resolve(${jsArg(d.code)},'refund')">Refund</button>` : ""}
          <button class="btn btn-sm btn-danger" onclick="deleteDeal(${jsArg(d.code)}, false, true)">Delete</button>`
        : d.archived ? `
          <button class="btn btn-sm" onclick="restoreDeal(${jsArg(d.code)})">Restore</button>
          <button class="btn btn-sm btn-danger" onclick="deleteDeal(${jsArg(d.code)}, true, false)">Delete forever</button>`
        : `
          <button class="btn btn-sm btn-danger" onclick="deleteDeal(${jsArg(d.code)}, false, false)">Delete</button>`}
      </td>
    </tr>`).join("") :
    `<tr><td colspan="7" class="muted" style="padding:20px">Nothing here.</td></tr>`;
}

function deleteDeal(code, purge, holdsFunds) {
  modal(`
    <h2>${purge ? "Permanently delete" : "Delete"} ${esc(code)}</h2>
    <p class="muted" style="margin-top:-4px">
      ${purge
        ? "This erases the deal, its transcript and its evidence files. It cannot be undone."
        : "The deal is archived: hidden from everyone, but recoverable, and its transcript is kept."}</p>

    <div class="card tight" style="margin-bottom:14px">
      <div class="row" style="justify-content:space-between;align-items:center">
        <b style="font-size:14px">Escrow address balance</b>
        <button class="btn btn-sm" id="checkChain">Check on-chain</button>
      </div>
      <div class="muted" id="chainResult" style="margin-top:8px">
        Not checked. Nothing queries the blockchain unless you press the button.
      </div>
    </div>

    ${holdsFunds ? `<div class="warnbox" style="margin-bottom:14px">
        This deal's status says it may still be holding funds. Check the address
        first if you are not sure — deleting it removes the only record of which
        derivation index it used.</div>
      <label style="display:flex;gap:8px;align-items:center;font-size:14px;margin-bottom:12px">
        <input type="checkbox" id="force" style="width:auto">
        delete it anyway</label>` : ""}
    <label class="field"><span>Reason (for the audit log)</span>
      <input type="text" id="reason" placeholder="test data"></label>
    <div class="modal-actions"><button class="btn" data-close>Cancel</button>
      <button class="btn btn-danger" id="ok">${purge ? "Delete forever" : "Archive it"}</button></div>`,
    (el, close) => {
      let verified = false;
      el.querySelector("[data-close]").onclick = close;

      el.querySelector("#checkChain").onclick = async (ev) => {
        const btn = ev.currentTarget;
        const out = el.querySelector("#chainResult");
        btn.disabled = true; btn.innerHTML = '<span class="spin"></span> Checking…';
        try {
          const b = await api(`${adminDealApi(code)}/balance`);
          verified = true;
          out.innerHTML = b.empty
            ? `<span style="color:var(--success)">Empty — 0 LTC at
               <code class="chip">${esc(b.address)}</code>. Safe to delete.</span>`
            : `<span style="color:var(--danger)">Holds ${esc(b.balance_ltc)} LTC in
               ${b.utxos} output(s) at <code class="chip">${esc(b.address)}</code>.
               Move it before deleting.</span>`;
          if (!b.belongs_to_wallet) {
            out.innerHTML += `<br><span class="muted">This address was not
              derived from your current wallet seed.</span>`;
          }
        } catch (err) {
          out.innerHTML = `<span style="color:var(--warn)">${esc(err.message)}</span>`;
        }
        btn.disabled = false; btn.textContent = "Check on-chain";
      };

      el.querySelector("#ok").onclick = async (ev) => {
        const btn = ev.currentTarget;
        btn.disabled = true; btn.innerHTML = '<span class="spin"></span> Working…';
        try {
          const forceBox = el.querySelector("#force");
          if (holdsFunds && !(forceBox && forceBox.checked)) {
            throw new Error("Tick 'delete it anyway' to confirm.");
          }
          const res = await api(`${adminDealApi(code)}`, {
            method: "DELETE",
            body: { purge, force: !!(forceBox && forceBox.checked),
                    check_chain: verified,
                    reason: el.querySelector("#reason").value } });
          toast(`${code} ${res.mode}`, "ok");
          close(); run(loadDeals);
        } catch (err) {
          toast(err.message, "error");
          btn.disabled = false; btn.textContent = purge ? "Delete forever" : "Archive it";
        }
      };
    });
}

async function restoreDeal(code) {
  try {
    await api(`${adminDealApi(code)}/restore`, { body: {} });
    toast(code + " restored", "ok");
    await loadDeals();
  } catch (err) { toast(err.message, "error"); }
}

const CLEANUP_STATUSES = ["completed", "refunded", "cancelled", "expired",
                          "awaiting_partner", "roles", "role_confirm", "tos",
                          "amount", "awaiting_payment"];
const FUNDED_CLEANUP_STATUSES = ["funded", "release_confirm", "payout_address",
                                 "paying", "cancel_requested", "disputed"];

function openCleanup() {
  modal(`
    <h2>Bulk delete deals</h2>
    <p class="muted" style="margin-top:-4px">
      Only statuses that cannot be holding funds are offered. Every deal is still
      checked on-chain before it goes.</p>
    <div style="max-height:190px;overflow:auto;border:1px solid var(--line);
                border-radius:9px;padding:10px;margin-bottom:12px">
      ${CLEANUP_STATUSES.map(s => `
        <label style="display:flex;gap:8px;align-items:center;font-size:14px;padding:3px 0">
          <input type="checkbox" value="${s}" class="cst" style="width:auto"
            ${["completed","refunded","cancelled","expired"].includes(s) ? "checked" : ""}>
          ${statusBadge(s)}</label>`).join("")}
      ${FUNDED_CLEANUP_STATUSES.map(s => `
        <label class="cst-funded hidden"
               style="display:flex;gap:8px;align-items:center;font-size:14px;padding:3px 0">
          <input type="checkbox" value="${s}" class="cst" style="width:auto">
          ${statusBadge(s)} <span class="muted">verified empty first</span></label>`).join("")}
    </div>
    <label style="display:flex;gap:8px;align-items:center;font-size:14px;margin-bottom:6px">
      <input type="checkbox" id="purge" style="width:auto"> permanently erase
      (otherwise archive, which is reversible)</label>
    <label style="display:flex;gap:8px;align-items:center;font-size:14px;margin-bottom:6px">
      <input type="checkbox" id="checkChain" style="width:auto"> check each escrow
      address on-chain first (slower, uses one API call per deal)</label>
    <label style="display:flex;gap:8px;align-items:center;font-size:14px">
      <input type="checkbox" id="force" style="width:auto"> also delete deals whose
      status says they hold funds</label>
    <div id="preview" class="muted" style="margin-top:12px"></div>
    <div class="modal-actions"><button class="btn" data-close>Cancel</button>
      <button class="btn" id="dry">Preview</button>
      <button class="btn btn-danger hidden" id="go">Delete them</button></div>`,
    (el, close) => {
      const chosen = () => [...el.querySelectorAll(".cst:checked")].map(c => c.value);
      const opts = () => ({
        statuses: chosen(),
        purge: el.querySelector("#purge").checked,
        check_chain: el.querySelector("#checkChain").checked,
        force: el.querySelector("#force").checked,
      });
      el.querySelector("[data-close]").onclick = close;

      el.querySelector("#force").onchange = (ev) => {
        el.querySelectorAll(".cst-funded").forEach(row =>
          row.classList.toggle("hidden", !ev.target.checked));
      };

      el.querySelector("#dry").onclick = async () => {
        try {
          const res = await api("/api/admin/deals/cleanup",
                                { body: { ...opts(), dry_run: true } });
          el.querySelector("#preview").innerHTML = `
            <b style="color:var(--text)">${res.would_delete} deal(s)</b> would be
            ${res.purge ? "permanently erased" : "archived"}.
            ${res.blocked.length ? `<br><span style="color:var(--warn)">
              ${res.blocked.length} skipped because they still hold funds:</span>
              <br>${res.blocked.slice(0, 5).map(b => esc(b.reason)).join("<br>")}` : ""}`;
          el.querySelector("#go").classList.toggle("hidden", !res.would_delete);
        } catch (err) { toast(err.message, "error"); }
      };

      el.querySelector("#go").onclick = async (ev) => {
        const btn = ev.currentTarget;
        btn.disabled = true; btn.innerHTML = '<span class="spin"></span> Deleting…';
        try {
          const res = await api("/api/admin/deals/cleanup",
                                { body: { ...opts(), dry_run: false, reason: "bulk cleanup" } });
          toast(`${res.deleted} deal(s) ${res.purge ? "erased" : "archived"}`
                + (res.index_reset ? " · address index reset to 0" : ""), "ok");
          close(); run(loadDeals);
        } catch (err) {
          toast(err.message, "error");
          btn.disabled = false; btn.textContent = "Delete them";
        }
      };
    });
}

/* ------------------------------------------------------------- users tab */
async function loadUsers() {
  const q = document.getElementById("userSearch").value.trim();
  const { users } = await api("/api/admin/users" + (q ? "?q=" + encodeURIComponent(q) : ""));
  document.getElementById("userRows").innerHTML = users.length ? users.map(u => `
    <tr>
      <td><b>${esc(u.username)}</b>${u.is_admin ? ' <span class="badge blue">staff</span>' : ""}</td>
      <td class="muted">${esc(u.email)}</td>
      <td>${u.deals_done}</td>
      <td>${money(u.volume_usd)}</td>
      <td>${u.rating ? u.rating + "★" : "—"}</td>
      <td>${u.open_deals}</td>
      <td>${u.banned ? '<span class="badge red">suspended</span>' : '<span class="badge green">active</span>'}</td>
      <td style="white-space:nowrap">${u.is_admin ? "" : `
        ${u.banned
          ? `<button class="btn btn-sm" onclick="banUser(${u.id},${jsArg(u.username)},false)">Unban</button>`
          : `<button class="btn btn-sm btn-danger" onclick="banUser(${u.id},${jsArg(u.username)},true)">Suspend</button>`}
        <button class="btn btn-sm btn-danger"
          onclick="deleteUser(${u.id},${jsArg(u.username)})">Delete</button>`}</td>
    </tr>`).join("") :
    `<tr><td colspan="8" class="muted" style="padding:20px">No users match.</td></tr>`;
}

function banUser(id, username, banned) {
  if (!banned) {
    run(() => api(`/api/admin/users/${id}/ban`, { body: { banned: false } })
      .then(() => { toast(username + " reinstated", "ok"); return loadUsers(); }));
    return;
  }
  modal(`
    <h2>Suspend ${esc(username)}</h2>
    <p class="muted" style="margin-top:-4px">
      They are signed out immediately and cannot sign back in. Deals holding
      coins must be resolved first — the server refuses otherwise.</p>
    <label class="field"><span>Reason (kept internally)</span>
      <input type="text" id="reason" placeholder="Scam attempt on AMM-…"></label>
    <div class="modal-actions"><button class="btn" data-close>Cancel</button>
      <button class="btn btn-danger" id="ok">Suspend account</button></div>`,
    (el, close) => {
      el.querySelector("[data-close]").onclick = close;
      el.querySelector("#ok").onclick = async () => {
        try {
          await api(`/api/admin/users/${id}/ban`, { body: {
            banned: true, reason: el.querySelector("#reason").value } });
          toast(username + " suspended", "ok");
          close(); await loadUsers();
        } catch (err) { toast(err.message, "error"); }
      };
    });
}

function deleteUser(id, username) {
  modal(`
    <h2>Delete ${esc(username)}</h2>
    <p class="muted" style="margin-top:-4px">
      Removes the account permanently. It is refused if the user still appears
      in any deal — suspend them instead so the record stays intact.</p>
    <label class="field"><span>Reason (for the audit log)</span>
      <input type="text" id="reason" placeholder="test account"></label>
    <div class="modal-actions"><button class="btn" data-close>Cancel</button>
      <button class="btn btn-danger" id="ok">Delete account</button></div>`,
    (el, close) => {
      el.querySelector("[data-close]").onclick = close;
      el.querySelector("#ok").onclick = async (ev) => {
        const btn = ev.currentTarget;
        btn.disabled = true; btn.innerHTML = '<span class="spin"></span> Deleting…';
        try {
          await api(`/api/admin/users/${id}`, {
            method: "DELETE", body: { reason: el.querySelector("#reason").value } });
          toast(username + " deleted", "ok");
          close(); await loadUsers();
        } catch (err) {
          toast(err.message, "error");
          btn.disabled = false; btn.textContent = "Delete account";
        }
      };
    });
}

function openUserCleanup() {
  modal(`
    <h2>Bulk delete accounts</h2>
    <p class="muted" style="margin-top:-4px">
      Deletes every account that appears in no deal at all. Moderators, your own
      account, and anyone still attached to a deal are always skipped.</p>
    <label class="field"><span>Limit to names or emails containing (optional)</span>
      <input type="text" id="pattern" placeholder="example.com"></label>
    <div id="upreview" class="muted"></div>
    <div class="modal-actions"><button class="btn" data-close>Cancel</button>
      <button class="btn" id="dry">Preview</button>
      <button class="btn btn-danger hidden" id="go">Delete them</button></div>`,
    (el, close) => {
      const opts = () => ({ pattern: el.querySelector("#pattern").value.trim() });
      el.querySelector("[data-close]").onclick = close;

      el.querySelector("#dry").onclick = async () => {
        try {
          const res = await api("/api/admin/users/cleanup",
                                { body: { ...opts(), dry_run: true } });
          el.querySelector("#upreview").innerHTML = `
            <b style="color:var(--text)">${res.would_delete} account(s)</b> would be deleted.
            ${res.eligible.length ? `<br>${res.eligible.slice(0, 8)
                .map(u => esc(u.username)).join(", ")}${
                res.eligible.length > 8 ? ` +${res.eligible.length - 8} more` : ""}` : ""}
            ${res.blocked.length ? `<br><span style="color:var(--warn)">
              ${res.blocked.length} skipped (in a deal, moderator, or you).</span>` : ""}`;
          el.querySelector("#go").classList.toggle("hidden", !res.would_delete);
        } catch (err) { toast(err.message, "error"); }
      };

      el.querySelector("#go").onclick = async (ev) => {
        const btn = ev.currentTarget;
        btn.disabled = true; btn.innerHTML = '<span class="spin"></span> Deleting…';
        try {
          const res = await api("/api/admin/users/cleanup", { body: {
            ...opts(), dry_run: false, reason: "bulk cleanup" } });
          toast(`${res.deleted} account(s) deleted`, "ok");
          close(); await loadUsers();
        } catch (err) {
          toast(err.message, "error");
          btn.disabled = false; btn.textContent = "Delete them";
        }
      };
    });
}

/* ------------------------------------------------------------ wallet tab */
let ADDRESSES = [];

async function loadAddresses() {
  const data = await api("/api/admin/wallet/addresses");
  ADDRESSES = data.addresses;
  const notice = document.getElementById("keyNotice");
  notice.innerHTML = data.keys_exposed
    ? `<b>Key export is ON.</b> Anyone who reaches this page with your session
       can take every deal's coins. Each reveal is written to the audit log with
       your name and IP. Turn it off with <code>WALLET_EXPOSE_KEYS=false</code>
       when you are done.`
    : `<b>Key export is off.</b> Addresses are shown, private keys are not.
       To enable it, set <code>WALLET_EXPOSE_KEYS=true</code> in <code>.env</code>
       and restart — or keep it off and use
       <code>tools/wallet_tool.py key &lt;DEAL&gt; --private</code> in a terminal,
       which never puts a key in a browser.`;
  renderAddresses();
}

function renderAddresses() {
  const term = document.getElementById("addrSearch").value.trim().toLowerCase();
  const rows = ADDRESSES.filter(a => !term
    || (a.address || "").toLowerCase().includes(term)
    || (a.code || "").toLowerCase().includes(term)
    || String(a.index) === term);

  document.getElementById("addrRows").innerHTML = rows.length ? rows.map(a => `
    <tr${a.archived ? ' style="opacity:.6"' : ""}>
      <td><b>${a.index}</b></td>
      <td class="muted mono" style="font-size:12px">${esc(a.path)}</td>
      <td>
        <code class="chip">${esc(a.address || a.derived)}</code>
        ${!a.matches_wallet ? '<div class="badge red" style="margin-top:5px">seed mismatch</div>' : ""}
      </td>
      <td>${a.code ? `<a href="/deal/${esc(a.code)}"><code class="chip">${esc(a.code)}</code></a>`
                   : '<span class="muted">no deal</span>'}</td>
      <td>${statusBadge(a.status)}</td>
      <td id="bal-${a.index}"><button class="btn btn-sm"
            onclick="checkBalance(${a.index})">Check</button></td>
      <td style="white-space:nowrap">
        <button class="btn btn-sm" data-copy="${esc(a.address || a.derived)}">Copy</button>
        <button class="btn btn-sm btn-danger" onclick="revealKey(${a.index})">Private key</button>
      </td>
    </tr>`).join("") :
    `<tr><td colspan="7" class="muted" style="padding:20px">No addresses yet.</td></tr>`;
}

document.getElementById("addrSearch").addEventListener("input", renderAddresses);

async function checkBalance(index) {
  const cell = document.getElementById("bal-" + index);
  cell.innerHTML = '<span class="spin"></span>';
  try {
    const b = await api(`/api/admin/wallet/balance/${index}`);
    cell.innerHTML = Number(b.balance_litoshi) > 0
      ? `<b>${esc(b.balance_ltc)}</b> <span class="muted">LTC</span>`
      : `<span class="muted">empty</span>`;
  } catch (err) {
    cell.innerHTML = `<span class="muted" title="${esc(err.message)}">unavailable</span>`;
  }
}

function revealKey(index) {
  const entry = ADDRESSES.find(a => a.index === index) || {};
  modal(`
    <h2>Reveal private key</h2>
    <div class="warnbox" style="margin-bottom:16px">
      This key alone can spend everything at
      <code>${esc(entry.address || "")}</code>. It cannot be changed or revoked —
      the only way to undo a leak is to move the coins. Reveal it only on a
      machine you trust, and never paste it into a chat or a website.
    </div>
    <div class="muted" style="margin-bottom:14px">
      Derivation <code>${esc(entry.path || "")}</code>
      ${entry.code ? `· deal <code>${esc(entry.code)}</code>` : ""}<br>
      This reveal is recorded in the audit log with your name and IP address.
    </div>
    <div id="keyOut"></div>
    <div class="modal-actions">
      <button class="btn" data-close>Cancel</button>
      <button class="btn btn-danger" id="ok">Show the key</button>
    </div>`, (el, close) => {
    el.querySelector("[data-close]").onclick = close;
    el.querySelector("#ok").onclick = async (ev) => {
      const btn = ev.currentTarget;
      btn.disabled = true; btn.innerHTML = '<span class="spin"></span> Revealing…';
      try {
        const res = await api("/api/admin/wallet/key", { body: { index } });
        btn.remove();
        el.querySelector("#keyOut").innerHTML = `
          <label class="field"><span>Private key (WIF)</span>
            <input type="text" readonly id="wif" value="${esc(res.wif)}"
                   style="font-family:var(--mono);font-size:13px"></label>
          <div class="row" style="gap:8px;margin-top:-6px">
            <button class="btn btn-sm" data-copy="${esc(res.wif)}">Copy key</button>
            <span class="muted" id="wifTimer">hides in 60s</span>
          </div>`;
        el.querySelector("#wif").select();
        let left = 60;
        const timer = setInterval(() => {
          left -= 1;
          const label = el.querySelector("#wifTimer");
          if (!label) return clearInterval(timer);
          label.textContent = `hides in ${left}s`;
          if (left <= 0) { clearInterval(timer); close(); toast("Key hidden again"); }
        }, 1000);
      } catch (err) {
        toast(err.message, "error");
        btn.disabled = false; btn.textContent = "Show the key";
      }
    };
  });
}

/* ---------------------------------------------------------- database tab */
async function loadTable(page) {
  dbPage = page || dbPage;
  const table = document.getElementById("dbTable").value;
  const q = document.getElementById("dbSearch").value.trim();
  const data = await api(`/api/admin/db/${table}?page=${dbPage}`
                         + (q ? "&q=" + encodeURIComponent(q) : ""));
  const head = document.getElementById("dbHead");
  const body = document.getElementById("dbRows");

  if (!data.rows.length) {
    head.innerHTML = "";
    body.innerHTML = `<tr><td class="muted" style="padding:20px">No rows.</td></tr>`;
  } else {
    head.innerHTML = "<tr>" + data.columns.map(c =>
      `<th>${esc(c.replace(/_/g, " "))}</th>`).join("") + "</tr>";
    body.innerHTML = data.rows.map(row => "<tr>" + data.columns.map(c =>
      `<td class="wrap">${formatCell(c, row[c])}</td>`).join("") + "</tr>").join("");
  }
  document.getElementById("dbCount").textContent =
    `${data.total} row(s) · page ${data.page} of ${data.pages}`;
  document.getElementById("dbPrev").disabled = data.page <= 1;
  document.getElementById("dbNext").disabled = data.page >= data.pages;
}

function formatCell(column, value) {
  if (value === null || value === undefined || value === "") return '<span class="muted">—</span>';
  if (/(_at|_ago)$/.test(column) && typeof value === "number" && value > 1e9) {
    return `<span title="${new Date(value * 1000).toISOString()}">${fmtAgo(value)}</span>`;
  }
  if (column === "code") return `<a href="/deal/${esc(value)}"><code class="chip">${esc(value)}</code></a>`;
  if (column === "status") return statusBadge(value);
  if (/litoshi|fee$/.test(column) && typeof value === "number") {
    return (value / 1e8).toFixed(8) + " LTC";
  }
  if (column === "banned" || column === "is_admin" || column === "staff") {
    return value ? "yes" : "no";
  }
  const text = String(value);
  return esc(text.length > 160 ? text.slice(0, 160) + "…" : text);
}

document.getElementById("dbPrev").onclick = () => run(() => loadTable(dbPage - 1));
document.getElementById("dbNext").onclick = () => run(() => loadTable(dbPage + 1));
document.getElementById("dbTable").onchange = () => run(() => loadTable(1));

function exportTable() {
  const table = document.getElementById("dbTable").value;
  const q = document.getElementById("dbSearch").value.trim();
  location.href = `/api/admin/db/${table}/export.csv` + (q ? "?q=" + encodeURIComponent(q) : "");
}

function backupDb() {
  toast("Preparing snapshot…");
  location.href = "/api/admin/db/backup";
}

/* --------------------------------------------------------------- audit tab */
async function loadAudit() {
  const { audit } = await api("/api/admin/audit");
  document.getElementById("auditRows").innerHTML = audit.length ? audit.map(a => `
    <tr>
      <td class="muted">${fmtAgo(a.created_at)}</td>
      <td>${esc(a.moderator)}</td>
      <td><code class="chip">${esc(a.action)}</code></td>
      <td>${esc(a.target_type)} ${esc(a.target_id)}</td>
      <td class="wrap muted">${esc(a.detail)}</td>
    </tr>`).join("") :
    `<tr><td colspan="5" class="muted" style="padding:20px">Nothing logged yet.</td></tr>`;
}

/* ------------------------------------------------------------------ init */
/* The same card in two places: the disputes queue shows the money settings,
   the wallet tab shows whether keys can be exported. */
function walletCard(w, rows, xpubNote) {
  const kvRow = ([label, value]) => `
    <div class="kv-line"><span>${esc(label)}</span><b>${value}</b></div>`;
  return `<h3 class="label-h">${icon("wallet")} Escrow wallet</h3>
    ${[["Network", `${esc(w.network)} · ${esc(w.provider)}`],
       ["Derivation", `<span class="mono">${esc(w.path)}/0/n</span>`],
       ["Confirmations", esc(w.required_confirmations)],
       ...rows].map(kvRow).join("")}
    <div class="muted" style="margin-top:12px">Account xpub${xpubNote}</div>
    <div class="address-box" style="margin-top:6px;font-size:11.5px">${esc(w.xpub)}</div>`;
}

api("/api/admin/wallet").then(w => {
  const walletTab = document.getElementById("walletCard");
  if (walletTab) {
    walletTab.innerHTML = walletCard(w, [
      ["Key export", w.keys_exposed ? '<span class="badge red">enabled</span>'
                                    : '<span class="badge green">disabled</span>'],
    ], ' <span class="muted">(watch-only, safe to share)</span>');
  }
  document.getElementById("wallet").innerHTML = walletCard(w, [
    ["Fee rate", `${esc(w.fee_rate)} litoshi/vB`],
    ["Service fee", `${esc(w.platform_fee_percent)}%`],
  ], "");
}).catch(err => toast(err.message, "error"));

const deepLink = new URLSearchParams(location.search).get("deal");
run(deepLink ? () => loadDisputes().then(() => loadCase(deepLink)) : loadDisputes);

/* Only the queue refreshes itself, and only while you are looking at it: a
   moderator reading a case does not want the page moving underneath them. */
setInterval(() => {
  if (document.hidden) return;
  if (document.querySelector('.tab[data-tab="disputes"]').classList.contains("on")
      && document.getElementById("caseView").classList.contains("hidden")) {
    run(loadDisputes);
  }
}, 20000);
