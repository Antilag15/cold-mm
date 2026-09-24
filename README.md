# Cold MM — automated Litecoin escrow

A working escrow ("auto middleman") website: users sign in with an email code,
open a deal room, agree roles / terms / amount, and the site issues a fresh
Litecoin address per deal, watches the chain for the deposit, and builds, signs
and broadcasts the payout when the sender releases.

```
   sign in  ->  open ticket  ->  roles  ->  terms  ->  amount
            ->  invoice + deposit address  ->  confirmations
            ->  deliver  ->  release  ->  payout address  ->  on-chain payout
```

Everything is server-rendered Flask + vanilla JS. No Node, no build step.

---

## Quick start

```bash
python start.py
```

The first run creates `.venv`, installs `requirements.txt` and copies
`.env.example` to `.env`; later runs just start the server. The manual
equivalent:

```bash
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
copy .env.example .env
.venv\Scripts\python run.py
```

Open <http://127.0.0.1:5000>. With the defaults (`CHAIN_PROVIDER=mock`) nothing
real moves: sign-in codes print to the console *and* appear on the page, and a
**Simulate payment (dev)** button stands in for a real deposit, so you can walk a
complete deal on your own machine in about a minute.

Open the deal in two browsers (or one normal + one private window) to play both
sides.

### Restarting

```powershell
.\restart.ps1              # stop whatever is running, start in the background
.\restart.ps1 -Foreground  # run in this window instead (Ctrl+C to stop)
.\restart.ps1 -Stop        # just stop it
.\restart.ps1 -Logs        # watch the log
```

It kills any stray server first, which matters: two instances both service the
same scan windows and burn twice the chain-API budget.

**Restart after** changing `.env` or any Python file. HTML templates, CSS and
JS are picked up on a plain browser refresh (Ctrl+F5 if the old file is
cached) — `TEMPLATES_AUTO_RELOAD` is on, otherwise Jinja would keep serving the
compiled template until the process restarted.

---

## Going live with real Litecoin

1. **Create a wallet you control.**

   ```bash
   .venv\Scripts\python tools\newwallet.py
   ```

   Write the phrase down offline. It is the only way to recover escrowed funds,
   and it restores in any BIP44 wallet at `m/44'/2'/0'`.

2. **Fill in `.env`:**

   ```ini
   CHAIN_PROVIDER=blockcypher      # or blockchair
   BLOCKCYPHER_TOKEN=...           # free token; the tokenless tier is heavily rate limited
   WALLET_MNEMONIC=<your 24 words>
   REQUIRED_CONFIRMATIONS=2
   BASE_URL=https://your-domain
   ADMIN_EMAILS=you@example.com
   SMTP_HOST=smtp.yourprovider.com
   SMTP_USER=...
   SMTP_PASS=...
   MAIL_FROM=Cold MM <no-reply@your-domain>
   ```

3. **Run behind a real server** — `run.py` uses Flask's development server.

   ```bash
   .venv\Scripts\pip install waitress
   .venv\Scripts\python -m waitress --host 0.0.0.0 --port 8000 --threads 32 run:app
   ```

   `--threads 32` matters: every open deal room holds one thread for its live
   update stream, and waitress defaults to 4. Set `SSE_ENABLED=false` to fall
   back to polling instead.

   Put nginx/Caddy in front for TLS. `BASE_URL` starting with `https://`
   automatically marks the session cookie Secure.

   A ready Caddyfile, systemd unit and step-by-step walkthrough live in
   [`deploy/`](deploy/DEPLOY.md). Note the constraint the unit file explains at
   length: this app runs as **one process**. The scan worker is an in-process
   thread, so a second worker services the same scan windows and doubles your
   chain API spend.

4. **Check the wiring before anyone pays you:**

   ```bash
   .venv\Scripts\python tools\wallet_tool.py preflight
   ```

   It refuses to pass while the mock provider is on, no wallet is configured,
   the BlockCypher token is invalid, the price feed is down, or SMTP is missing
   — and it prints the first address it derives so you can compare it against
   the same phrase imported into Electrum-LTC.

