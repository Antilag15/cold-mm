/* Landing page: sign-in, live stats, scroll reveal, FAQ. */

/* ------------------------------------------------------------------ sign in */
const emailInput = document.getElementById("email");
const codeInput = document.getElementById("code");
const stepEmail = document.getElementById("stepEmail");
const stepCode = document.getElementById("stepCode");
const sendBtn = document.getElementById("sendCode");
const verifyBtn = document.getElementById("verifyCode");
const nextUrl = safeNext(new URLSearchParams(location.search).get("next"));

/* Only ever continue to a page on this site. `?next=` is part of a link
   anyone can craft: taken as-is, "javascript:..." would run script here and
   "//evil.example" would hand a freshly signed-in user to another site. */
function safeNext(value) {
  if (!value || !value.startsWith("/") || value.startsWith("//")
      || value.startsWith("/\\")) return "/dashboard";
  try {
    const url = new URL(value, location.origin);
    if (url.origin !== location.origin) return "/dashboard";
    return url.pathname + url.search + url.hash;
  } catch (e) {
    return "/dashboard";
  }
}

/* ------------------------------------------------------- resend countdown */
/* The server allows one code per address every few seconds and says how long
   is left, so the countdown always shows the real number: "Resend code in
   10s", 9s, 8s … and then the link comes back. */
const resendLink = document.getElementById("resend");
const SEND_LABEL = sendBtn.innerHTML;
let resendTimer = null;
let sendTimer = null;
let sending = false;

function countdown(seconds, onTick, onDone) {
  const endsAt = Date.now() + Math.max(0, seconds) * 1000;
  const tick = () => {
    const left = Math.ceil((endsAt - Date.now()) / 1000);
    if (left > 0) return onTick(left);
    clearInterval(timer);
    onDone();
  };
  const timer = setInterval(tick, 250);   // wall clock, so a slow tab never drifts
  tick();
  return timer;
}

function startResendCountdown(seconds) {
  clearInterval(resendTimer);
  resendLink.classList.add("is-waiting");
  resendLink.setAttribute("aria-disabled", "true");
  resendTimer = countdown(seconds,
    (left) => { resendLink.textContent = `Resend code in ${left}s`; },
    () => {
      resendLink.textContent = "Resend code";
      resendLink.classList.remove("is-waiting");
      resendLink.removeAttribute("aria-disabled");
    });
}

/* Asked again too soon from the email step (after "change", say): the button
   itself counts down and comes back on its own. */
function holdSendButton(seconds) {
  clearInterval(sendTimer);
  sendBtn.disabled = true;
  sendTimer = countdown(seconds,
    (left) => { sendBtn.textContent = `Try again in ${left}s`; },
    () => { sendBtn.disabled = false; sendBtn.innerHTML = SEND_LABEL; });
}

async function sendCode(fromResend = false) {
  const email = emailInput.value.trim();
  if (!email) return toast("Enter your email address.", "error");
  if (sending || (fromResend && resendLink.classList.contains("is-waiting"))) return;
  sending = true;
  if (fromResend) {
    resendLink.textContent = "Sending…";
  } else {
    sendBtn.disabled = true;
    sendBtn.innerHTML = '<span class="spin"></span> Sending…';
  }

  let wait = 0;
  try {
    const res = await api("/api/auth/request", { body: { email } });
    document.getElementById("sentTo").textContent = email;
    stepEmail.classList.add("hidden");
    stepCode.classList.remove("hidden");
    codeInput.focus();
    startResendCountdown(res.resend_in || 10);
    if (res.dev_code) {
      const box = document.getElementById("devCode");
      box.classList.remove("hidden");
      box.innerHTML = "SMTP is not configured, so here is your code for local " +
        "testing: <b class='dev-code'>" + esc(res.dev_code) + "</b>";
    } else {
      toast(fromResend ? "New code sent — check your inbox." : "Code sent — check your inbox.", "ok");
    }
  } catch (err) {
    wait = (err.data && err.data.retry_after) || 0;
    toast(err.message, wait ? "" : "error");
  } finally {
    sending = false;
    if (fromResend) {
      // A refused resend picks the countdown back up from the server's number.
      if (wait) startResendCountdown(wait);
      else if (!resendLink.classList.contains("is-waiting")) resendLink.textContent = "Resend code";
    } else if (wait) {
      holdSendButton(wait);
    } else {
      sendBtn.disabled = false;
      sendBtn.innerHTML = SEND_LABEL;
    }
  }
}

