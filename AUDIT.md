# Cold MM — Phase 0 audit

Audit of commit `824dd2b` (branch `main`), 2026‑09‑25. Nothing was changed to
produce this report. Every finding marked **confirmed** was reproduced against a
throwaway mock instance (temporary `DATA_DIR`, mock chain); the rest come from
reading the code.

---

## 1. What the project is

| | |
|---|---|
| Language / runtime | Python 3.13, Flask 3.1, Werkzeug dev server (`run.py`) or waitress in production |
| Database | SQLite (WAL) via the stdlib `sqlite3` module, raw SQL, schema + ad‑hoc column migrations in `app/db.py` |
| Frontend | Server‑rendered Jinja templates + vanilla JS + one CSS file. No build step, no Node |
| Crypto | Hand‑written BIP39/BIP32/base58/bech32 and legacy P2PKH signing (`app/ltc/`), on `coincurve` (libsecp256k1). Covered by published test vectors in `tools/selftest.py` |
| Chain access | Hosted APIs: BlockCypher (primary), Blockchair (fallback), plus a file‑backed mock chain |
| Auth | Passwordless: 6‑digit email codes, Flask signed‑cookie sessions. Moderators = `ADMIN_EMAILS` |
| Background work | One daemon thread (`app/scanner.py`) inside the web process |
| Live updates | Server‑sent events fed by an in‑process pub/sub (`app/bus.py`), polling fallback |

~14k lines tracked. Layout:

```
run.py, start.py, restart.ps1        entry points (dev server, venv bootstrap, Windows restart helper)
app/__init__.py                      app factory, asset stamping, security headers
app/config.py                        .env parsing + every setting
app/db.py                            schema, migrations, query helpers
app/auth.py                          email codes, sessions, login/admin guards
app/escrow.py      (1,963 lines)     the whole deal state machine + moderation + wallet admin + stats + serialisation
app/routes.py      (1,083 lines)     every page and JSON endpoint
app/scanner.py                       scan‑window worker + expiry sweep
app/bus.py, errors.py, mailer.py, uploads.py, console.py, wallet.py
app/ltc/keys.py, tx.py, chain.py, rates.py
web/*.html, web/static/{css,js}      UI
tools/                               selftest, verify_sighash, e2e, wallet_tool, newwallet, mailtest, refactor_env
deploy/                              Caddyfile, systemd unit, DEPLOY.md
```

### 1.1 How an LTC escrow works today, end to end

1. **Sign in** – `POST /api/auth/request` stores an HMAC of a 6‑digit code and emails it (or, with no SMTP, prints it *and returns it in the response*); `POST /api/auth/verify` creates the user and sets `session["uid"]`.
2. **Create** – `escrow.create_deal` inserts `awaiting_partner`, optional invite by `@username` (seat reserved) or email.
3. **Join** – `join_deal` claims the seat with a conditional `UPDATE … WHERE partner_id IS NULL`.
4. **Setup** – `roles → role_confirm → tos → amount`: each side picks Sending/Receiving, both confirm, the receiver writes/skips terms, the sender states the USD amount, both confirm.
5. **Invoice** – `issue_invoice` prices USD→litoshi from a cached CoinGecko/Coinbase/Kraken quote, takes the next `deposit_index` from `counters`, derives `m/44'/2'/0'/0/<n>` and stores the P2PKH address. Status `awaiting_payment`.
6. **Deposit detection** – *manual only*. Pressing **Check for payments** opens a 2‑minute "scan window" (`scan_until`); the worker thread calls `poll_funding` every 15 s inside it. `poll_funding` reads the address's UTXOs, moves to `confirming` on first sight, then to `funded` once `min(confirmations) >= REQUIRED_CONFIRMATIONS` and `received >= 98 %` of the invoice.
7. **Release** – sender `release.request` → `release.final` → `payout_address`; receiver submits and confirms an address → `_broadcast_payout` flips `payout_address → paying` (compare‑and‑swap), sweeps every UTXO into one transaction (optional platform‑fee output), broadcasts, then `completed`.
8. **Refund** – both parties request cancel → `payout_address` with `action = refund` → same payout path → `refunded`.
9. **Dispute** – either party from `confirming`/funded states → `disputed`, moderators emailed; a moderator forces release/refund (`admin_resolve`).
10. **Fees** – optional `PLATFORM_FEE_PERCENT` taken as a second output on release only; the network fee (`FEE_RATE × estimated size`) comes out of the payout.