5. **Test with a tiny amount first** — one deal at $1, end to end, before
   letting anyone else near it.

> **You attach a seed, not an address.** The site must *sign* payouts, and an
> address alone cannot sign anything. `WALLET_MNEMONIC` is the phrase every deal
> address is derived from; there is no field to paste a single receiving
> address, because a shared address would make deals indistinguishable on-chain.
> The one place a plain address is used is `PLATFORM_FEE_ADDRESS`, where your
> service fee is paid out — that can be your exchange or personal wallet.

### Optional service fee

```ini
PLATFORM_FEE_PERCENT=1.5
PLATFORM_FEE_ADDRESS=Lxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
```

Charged on release only, as a second output on the payout transaction. It is
dropped automatically if it would leave the receiver below the dust limit.

---

## Look and feel

One design system in `web/static/css/app.css`: every colour is a token, so
**light and dark themes** stay in step and no component hard-codes a colour.

The theme is **Cold storage**. An escrow asks strangers to trust it with money,
so the design is calm and exact rather than loud: a near-black graphite ground
(`#07090d`), solid surfaces held by hairline borders, and a single ice-blue
accent. Type is **Geist**, with **Geist Mono** for every amount, address and
deal code so they can be read and compared character by character. The one
recurring motif is the *ledger* — a deal drawn as a column of settled steps —
on the landing page and in the deal room's progress panel. Retune the theme by
editing the token block at the top of `app.css`; nothing below it hard-codes a
colour.

* Dark is the canonical direction and bare `:root` renders it, so the page is
  right before any script runs. Light uses the same tokens on a cool paper
  ground. The toggle sits in the nav on every page. Your choice is remembered
  in `localStorage`; with no choice stored the site follows your OS setting and
  keeps following it until you pick a side.
* `theme.js` loads in `<head>` before paint, so there is no flash of the wrong
  theme on a reload.
* **Icons** are one SVG sprite, `web/partials/icons.html`, inlined into every
  page. Templates use `{{ icon("shield") }}` and scripts use `icon("shield")`
  (common.js); both emit `<svg class="i"><use href="#i-shield"></use></svg>`,
  so colour and size come from CSS. Add an icon by adding a `<symbol>`.
* Surfaces are solid rather than blurred glass. Only the sticky nav and modal
  backdrops blur, so the deal room — a page people keep open for an hour —
  does not repaint every panel on each scroll.
* The only decoration is CSS: a frost dot grid and a cold glow behind the hero
  and the closing call to action. No images to load.
* Motion is subtle and respects `prefers-reduced-motion`: scroll reveals and
  counters on the landing page, new messages sliding into the deal room.
* Every page works on a phone: the deals table turns into cards, and the deal
  room keeps the transcript on screen with the next step and composer pinned
  below it (the sidebar sits underneath, one tap away via **Details**).
* No build step. No Node, no bundler, no `node_modules` — edit a file, refresh
  the page. CSS and JS are served with an `?v=<mtime>` stamp, so a changed file
  is picked up on the next load instead of sitting stale in a browser cache.

### Profiles

Each trader has a profile dialog with two tabs: **Profile** shows deals, volume,
largest deal, sent versus received and a completion-rate meter (all counted from
the deals themselves, not a cached column); **Settings** holds the profile photo,
username and backup contacts. Photos are cropped to a square and re-encoded
server-side, and traders without one get a generated initial tile.

## Inviting your partner

Every trader has a unique `@username` (generated from their email on first
sign-in, changeable in the profile dialog). A deal can be opened to them three
ways:

* **By @username** — the seat is *reserved* for that account. Nobody else can
  join, even with the link, and the deal appears on their dashboard marked
  **invited**. This is the safe default: there is no window where a stranger who
  saw the link can take the seat.