async function verify() {
  // No withSpinner here: on success the page navigates away, so the button
  // must stay disabled rather than being restored.
  verifyBtn.disabled = true;
  verifyBtn.innerHTML = '<span class="spin"></span> Verifying…';
  try {
    await api("/api/auth/verify", {
      body: { email: emailInput.value.trim(), code: codeInput.value.trim() } });
    location.href = nextUrl;
  } catch (err) {
    toast(err.message, "error");
    verifyBtn.disabled = false;
    verifyBtn.textContent = "Verify and sign in";
  }
}

sendBtn.onclick = () => sendCode(false);
verifyBtn.onclick = verify;
resendLink.onclick = (e) => { e.preventDefault(); sendCode(true); };
document.getElementById("changeEmail").onclick = (e) => {
  e.preventDefault();
  stepCode.classList.add("hidden");
  stepEmail.classList.remove("hidden");
  emailInput.focus();
};
emailInput.addEventListener("keydown", (e) => {
  if (e.key === "Enter") { e.preventDefault(); sendCode(); }
});
codeInput.addEventListener("input", () => {
  codeInput.value = codeInput.value.replace(/\D/g, "").slice(0, 6);
  if (codeInput.value.length === 6) verify();
});

/* --------------------------------------------------------------- live data */
api("/api/price").then(p => {
  document.getElementById("pricePill").textContent =
    p.usd ? `1 LTC = ${fmtRate(p.usd)}` : "rate unavailable";
}).catch(() => {});

api("/api/stats").then(s => {
  countTo(document.getElementById("statDeals"), s.deals);
  document.getElementById("statVolume").textContent = compactMoney(s.volume_usd);
  countTo(document.getElementById("statUsers"), s.users);
  document.getElementById("netLine").textContent = `${s.network} · ${s.provider}`;
}).catch(() => {});

function compactMoney(v) {
  if (!v) return "$0";
  if (v >= 1e6) return "$" + (v / 1e6).toFixed(1) + "m";
  if (v >= 1e3) return "$" + (v / 1e3).toFixed(1) + "k";
  return "$" + Math.round(v);
}

/* ----------------------------------------------------------------- motion */
function countTo(el, target) {
  if (!el) return;
  const value = Number(target) || 0;
  if (prefersReducedMotion() || value > 100000) {
    el.textContent = value.toLocaleString();
    return;
  }
  const start = performance.now(), ms = 900;
  (function tick(now) {
    const t = Math.min((now - start) / ms, 1);
    el.textContent = Math.round(value * (1 - Math.pow(1 - t, 3))).toLocaleString();
    if (t < 1) requestAnimationFrame(tick);
  })(start);
}

/* threshold 0 + a bottom margin: an element taller than the viewport still
   reveals, which a percentage threshold would never do on a short screen. */
const reveals = document.querySelectorAll(".reveal");
if (!("IntersectionObserver" in window)) {
  reveals.forEach(el => el.classList.add("in"));
} else {
  const io = new IntersectionObserver((entries) => {
    entries.forEach(entry => {
      if (!entry.isIntersecting) return;
      entry.target.classList.add("in");
      entry.target.querySelectorAll("[data-count]").forEach(el =>
        countTo(el, el.dataset.count));
      io.unobserve(entry.target);
    });
  }, { threshold: 0, rootMargin: "0px 0px -8% 0px" });
  reveals.forEach((el, i) => {
    el.style.transitionDelay = Math.min(i % 4, 3) * 70 + "ms";
    io.observe(el);
  });
}
document.querySelectorAll(".preview [data-count]").forEach(el => countTo(el, el.dataset.count));

/* -------------------------------------------------------------------- faq */
document.querySelectorAll(".faq-q").forEach(q => {
  q.onclick = () => {
    const item = q.closest(".faq-item");
    const wasOpen = item.classList.contains("open");
    document.querySelectorAll(".faq-item").forEach(i => {
      i.classList.remove("open");
      i.querySelector(".faq-q").setAttribute("aria-expanded", "false");
    });
    if (!wasOpen) {
      item.classList.add("open");
      q.setAttribute("aria-expanded", "true");
    }
  };
});