The Bitcoin‑style primitives are careful and tested; the problems are almost all
around them.

### 1.2 State of your local instance (values not printed)

`.env` runs **mainnet**, `CHAIN_PROVIDER=blockcypher`, a real `WALLET_MNEMONIC`,
`WALLET_EXPOSE_KEYS=true`, `SMTP_HOST` empty, `BASE_URL=http://127.0.0.1:5000`.
The database holds 3 users and 2 completed real‑LTC deals; the `deposit_index`
counter is at 3. **The refactor must keep `m/44'/2'/0'/0/<n>` and that counter
exactly as they are**, or future LTC invoices would collide with addresses
already used.

---

## 2. Findings

Severity: **C** critical (funds or accounts at risk) · **H** high · **M** medium · **L** low.

### 2.1 Security

| # | Sev | Where | Finding |
|---|---|---|---|
| S1 | **C** | `app/config.py:147`, `app/auth.py:99-101` | **Login codes are returned to whoever asks when SMTP is not configured — on any chain, including mainnet.** `DEV_SHOW_CODES` defaults to `not MAIL_CONFIGURED` with no link to mock/dev mode. With your current `.env` (mainnet, no `SMTP_HOST`) anyone who can reach the site can sign in as *any* email, including an `ADMIN_EMAILS` address, then force‑release every funded deal to themselves and (because `WALLET_EXPOSE_KEYS=true`) read private keys in the browser. **Confirmed.** Safe today only because the server binds to 127.0.0.1. |
| S2 | **C** | `data/backups/env-*.bak` (5 files), written by `tools/refactor_env.py` | Plain‑text copies of `.env`, i.e. of the **wallet mnemonic**, lying in the data folder that gets copied around for backups. |
| S3 | **H** | `.env` | `WALLET_EXPOSE_KEYS=true` on a mainnet wallet: any admin session (or any XSS in the admin page) can export spendable keys. Combined with S1 this is total loss. |
| S4 | **H** | `app/escrow.py:107-119` + `app/routes.py:292-296` | **Deals are addressable by their sequential numeric id.** `load()` accepts `/api/deals/1`, `/api/deals/2`…, and `_viewable` lets any signed‑in user read every `awaiting_partner` deal (details, transcript, invitee) and **join it** — the 12‑character random code, which the design treats as the invitation secret, is bypassed. **Confirmed** (a third account read and joined another user's deal by id). |
| S5 | **H** | whole app | **No CSRF token.** State changes rely on `SameSite=Lax` + JSON bodies. Multipart endpoints (`/api/deals/<code>/message`, `/api/me/avatar`) and body‑less ones (`/api/auth/logout`) accept plain form posts, so any same‑site origin (a sibling subdomain, a future marketing page) can act as the user. |
| S6 | **H** | `app/__init__.py:100-104` | The full `Config` object — including `WALLET_MNEMONIC`, `WALLET_SEED_HEX`, `SMTP_PASS`, `SECRET_KEY` — is injected into **every template** as `cfg`. Nothing renders a secret today, but one `{{ cfg.WALLET_MNEMONIC }}` typo or template‑injection bug publishes the seed. |
| S7 | M | `app/routes.py:35-37` | `client_ip()` trusts `X-Forwarded-For` from any client, so audit‑log IPs (key reveals, exports) are spoofable. |
| S8 | M | whole app | **No rate limiting** beyond sign‑in codes per email: unlimited code requests across many addresses per IP, unlimited `deal.invite` emails to arbitrary addresses (spam relay), unlimited chat/uploads, unauthenticated `/api/qr` renders arbitrary 512‑char payloads (CPU; the LRU cache is bypassed by unique inputs). |
| S9 | M | `app/__init__.py:106-111` | Missing security headers: no `Content-Security-Policy`, no HSTS, no `Permissions-Policy`, no COOP. The JS builds HTML with inline `onclick=` handlers (`jsArg()`), so a strict CSP cannot be applied without frontend changes. |
| S10 | M | `app/config.py:95`, `:147`, `:167` | No production mode. Nothing stops the app starting on a live chain with an auto‑generated `SECRET_KEY`, dev codes on, HTTP‑only `BASE_URL`, or the Werkzeug dev server. |
| S11 | M | `app/escrow.py:1638-1670` | Moderators who are not participants can **rate** a deal; `other_party()` then returns the first participant, so staff can move a trader's public rating. |
| S12 | M | `app/routes.py:374-410` | Each SSE connection pins a server thread for up to 15 min. A signed‑in user can open dozens (any `awaiting_partner` deal is viewable, see S4) and starve waitress's thread pool — every page on the site stops answering. |
| S13 | L | `app/routes.py:292-296` | Even without S4, a deal reserved for `@alice` is fully readable by anyone holding the link. |
| S14 | L | `app/console.py`, `app/auth.py:93,141` | Emails are written to logs on every sign‑in; in dev the code itself is printed. Fine locally, PII in production logs. |
| S15 | L | `app/wallet.py` | Seeds exist only as plaintext env values; no support for Docker/systemd secret files or encryption at rest. |

Things that are **right** and must be kept: HMAC‑hashed login codes with attempt
limits; upload allow‑list + Pillow re‑encoding + private storage; `send_file`
with forced download for non‑images; parameterised SQL everywhere (the few
f‑string SQL fragments use whitelisted identifiers); payout claim by
compare‑and‑swap; keys derived on demand and never stored; careful `esc()` on
every client‑side HTML interpolation (checked all 58 `innerHTML` sites).

### 2.2 Bugs

| # | Sev | Where | Finding |
|---|---|---|---|
| B1 | **H** | `app/escrow.py:482-490` | **`NaN` is accepted as a deal amount.** `float("nan")` passes both range checks (`nan < min` and `nan > max` are both false) and is stored; the deal JSON then contains a bare `NaN`, which browsers refuse to parse — the room is permanently broken for both parties. **Confirmed** (`{"amount": NaN}` → 200). |
| B2 | **H** | `app/escrow.py:614` | Confirmations are the **minimum over all UTXOs**. Anyone can send dust to a deal address after the real payment and reset it to 0 confirmations, again and again — the deal never funds (griefing), and a legitimate second top‑up does the same by accident. |
| B3 | **H** | `app/escrow.py:638` | Funding accepts **up to 2 % underpayment silently** (`received >= int(expected * 0.98)`, float math). Neither party is told; the receiver absorbs it. |
| B4 | **H** | `app/escrow.py:866-876` + `:579-584` | Cancelling an `awaiting_payment` deal is supposed to check the chain first, but `poll_funding(force=True)` returns the **cached row without any lookup** if the deal was polled in the last 2 s — the cancel then abandons a possibly‑paid address. |
| B5 | **H** | `app/escrow.py:991-996`, `:1012-1015` | **Payout broadcast is not write‑ahead.** The signed tx/txid is not stored before broadcasting. If the broadcast times out after a node accepted it, the deal is reset to `payout_address` and the room says "nothing was sent". If the process dies between broadcast and the final `save()`, the deal is stuck in `paying` forever (the code comments that nothing else clears it) with no record of the transaction. |
| B6 | **H** | none | **Payment after cancel/expiry is never noticed.** Nothing watches an address once a deal is cancelled, and since scans are manual nothing watches *any* address unless a person presses the button. Coins sent late sit unseen. |
| B7 | M | `app/escrow.py:610-612` | A detected payment that disappears (RBF, double spend, reorg) leaves the deal in `confirming` forever showing the old amount; there is no path back to `awaiting_payment`. |
| B8 | M | `app/escrow.py:969-972` | Payout spends *unconfirmed* UTXOs when there are no confirmed ones, and uses `min(REQUIRED_CONFIRMATIONS, 1)` instead of the configured depth. A moderator resolving a `confirming`/`disputed` deal can "pay out" coins that later vanish, and the deal is marked `completed` anyway. Payout confirmation is never tracked. |
| B9 | M | `app/escrow.py:1155-1166` | Unpaid invoices never expire although the invoice says "quoted for 30 min"; a sender can pay days later at a stale rate. |
| B10 | M | `app/escrow.py:1119-1152` | `admin_resolve` works from any status with an address — including `awaiting_payment` with nothing received — then fails in the payout and leaves the deal parked in `payout_address` with no funds and no way out. |
| B11 | M | `app/escrow.py:616` | `funding_txid` is `utxos[0]` in provider order — the explorer link can point at a dust tx. |
| B12 | M | `app/escrow.py:982` | Platform fee computed in float (`int(total * fee_pct / 100.0)`) and on the *swept total*, so an overpayment raises the fee. |
| B13 | M | `app/auth.py:88-95`, `app/mailer.py:41-45` | `Mailer.send` reports success as soon as its thread starts; if SMTP then fails, the sign‑in code is neither delivered nor printed, and the user waits for an email that never comes. |
| B14 | L | `app/escrow.py:1037-1041` | `users.deals_done` / `volume_usd` are denormalised counters that purges never decrement and refunds never count, while the profile card counts from `deals` — the admin list and the profile disagree. |
| B15 | L | `app/escrow.py:69-80` | `_deal_locks` grows by one `RLock` per deal ever touched, for the life of the process. |
| B16 | L | `app/errors.py:62-65` | `UploadError`/`WalletError` always answer JSON, even on page routes. |
| B17 | L | `app/routes.py:1053-1077` | Every admin backup is kept in `data/backups` forever (disk + copies of user emails). |

### 2.3 Race conditions and consistency

| # | Sev | Where | Finding |
|---|---|---|---|
| R1 | **H** | `app/escrow.py:69-80` (design) | The only per‑deal lock is an **in‑process** `RLock`. The moment a second process exists (a second waitress worker, a separate watcher, a Docker restart overlap) two payouts or two invoices can race. The payout CAS saves the payout itself, but invoicing, funding and cancellation are check‑then‑act across several commits. |
| R2 | M | `app/db.py:263-267` | `db.execute` commits after every statement, so most transitions are several independent commits (`pick_role` saves twice, `confirm_amount` saves then invoices). A crash in between leaves half‑applied state. |
| R3 | M | `app/escrow.py:546-552` | `next_counter("deposit_index")` commits before the invoice row is saved; a failure between them burns an index (harmless, but the admin "orphaned address" list grows). |

### 2.4 Performance

| # | Sev | Where | Finding |
|---|---|---|---|
| P1 | **H** | `app/escrow.py:115` | **Every deal lookup by code is a full table scan**: `code = ? COLLATE NOCASE` cannot use the `UNIQUE(code)` index (BINARY collation). **Confirmed** via `EXPLAIN QUERY PLAN` → `SCAN deals`. Every deal‑room poll and action pays it. |
| P2 | **H** | `app/escrow.py:729-773`, `:862-870`, `:532-545` | Blocking network I/O **inside request threads while holding the deal lock**: a scan or cancel can wait 20 s × retries × fallback providers (~45 s); invoicing waits up to 3 × 8 s for price feeds. |
| P3 | M | `app/escrow.py:1580-1585` | Bulk delete with on‑chain check `time.sleep(0.4)`s per deal inside the HTTP request (200 deals ≈ 80 s+). |
| P4 | M | `app/routes.py:374-410` | One thread per SSE viewer for 15 min (see S12); waitress defaults to 4, the docs ask for 32. |
| P5 | M | `app/db.py` | Missing indexes: `deals(sender_id)`, `deals(receiver_id)` (ban checks, stats), `deals(updated_at)` (every list is ordered by it), `login_codes(email, created_at)`. |
| P6 | L | `web/base.html:10-12` | Render‑blocking Google Fonts request on every page; no long‑lived `Cache-Control` for versioned static files (the `?v=mtime` stamp is there but the headers don't use it); no compression at the app level (only if Caddy is used); 1,091‑line CSS and ~2.8k lines of JS shipped unminified. |
| P7 | L | `app/routes.py:182-221` | The dashboard list expires stale tickets inline (one `UPDATE` + reload per expired row) on a GET. |

### 2.5 Exception handling and logging

| # | Sev | Where | Finding |
|---|---|---|---|
| E1 | M | `app/ltc/chain.py:82-89`, `:145-153` | No retry/backoff on network calls except one fixed 1.5 s sleep on BlockCypher 429. A single timeout fails the whole scan tick. |
| E2 | M | `app/__init__.py:51-52`, `app/console.py` | Logging is `print()`‑based "console events" plus a bare `basicConfig`. No levels in the pretty stream, no deal id / request id fields, no JSON option for log shippers, no redaction filter — nothing stops a future `log(str(config))` from writing the mnemonic. |
| E3 | M | `app/scanner.py:34-56` | The worker is a daemon thread with no shutdown handling; a restart can cut it mid‑tick. It also has no health signal: if it wedges, nothing reports it. |
| E4 | L | `app/escrow.py:600`, `:996` | Raw provider error text (`Could not reach the blockchain: <exception>`) is shown to users — can leak API URLs/tokens in query strings. |
| E5 | L | `app/escrow.py` | Broad `except EscrowError` swallows in `start_scan`/`scan_tick` are correct, but `issue_invoice` can raise `WalletError`/`ValueError` after the counter moved (R3). |

### 2.6 Unused / unnecessary

| Item | Why |
|---|---|
| `tools/refactor_env.py` (308 lines) | One‑off `.env` re‑formatter; writes plaintext secret backups (S2). |
| `data/backups/env-*.bak` | Plaintext secrets (S2). Must be deleted by you after you confirm you have the mnemonic backed up. |
| `restart.ps1` | Windows‑only process killer; superseded by `start.py`, Docker and systemd. |
| `__pycache__/` at repo root | Build artefact (already git‑ignored). |
| `tools/selftest.py`, `tools/e2e.py` | Valuable, but they are ad‑hoc test runners; they become the pytest suite. |
| `.venv` extras not in `requirements.txt`: `lxml`, `pypdfium2`, `python-pptx`, `xlsxwriter`, `pyflakes`, `colorama` | Installed by hand, unused by the app. |
| `users.deals_done`, `users.volume_usd` | Denormalised counters duplicated by `profile_stats` (B14). |
| Scan‑window machinery (`scan_until`, `scan_*` columns, `SCAN_*` settings, `_scan_history`) | Replaced by an automatic watcher (required for "auto‑detect payment"). |
| `pyflakes` reports **no** unused imports or variables — the code itself is tidy. |

---

## 3. Refactor plan

### 3.1 Stack decision

**Keep Flask + SQLite + vanilla JS.** Nothing in the stack is broken; the
problems are concurrency and structure, which can be fixed in place.

* **SQLite stays**, used properly: autocommit connections, explicit
  `BEGIN IMMEDIATE` transactions for every state transition (SQLite's single
  writer lock becomes the cross‑process deal lock), versioned migrations, and
  amounts stored as **decimal strings of base units** — 18‑decimal tokens
  overflow SQLite's 64‑bit integers at ~9.2 ETH / 9.2 BSC‑USDT, so `INTEGER`
  columns cannot hold them. Postgres would add an ops burden (a server to run
  and back up locally on Windows) for a workload of a few writes per second;
  the data layer is kept thin enough that moving later is contained to
  `app/db/`. *Consequence for Docker:* compose runs `web`, `worker` and a
  `caddy` reverse proxy sharing one data volume — there is no separate DB
  container because SQLite is embedded.
* **Watcher becomes its own process** (`python -m app.worker`), with an
  in‑process option for local development. Cross‑process live updates come from
  the `events` table (each web process tails it) instead of the in‑memory bus.
* **Payouts become queued jobs** executed by the worker: claim by
  compare‑and‑swap, sign, **store the signed transaction, then broadcast**,
  track confirmation, and only then mark the deal settled. A crash at any point
  resumes by re‑broadcasting the same bytes — never by signing twice. This is
  what makes release/refund idempotent and what the token gas top‑up needs
  (it is a multi‑transaction sequence).
* **Chain access behind one `ChainAdapter` interface**; the existing LTC code
  moves under it unchanged in behaviour and derivation path.
* New dependencies, each for a job not worth hand‑rolling for money:
  `eth-account` (EVM signing, RLP, EIP‑1559), `solders` (Solana keys and
  transactions), `cryptography` (encrypted seeds), `pytest`. RPC calls stay on
  plain `requests` — no `web3.py`.

### 3.2 Target structure

```
app/
  __init__.py              create_app(): wiring only
  config.py                Settings (env + *_FILE secrets), safe public view, production guards
  logging.py               structured logging (pretty | json), secret‑redaction filter, request/deal context
  security.py              CSRF, rate limiter, security headers/CSP nonce, proxy handling
  errors.py                one error format: {"error": {code, message, ref}}
  db/
    core.py                connections, transaction(), query helpers
    migrations.py          numbered, idempotent migrations (incl. the multi‑asset columns)
  domain/
    amounts.py             Decimal/base‑unit conversion, formatting — no floats
    fees.py                fee calculation per asset
    states.py              status list, phase mapping, allowed transitions (enforced)
  services/
    deals.py               create/join/roles/terms/amount/asset/cancel/dispute (the state machine)
    funding.py             invoice + deposit evaluation (under/over/late/wrong token/reorg)
    payouts.py             payout jobs: plan → sign → store → broadcast → confirm
    moderation.py          disputes, bans, deletes, audit log
    users.py               profiles, stats, avatars
    notifications.py       in‑app notifications (+ moderator email)
    pricing.py             multi‑asset USD prices, cache + fallbacks
    serialise.py           deal → API payload, available actions
  chains/
    base.py                ChainAdapter interface + dataclasses
    registry.py            assets/networks config → adapters
    hd.py                  BIP39/BIP32 (moved from ltc/keys.py) + SLIP‑0010 ed25519
    litecoin/              keys, tx, providers (blockcypher, blockchair, esplora, mock), adapter
    evm/                   rpc client, native + ERC‑20 adapter, gas station
    solana/                rpc client, adapter
    mock.py                in‑memory chain for tests and local dev, any asset
  web/
    pages.py, api_auth.py, api_deals.py, api_admin.py, api_misc.py
  worker.py                deposit watcher + payout executor, health file, graceful shutdown
web/                       templates + static (redesigned in phase 5)
tests/                     pytest: unit + integration
tools/                     newwallet (per family), wallet_tool, verify_sighash, mailtest, testnet_e2e, build_assets
deploy/                    Dockerfile, docker-compose.yml, Caddyfile, systemd units
```

### 3.3 Order of work

1. **Phase 1** – fix S1–S15, B1–B17, R1–R3, P1–P7, E1–E5 in the new
   structure; LTC moves behind the adapter with identical derivation; payouts
   and the watcher become worker jobs; logging/errors/config/security layers.
   Regression: the LTC flow is re‑run end to end on the mock chain and the BIP
   vectors re‑checked after every phase.
2. **Phase 2** – EVM (ETH, USDT/USDC on Polygon and BSC) and Solana adapters,
   gas station, multi‑asset pricing and fees.
3. **Phases 3–6** – deal flow/UI, admin, redesign, tests and deployment, as
   specified.

### 3.4 Assumptions (tell me if any is wrong)

* The site is not yet serving real users (BASE_URL is localhost, 2 deals).
  Migrations are still written to upgrade your existing database in place.
* LTC keeps using `WALLET_MNEMONIC` (also accepted as `LTC_MNEMONIC`). EVM and
  Solana each get **their own** new seed, as the brief asks.
* Deposit detection becomes automatic (a watcher polls open invoices on a
  budget‑aware schedule) — the brief requires auto‑detection, which the manual
  scan button cannot provide. "Check now" remains as a manual nudge.
* Discord/Telegram webhooks are **not** added: the brief makes them conditional
  on the project already using one, and it does not. In‑app notifications and
  the existing moderator email are.

### 3.5 Decisions taken with the owner (fund safety)

| Question | Decision |
|---|---|
| Overpayment | Both sides are warned; at release the **sender chooses** to let the receiver keep the excess or have it returned to an address they give. Excess ≤ 0.5 % (`OVERPAY_TOLERANCE_PERCENT`) just goes to the receiver. Refunds return everything. |
| Underpayment | **Strict**: funded only when the full amount has confirmed; the room shows the shortfall and the sender tops up. Tolerance configurable per install (`UNDERPAY_TOLERANCE_PERCENT`, default 0). |
| Gas for token payouts | **Flat fee in the token** per payout (default 0.10 USDT/USDC), shown before the deal, deducted from the payout and paid to the fee address; the gas wallet tops up deposit addresses. |
| Polygon USDC | **Native Circle USDC only**; USDC.e is detected as a wrong token and recoverable by a moderator. |

### 3.6 Things you need to do now

1. **Delete `data/backups/env-*.bak`** once you have confirmed your mnemonic is
   written down offline. They contain it in plain text.
2. Set `WALLET_EXPOSE_KEYS=false` unless you actively need browser key export.
3. Do not expose this instance beyond 127.0.0.1 until Phase 1 lands (S1).