* **By email** — for someone who has not signed up yet; they get a link and can
  join with that address.
* **By link or deal ID alone** — anyone signed in can take the open seat, so
  only share it with the person you mean.

Usernames are unique case-insensitively: they are stored lower case and the
profile dialog refuses one that is taken.

## Who decides what

Each side controls the half of the deal they are exposed to, and confirms the
other's:

| Stage | Written by | Confirmed by |
|---|---|---|
| Terms of service | **Receiver** — they are delivering | Sender accepts, or asks for different terms |
| Deal amount (USD) | **Sender** — they are paying it | Receiver confirms, or rejects it |
| Release | **Sender**, after delivery | Final confirmation prompt |
| Payout address | Whoever is being paid | Validated, then confirmed |

The receiver never sees an amount box and the sender never sees the TOS editor,
so neither can quietly set the other side's number. If the receiver skips custom
terms, the site's default terms apply and the sender accepts those instead.

## Taking control of the wallet

Every deal gets its own address derived from your seed, so you can always move
the coins yourself. Three levels of control, in increasing order of "the website
is on fire":

**1. In the site.** `/admin` → open the case → **Release to receiver** or
**Refund the sender**. Leave the address blank to let the recipient submit
their own, or type one to broadcast immediately.

**2. In the admin panel — Wallet tab.** Every derived address with its index,
derivation path, the deal it belongs to and an on-demand balance check. It
flags any address the configured seed does **not** derive, which is how you
catch a wrong `WALLET_MNEMONIC` before it costs you.

Private keys are a separate switch. `WALLET_EXPOSE_KEYS=false` (the default)
means the endpoint refuses outright and the panel shows addresses only. Turned
on, keys are revealed one at a time behind a confirmation, hidden again after 60
seconds, never returned by any list endpoint, never cached, and every reveal is
written to the audit log with the moderator and IP — the log records *that* a
key was shown, never the key.

Prefer the terminal when you can: a key on a web page is exposed to anyone with
your session, any XSS on the page, and your browser history.

**3. From the command line**, no web app involved:

```bash
python tools/wallet_tool.py info                      # xpub, derivation, addresses used
python tools/wallet_tool.py deals --balances          # every deal address + what it holds
python tools/wallet_tool.py key AMM-3-XXXX --private  # that deal's address + WIF
python tools/wallet_tool.py sweep AMM-3-XXXX <dest>   # dry run: shows fee, payout, raw tx
python tools/wallet_tool.py sweep AMM-3-XXXX <dest> --yes --mark-closed
```

`sweep` is a dry run until you pass `--yes`, and it prints the raw transaction
so you can inspect or broadcast it elsewhere. `--mark-closed` also settles the
deal row. Every command re-derives the address from `.env` and compares it to
the database, so a wrong seed is caught before anything is signed.

**4. From any wallet.** The seed is standard BIP39/BIP44, so import your
`WALLET_MNEMONIC` into Electrum-LTC (or Trust, Ledger, Exodus…) with derivation
path `m/44'/2'/0'` and every deal address appears in one wallet, spendable
normally. `wallet_tool.py info` prints the account **xpub** if you only want a
watch-only view to monitor balances without exposing keys.

## Deal chat and evidence

Each deal room is a live chat between the two traders. Messages and system
cards share one transcript, so the record a moderator reads is the record the
traders saw.

* **Live.** Updates arrive over server-sent events; if that connection drops the
  page silently falls back to polling, so the room keeps working either way.
  The dot in the channel header is green while the stream is live.
* **Attachments.** Screenshots and files (`📎`, drag-and-drop, or paste from the
  clipboard) up to `UPLOAD_MAX_MB`. Images are re-encoded server-side through
  Pillow, which strips EXIF and discards anything hiding behind an image
  extension — a file that only pretends to be a PNG is rejected. Non-images
  always download rather than render.
