/* The deals list: table, mini stats, create/join and profile modals. */
const ME = window.ME;

const CLOSED = ["completed", "refunded", "cancelled", "expired"];
const ROLE = {
  sender: ["arrow-up-right", "Sending"],
  receiver: ["inbox", "Receiving"],
};

function avatarImg(name) {
  return `<img src="/api/users/${encodeURIComponent(name)}/avatar" alt="" loading="lazy">`;
}

function dealRow(d) {
  const details = d.details || "";
  const partner = d.invited
    ? `<span class="who-cell">${avatarImg(d.invited_by)}
         <span>@${esc(d.invited_by)} <span class="muted">invited you</span></span></span>`
    : d.partner
      ? `<span class="who-cell">${avatarImg(d.partner)}<span>@${esc(d.partner)}</span></span>`
      : `<span class="muted">Waiting for partner</span>`;
  const [roleIcon, roleLabel] = ROLE[d.role] || [null, null];
  return `
    <tr tabindex="0" role="link" data-open="/deal/${esc(d.code)}">
      <td class="c-deal"><div class="deal-cell">
        <span class="title" title="${esc(details)}">${esc(details) || "Untitled deal"}</span>
        <span class="code">${esc(d.code)}${d.invited
          ? ' <span class="badge blue" style="margin-left:6px">Invitation</span>' : ""}</span>
      </div></td>
      <td class="c-role">${roleIcon
        ? `<span class="role">${icon(roleIcon)} ${roleLabel}</span>`
        : '<span class="muted">—</span>'}</td>
      <td class="c-partner">${partner}</td>
      <td class="c-amount num amount${d.amount_usd ? "" : " is-empty"}">${d.amount_usd ? money(d.amount_usd) : '<span class="muted">—</span>'}</td>
      <td class="c-status">${statusBadge(d.status)}</td>
      <td class="c-updated num muted">${fmtAgo(d.updated_at)}</td>
    </tr>`;
}

function emptyRow(filter) {
  const text = {
    all: ["No deals yet", "Open your first escrow deal, or join a partner's deal with the ID they sent you."],
    active: ["Nothing in progress", "Every deal you are part of is closed. Start a new one any time."],
    closed: ["No closed deals yet", "Completed, refunded and cancelled deals will collect here."],
  }[filter];
  return `
    <tr class="empty-row"><td colspan="6">
      <div class="empty">
        <div class="empty-ico">${icon("inbox")}</div>
        <h3>${text[0]}</h3>
        <p class="muted">${text[1]}</p>
        ${filter === "closed" ? "" : `<div class="row">
          <button class="btn btn-primary" onclick="openCreate()">${icon("plus")} New deal</button>
          <button class="btn" onclick="openJoin()">${icon("hash")} Join with deal ID</button>
        </div>`}
      </div>
    </td></tr>`;
}

let DEALS = [];
let filter = "all";
let lastRows = "";

function visibleDeals() {
  if (filter === "active") return DEALS.filter(d => !CLOSED.includes(d.status));
  if (filter === "closed") return DEALS.filter(d => CLOSED.includes(d.status));
  return DEALS;
}

function renderDeals() {
  const shown = visibleDeals();
  const html = shown.length ? shown.map(dealRow).join("") : emptyRow(filter);
  // Repainting an unchanged table throws away the row the keyboard was on.
  if (html !== lastRows) {
    lastRows = html;
    document.getElementById("rows").innerHTML = html;
  }
  const active = DEALS.filter(d => !CLOSED.includes(d.status)).length;
  const counts = { all: DEALS.length, active, closed: DEALS.length - active };
  document.querySelectorAll("#dealFilter [data-n]").forEach(el => {
    el.textContent = counts[el.dataset.n] || "";
  });
}

async function load(quiet = false) {
  try {
    DEALS = (await api("/api/deals")).deals;
    renderDeals();
  } catch (err) {
    if (!quiet) toast(err.message, "error");
  }
}

document.getElementById("dealFilter").addEventListener("click", (ev) => {
  const button = ev.target.closest("[data-filter]");
  if (!button) return;
  filter = button.dataset.filter;
  document.querySelectorAll("#dealFilter [data-filter]").forEach(b => {
    b.classList.toggle("on", b === button);
    b.setAttribute("aria-selected", String(b === button));
  });
  renderDeals();
});

/* One delegated handler for the whole table, so each row does not need its
   own inline onclick - and keyboard users get the same behaviour. */