* **Private by default.** Files live in `data/uploads`, never under the static
  folder, and are served only to the two participants and moderators.
* **Staff are visible.** A moderator posting in a room is tagged `STAFF`, so
  nobody can impersonate support inside a deal.

## Moderating disputes

`/admin` is the moderator console, open only to `ADMIN_EMAILS`.

* **Dispute queue** — open cases sorted by money at stake, then by how long they
  have waited. Opening a dispute emails `MOD_ALERT_EMAILS` immediately.
  Traders can open one as soon as a payment reaches the escrow address (so an
  underpaid deal stuck confirming can ask for help); before that there is
  nothing for a moderator to move, and cancelling is the way out.
* **Case view** — the full transcript *including the traders' chat and their
  attachments*, the on-chain facts (escrow address, funding txid, confirmations,
  amount held), and both traders' histories on one page. Reachable from **View
  chat** on any deal row, not only open disputes; Release/Refund appear only
  while the deal actually holds funds.
* **Private notes** — kept on the case and never included in a participant's
  view of the deal.
* **Suspensions** — ban a scammer from the Users tab. The server refuses while
  that user has a deal holding coins, so nobody is locked out of a payout;
  resolve the deal first.
* **Deleting accounts** — **Delete** on a user row, or **Bulk delete…** to clear
  every account that belongs to no deal (how you clean out test logins). An
  account still attached to any deal is refused, so a transcript can never end
  up pointing at a user who no longer exists — suspend those instead. Your own
  account and other moderators are always skipped.
* **Audit log** — every force-release, refund, ban, note, chat search and
  deletion is recorded with the moderator who did it. Moderator power is
  reviewable too.

### Deleting deals

From the **Deals** tab: **Delete** on one row, or **Bulk delete…** for a whole
status at once.

* **Archive** (the default) hides a deal from both traders and from every admin
  list, but keeps the row, the transcript and its evidence. Reversible with
  **Restore** — tick *show archived* to find it again.
* **Delete forever** erases the deal, its messages, its ratings, its notes and
  its uploaded files from disk. There is no undo.
* **The chain is only queried when you ask.** Deleting never calls the chain API
  behind your back — hosted APIs are rate limited, and a delete that depends on
  one fails exactly when the quota runs out. Press **Check on-chain** in the
  delete dialog (or tick the box in bulk delete) to look up the escrow address
  balance on demand.
* **A deal in a funded state is still refused** by a plain delete; tick *delete
  it anyway* to override. If you did run a check and it found coins, the delete
  is refused regardless — a verified balance always wins.
* **The audit log records how much verification stood behind each deletion**,
  marking entries `chain-verified` or `not chain-verified`, so an unchecked
  deletion is never mistaken for a checked one.
* **Bulk delete always previews first**, listing what would go and what was
  skipped.
* When the last deal with an address is removed, the address counter resets to
  0, so a freshly imported wallet sees new deposit addresses inside its default
  gap limit.

## Database browser and backups

The **Database** tab browses what the site already stores — deals, users, chat,
payouts and the audit log — with search, paging and CSV export.

**Download backup** takes a consistent snapshot with SQLite's online backup API
while the server keeps running. Keep one alongside your wallet phrase: the
phrase alone is not enough, because this database maps each deal to its
derivation index.

## Setting up email

Without SMTP the site prints sign-in codes to the console, which means only the
person watching the terminal can sign in. To let anyone else use it:


Gmail is fine for testing and low volume (~500 mails/day):

1. Turn on 2-step verification on the Google account.
2. Create an **App Password** at <https://myaccount.google.com/apppasswords> —
   your normal password will not work.
3. In `.env`:

   ```ini
   SMTP_HOST=smtp.gmail.com
   SMTP_PORT=587
   SMTP_TLS=true
   SMTP_USER=you@gmail.com
   SMTP_PASS=abcdefghijklmnop      # the 16-character app password, no spaces
   MAIL_FROM=Cold MM <you@gmail.com>
   ```

   `MAIL_FROM` must be that same address — Gmail rejects or rewrites anything
   else.

4. Restart, then prove it works:

   ```bash
   .venv\Scripts\python tools\mailtest.py you@example.com
   ```

   It sends the real sign-in template and, when something is wrong, says which
   step failed — connection, STARTTLS, login or the From address — with the fix.

**For a real launch**, use a transactional provider on your own domain
(Brevo, Resend, Mailgun, Postmark all have free tiers). Same four settings, but
you verify the domain and publish SPF and DKIM records, which is what keeps
sign-in codes out of spam. A Gmail account sending to strangers gets filtered
quickly.

Ports: `587` with `SMTP_TLS=true` (STARTTLS) is the usual choice. If your
network blocks it, use `465` with `SMTP_SSL=true` and `SMTP_TLS=false`.

### Tidying .env

`.env` grows messy as settings get added and commented out. This rewrites it
into numbered sections — wallet first, console last — each opening with a small
legend of what its keys do, without changing a single value:

```bash
python tools/refactor_env.py            # dry run: says what would change
python tools/refactor_env.py --write    # do it, backing up to data/backups/
python tools/refactor_env.py --example  # regenerate .env.example to match
```

Every key you have set keeps its exact value, keys you never set appear with
their current default, and anything the app no longer reads is dropped.
Settings whose default is derived from another setting — `DEV_MODE`,
`DEV_SHOW_CODES` — are written commented out, because pinning a literal there
would change behaviour. A value that needs quoting (a password containing
` #`, say) is quoted, and the new file is parsed back before it is saved: if
any value would come out different, nothing is written. Values are never
printed, only key names. Delete the backup it leaves in `data/backups/` once
you have checked the result — it holds your secrets in plain text.

## Checking for payment

**Nothing polls the blockchain on a timer.** Opening or refreshing a deal room
costs no API calls. The chain is read only inside a *scan window*, and the only
thing that opens one is a person pressing **Check for payments**.

A press starts a window of `SCAN_WINDOW_SECONDS` (2 minutes) during which the
server looks at the deposit address every `SCAN_POLL_SECONDS` (15s) — eight
lookups — and then stops. If the payment has not turned up, the button comes
back and the sender presses it again. So the cost of watching is fixed and
visible: one press, eight lookups, never a background drip.

The window lives in the database rather than the browser, which is what makes it
behave sensibly:

* both sides of the deal see the same countdown;
* closing the tab, or the phone sleeping, does not stop the scan;
* a server restart mid-scan picks the window back up;
* pressing twice does not double the cost — the second press is refused with the
  time remaining.

The room shows where the deal stands the whole time:

* *Waiting for 1.96 LTC at the escrow address* with a spinner, plus **Check for
  payments**, and a line saying how many times it has looked and when.
* While scanning: *Scanning the blockchain for your payment*, a countdown, a
  bar draining over the two minutes, and `checked 3 times · next look in 8s`.
  The button itself becomes `Scanning… 1:47` and is disabled.
* Once a payment is seen: *Payment received — waiting for 1 confirmation* and a
  `0/1 confirmed` progress bar. The window keeps running, so a quick block can
  carry the deal to funded with no second press.
* Once it clears: a green tick, *Funds secured in escrow — safe to deliver*.

`SCAN_MAX_PER_HOUR` (12) caps how often one deal can be scanned, so a bored user
cannot spend an hour's API budget in five minutes; set it to 0 to remove the cap.
If the chain API fails mid-window the error appears in the room and the window
keeps retrying rather than giving up.

An unpaid invoice is never auto-expired, because nothing is watching the address
on a timer: expiring it unseen could abandon an address that was actually paid.
It stays open until someone scans it or cancels the deal.

## Reading the console