document.getElementById("rows").addEventListener("click", (ev) => {
  const row = ev.target.closest("[data-open]");
  if (row) location.href = row.dataset.open;
});
document.getElementById("rows").addEventListener("keydown", (ev) => {
  if (ev.key !== "Enter" && ev.key !== " ") return;
  const row = ev.target.closest("[data-open]");
  if (row) { ev.preventDefault(); location.href = row.dataset.open; }
});

async function loadStats() {
  try {
    const s = await api("/api/me/stats");
    const tile = (ico, label, value) => `
      <div class="stat"><div class="k">${icon(ico)} ${label}</div><div class="v">${value}</div></div>`;
    document.getElementById("miniStats").innerHTML =
      tile("activity", "Open right now", s.open) +
      tile("check-circle", "Completed", s.completed) +
      tile("dollar", "Volume settled", money(s.volume_usd)) +
      tile("star", "Completion rate", `${s.completion_rate}%`);
  } catch (err) { /* non-critical */ }
}

/* --------------------------------------------------------------- modals */
function openCreate() {
  modal(`
    <h2>New escrow deal</h2>
    <p class="muted tight-top">
      Describe the trade. Your partner joins with the deal ID or the invite link.</p>
    <label class="field"><span>What is being traded?</span>
      <textarea id="details" placeholder="e.g. Selling a 2019 aged account, email:pass:token, full access, buyer pays first via escrow."></textarea></label>
    <label class="field"><span>Invite your partner (optional)</span>
      <input type="text" id="invite" placeholder="@username or partner@example.com"></label>
    <p class="muted tight-top">
      Inviting by <b>@username</b> reserves the deal for that account — nobody
      else can join it, even with the link.</p>
    <div class="modal-actions">
      <button class="btn" data-close>Cancel</button>
      <button class="btn btn-primary" id="go">Create deal</button>
    </div>`, (el, close) => {
    el.querySelector("[data-close]").onclick = close;
    el.querySelector("#details").focus();
    el.querySelector("#go").onclick = (ev) =>
      withSpinner(ev.currentTarget, "Creating…", async () => {
        const res = await api("/api/deals", { body: {
          details: el.querySelector("#details").value,
          invite_email: el.querySelector("#invite").value } });
        location.href = res.url;
      });
  });
}

function openJoin() {
  modal(`
    <h2>Join a deal</h2>
    <p class="muted tight-top">Paste the deal ID your partner sent you.</p>
    <label class="field"><span>Deal ID</span>
      <input type="text" id="code" placeholder="${esc(CFG.deal_prefix)}-13-XXXXXXXXXXXX"></label>
    <div class="modal-actions">
      <button class="btn" data-close>Cancel</button>
      <button class="btn btn-primary" id="go">Open deal</button>
    </div>`, (el, close) => {
    const field = el.querySelector("#code");
    const go = () => {
      const code = field.value.trim();
      if (code) location.href = "/deal/" + encodeURIComponent(code);
    };
    field.focus();
    field.addEventListener("keydown", (e) => {
      if (e.key === "Enter") { e.preventDefault(); go(); }
    });
    el.querySelector("[data-close]").onclick = close;
    el.querySelector("#go").onclick = go;
  });
}

/* -------------------------------------------------------------- profile */
function statTile(label, value) {
  return `<div class="stat"><div class="k">${esc(label)}</div>
            <div class="v">${value}</div></div>`;
}