The console uses the website's palette — ice-blue accent on graphite greys,
with green, amber and red only where something needs a look (24-bit colour on
Windows Terminal and other modern terminals, 256 colours elsewhere).

Startup prints what the instance actually is, one row per concern with a status
chip on the right, then anything to fix before real money moves:

```
  ❄  Cold MM                                 Automated Litecoin Escrow
  ────────────────────────────────────────────────────────────────────
  chain      mainnet · blockcypher → blockchair                 ● live
  wallet     WALLET_MNEMONIC                                     ● set
             first address  LiT8yqY4gLouAUqY6xznt6cfwSLJSjKYTT
  payments   2 confirmations · chain read only when someone asks
             2 min scans · 8 looks each · max 12/hour per deal
  mail       SMTP · smtp.gmail.com:587                            ● on
  staff      you@example.com
  site       https://your-domain

  ✓  nothing to check — ready for real money
  ────────────────────────────────────────────────────────────────────
  ●  ready  http://127.0.0.1:5000                       Ctrl+C to stop
```

After that, requests and events share one aligned grid:

```
  09:33:56  POST    CMM-1-FQ2I57RD4U4H › amount.correct         200    13 ms
  09:33:56  ◆       deal CMM-1-FQ2I57RD4U4H invoiced $95.00     1.96 LTC to LdW6ng… (index 0)
  09:34:05  ✓       deal CMM-1-FQ2I57RD4U4H funded              1.96 LTC held · noah may now deliver
```

* **Requests** — time, method, what was asked for, status, duration. Deal
  actions name themselves instead of repeating the same URL, and a failed
  request shows the error the user saw.
* **Events** — plain sentences for the things that matter, marked by a glyph:
  `✓` done, `◆` money, `◇` scanning, `@` sign-ins, `▲` needs a look, `✕` failed.
  Assets and avatars are hidden so they cannot bury the events.

`LOG_REQUESTS=quiet|normal|verbose` controls the noise; `LOG_COLOR=never` if you
pipe the output to a file. Redirected output is written as UTF-8, so the rules
and glyphs survive in `data/server.log`.

## Verifying it before trusting it with money

```bash
.venv\Scripts\python tools\selftest.py        # 38 checks, no network needed
.venv\Scripts\python tools\verify_sighash.py  # replays real on-chain signatures
.venv\Scripts\python tools\e2e.py --flow release
.venv\Scripts\python tools\e2e.py --flow refund
.venv\Scripts\python tools\e2e.py --flow dispute
.venv\Scripts\python tools\e2e.py --flow admin --admin-email you@example.com
.venv\Scripts\python tools\e2e.py --flow chat --admin-email you@example.com
.venv\Scripts\python tools\e2e.py --flow moderation --admin-email you@example.com
```

* `selftest.py` — BIP32 vectors 1 and 3, the BIP39 trezor vector, BIP44
  addresses, BIP173 bech32 vectors, address validation, and a transaction that
  is re-parsed by an independent deserialiser with every signature verified.
* `verify_sighash.py` — pulls confirmed Litecoin transactions off the chain and
  checks that this codebase's sighash reproduces the digest their real
  signatures commit to. A locally self-consistent signer can still be wrong;
  this is what catches that.
* `e2e.py` — drives two logged-in users through a whole deal against a running
  server (needs `CHAIN_PROVIDER=mock`). `--flow chat` covers messaging, evidence
  uploads and the upload rules (executables, fake images, oversized files and
  outsiders reading evidence are all rejected). `--flow moderation` covers the
  dispute queue, private notes, the ban rules, the audit trail and the backup.

Each email address can request a sign-in code every 10 seconds (the sign-in
page counts the wait down on its **Resend code** link) and 6 codes an hour.
The script waits out the 10 seconds by itself. The test traders get a fresh
address every run, but the `--admin-email` does not: after six runs within an
hour with the same one, use another address from `ADMIN_EMAILS` or wait. That
is the limiter working rather than a failure.

---

## Layout

```
run.py                  entry point
app/
  __init__.py           app factory, wiring, security headers
  config.py             .env loading and defaults
  db.py                 sqlite schema + helpers
  auth.py               email one-time codes, sessions, guards
  escrow.py             the deal state machine (all money logic)
  bus.py                in-process pub/sub behind the live updates
  uploads.py            attachment validation, image re-encoding, storage
  wallet.py             HD wallet, one address per deal
  scanner.py            services open scan windows / ticket expiry
  routes.py             pages + JSON API
  errors.py             every failure turned into a response, in one place
  mailer.py             SMTP with a console fallback
  ltc/
    keys.py             base58, BIP32/39, addresses, bech32
    tx.py               scripts, fees, transaction building + signing
    chain.py            blockcypher / blockchair / mock providers
    rates.py            USD price with fallbacks
web/                    Jinja templates + static assets
  base.html             shared shell: head, nav, theme, window.CFG
  partials/icons.html   the SVG icon sprite, inlined into every page
  index / dashboard / deal / admin / tos / error .html
  static/css/app.css    the whole design system, one token set per theme
  static/js/
    common.js           api(), toasts, modals, formatting, nav, statuses
    theme.js            light/dark, applied before first paint
    landing.js          landing page: sign-in, stats, reveal, FAQ
    dashboard.js        deal list, mini stats, create/join, profile
    deal.js             deal room: feed, actions, scan clock, SSE
    admin.js            moderation console: cases, deals, users, wallet, db
    chat.js             transcript renderers shared by the deal room + case view
deploy/                 Caddyfile, systemd unit, DEPLOY.md
tools/                  newwallet, selftest, verify_sighash, e2e,
                        mailtest, wallet_tool, refactor_env
data/                   sqlite db, wallet dev seed, logs (git-ignored)
```

### How the money is handled

* Each deal derives its own address at `m/44'/2'/0'/0/<n>`; `n` comes from a
  monotonic counter, so addresses are never reused across deals.
* Private keys are derived on demand from the seed in `.env` and never stored.
* Payout sweeps every UTXO at the deal's address in one transaction, so nothing
  is left stranded, and the network fee is deducted from the payout.
* `payout_address -> paying` is a conditional SQL update, so two concurrent
  confirmations cannot both broadcast.
* A deal that already holds coins can never be expired or silently cancelled —
  it moves to the refund path instead.

---

## Operational notes

* **Custody.** The operator's seed controls every deal's funds. That is what
  "auto middleman" means; users are trusting whoever runs the instance.
* **Backups.** Back up the mnemonic *and* `data/automm.sqlite3` — the database
  maps each deal to its derivation index. The admin Database tab downloads a
  live snapshot; `data/uploads` holds the evidence files and is worth copying
  too.
* **Failover.** `CHAIN_FALLBACK` (default `blockchair`) is tried whenever the
  primary API errors or throttles, for both deposit detection and broadcasts -
  one hosted API is otherwise a single point of failure for noticing payments.
* **Rate limits.** One press of *Check for payments* costs
  `SCAN_WINDOW_SECONDS / SCAN_POLL_SECONDS` lookups — eight by default — and
  nothing is spent between presses. `SCAN_MAX_PER_HOUR` bounds the worst case
  per deal; `python tools/wallet_tool.py preflight` prints that arithmetic
  against your token's real hourly limit. BlockCypher's tokenless tier throttles
  quickly, so get a free token before running more than a couple of deals.
* **Fresh start.** Delete `data/` to wipe all users, deals and the dev seed.
* **CSRF.** State-changing endpoints are JSON-only with a `Lax` session cookie,
  which blocks cross-site form posts. If you add form-encoded endpoints, add a
  token.
* **Testnet.** `NETWORK=testnet` derives testnet keys, but neither hosted API
  serves Litecoin testnet — pair it with your own node or stay on `mock` for
  rehearsals.