async function openProfile(tab) {
  const stats = await api("/api/me/stats").catch(() => ({}));
  const joined = new Date((ME.created_at || 0) * 1000)
    .toLocaleDateString([], { month: "short", year: "numeric" });
  const bust = "?v=" + Date.now();
  const rate = stats.completion_rate ?? 0;

  modal(`
    <div class="tabs-mini">
      <button data-tab="profile" class="on">Profile</button>
      <button data-tab="settings">Settings</button>
      <span class="spacer"></span>
      <button class="btn btn-sm btn-ghost modal-x" data-close aria-label="Close">${icon("x")}</button>
    </div>

    <div data-pane="profile">
      <div class="profile-head">
        <img src="${esc(ME.avatar_url)}${bust}" alt="" id="pfAvatar">
        <div>
          <div class="name">${esc(ME.username)}</div>
          <div class="email">${esc(ME.email)}</div>
          <div class="since">Member since ${esc(joined)}</div>
        </div>
      </div>
      <div class="stat-grid">
        ${statTile("Total deals", stats.total_deals ?? 0)}
        ${statTile("Volume (USD)", money(stats.volume_usd || 0))}
        ${statTile("Largest deal", stats.largest_deal_usd ? money(stats.largest_deal_usd) : "–")}
      </div>
      <div class="stat-grid two">
        ${statTile("Deals sent", stats.deals_sent ?? 0)}
        ${statTile("Volume sent", money(stats.volume_sent_usd || 0))}
        ${statTile("Deals received", stats.deals_received ?? 0)}
        ${statTile("Volume received", money(stats.volume_received_usd || 0))}
      </div>
      <div class="stat" style="margin-top:2px">
        <div class="row" style="justify-content:space-between;margin-bottom:8px">
          <span class="k" style="margin:0">Completion rate</span>
          <b>${rate}%</b>
        </div>
        <div class="meter"><i style="width:${rate}%"></i></div>
        <div class="row" style="justify-content:space-between;margin-top:8px">
          <span class="muted">${stats.completed ?? 0} completed</span>
          <span class="muted">${stats.cancelled ?? 0} cancelled</span>
        </div>
      </div>
    </div>

    <div data-pane="settings" class="hidden">
      <label class="field"><span>Profile photo</span></label>
      <div class="row photo-row">
        <img src="${esc(ME.avatar_url)}${bust}" alt="" id="pfAvatar2">
        <button class="btn btn-sm" id="pickPhoto">Upload new photo</button>
        <input type="file" id="photo" class="hidden" accept="image/*">
      </div>
      <label class="field"><span>Username</span>
        <input type="text" id="username" value="${esc(ME.username)}"></label>
      <label class="field"><span>Login email</span>
        <input type="text" value="${esc(ME.email)}" disabled></label>
      <p class="muted tight-top">
        Your login email cannot be changed here — it is how sign-in codes reach you.</p>
      <label class="field"><span>Telegram</span>
        <input type="text" id="telegram" value="${esc(ME.telegram || "")}" placeholder="@handle"></label>
      <label class="field"><span>Discord</span>
        <input type="text" id="discord" value="${esc(ME.discord || "")}" placeholder="username"></label>
      <label class="field"><span>Instagram</span>
        <input type="text" id="instagram" value="${esc(ME.instagram || "")}" placeholder="@handle"></label>
      <p class="muted tight-top">
        Backup contacts let a moderator reach you if you lose access to your email.</p>
      <div class="modal-actions">
        <button class="btn" data-close>Close</button>
        <button class="btn btn-primary" id="save">Save changes</button>
      </div>
    </div>`, (el, close) => {

    el.querySelectorAll("[data-close]").forEach(b => b.onclick = close);
    el.querySelectorAll(".tabs-mini [data-tab]").forEach(btn => {
      btn.onclick = () => {
        el.querySelectorAll(".tabs-mini [data-tab]").forEach(b =>
          b.classList.toggle("on", b === btn));
        el.querySelectorAll("[data-pane]").forEach(p =>
          p.classList.toggle("hidden", p.dataset.pane !== btn.dataset.tab));
      };
    });
    if (tab === "settings") el.querySelector('[data-tab="settings"]').click();

    el.querySelector("#pickPhoto").onclick = () => el.querySelector("#photo").click();
    el.querySelector("#photo").onchange = async (ev) => {
      const file = ev.target.files[0];
      if (!file) return;
      const form = new FormData();
      form.append("photo", file, file.name);
      try {
        const res = await fetch("/api/me/avatar", { method: "POST", body: form });
        const data = await res.json();
        if (!res.ok) throw new Error(data.error || "Upload failed");
        const fresh = ME.avatar_url + "?v=" + Date.now();
        el.querySelector("#pfAvatar").src = fresh;
        el.querySelector("#pfAvatar2").src = fresh;
        document.querySelectorAll("nav img").forEach(i => i.src = fresh);
        toast("Photo updated", "ok");
      } catch (err) { toast(err.message, "error"); }
    };

    el.querySelector("#save").onclick = (ev) =>
      withSpinner(ev.currentTarget, "Saving…", async () => {
        await api("/api/me", { body: {
          username: el.querySelector("#username").value,
          telegram: el.querySelector("#telegram").value,
          discord: el.querySelector("#discord").value,
          instagram: el.querySelector("#instagram").value } });
        toast("Profile saved", "ok");
        close();
        setTimeout(() => location.reload(), 400);
      });
  });
}

load();
loadStats();
// A hidden tab is not being read, and its timer is throttled anyway; catch up
// when it comes back instead of polling into the void.
setInterval(() => { if (!document.hidden) load(true); }, 15000);
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) load(true);
});
