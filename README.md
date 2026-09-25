# Cold MM — automated multi-coin crypto escrow

Two traders agree a deal; the buyer pays into an address made for that deal
alone; the seller delivers; the buyer releases and the seller is paid out —
automatically, on-chain, with a human moderator only when something goes wrong.

| Coin | Network | Notes |
|---|---|---|
| LTC | Litecoin | native, BIP44 HD wallet; pays out to L…, M… and ltc1… addresses |
| ETH | Ethereum | native |
| SOL | Solana | native |
| USDT, USDC | Polygon (ERC-20) | 6 decimals; native USDC only (USDC.e is flagged as a wrong token) |
| USDT, USDC | BNB Smart Chain (BEP-20) | 18 decimals |

Custodial by design: the operator's HD wallets hold funds during a deal. Read
[AUDIT.md](AUDIT.md) for the security review and [CHANGELOG.md](CHANGELOG.md)
for everything that changed in the rebuild.

---

## Contents

1. [How it works](#how-it-works)
2. [How payment scanning works, and what it costs in API calls](#payment-scanning-and-api-calls)
3. [Run it locally in five minutes](#run-it-locally)
4. [Configuration](#configuration)
5. [Tests, testnets and proving it works](#tests-testnets-and-proving-it-works)
6. [Deploy to a server (HTTPS)](#deploy-to-a-server)
7. [Seeds: creating, storing, backing up, recovering](#seeds)
8. [Setting up the EVM and Solana wallets](#setting-up-the-evm-and-solana-wallets)
9. [Gas for token payouts](#gas-for-token-payouts)
10. [Adding a coin or a network](#adding-a-coin-or-a-network)
11. [Operating it](#operating-it)
12. [Project layout](#project-layout)

---

## How it works

```
Created → Awaiting payment → Payment detected (confirming n/N) → Funded → Released
                                                       ↘ Refunded · Disputed · Cancelled · Expired
```

* **Setup** — the creator picks the coin and network and invites a partner
  (@username reserves the seat). Both confirm roles, terms and the USD amount.
* **Invoice** — the amount is converted at a live rate (stablecoins 1:1), with
  exact integer maths, and a fresh deposit address is derived for this deal
  (`m/44'/2'/…/0/n` LTC, `m/44'/60'/0'/0/n` EVM, `m/44'/501'/n'/0'` Solana).
  The price quote is valid for `PAYMENT_WINDOW_MINUTES`.
* **Watching** — a separate worker process polls every open address, counts
  confirmations and handles underpayment (top up the same address),
  overpayment (the buyer decides at release), wrong token / wrong network
  (flagged, recoverable by a moderator), late payments and reorgs.
* **Payout** — write-ahead: every transaction is signed and stored before it
  is broadcast, so a crash or a double click can never pay twice. Token
  payouts get gas from a separate gas wallet first.
* **Disputes** — either trader can freeze the deal; a moderator reads the
  transcript and evidence and releases, refunds or dismisses.

The state machine is enforced server-side (`app/domain/states.py`); the
browser only draws the buttons the server offers.

## Payment scanning and API calls

Nothing is scanned "in general": the worker only looks at the deposit
addresses of deals that have an **open invoice**, a payment that is still
**confirming**, or a **recently closed** deal that could still receive a late
payment. Addresses of finished deals, and deals still being set up, cost
nothing.

Each visit to an address is scheduled, not continuous:

| Deal state | How often | What one visit costs |
|---|---|---|
| Invoice open, nothing received | every `poll_seconds` for the first 10 minutes (LTC 60 s, ETH 15 s, Polygon/BSC/Solana 10 s), then half as often (max 2 min) | **1 request** — a single balance call. Every 6th visit is a full scan (transfer logs, wrong tokens, the other EVM networks) |
| Payment seen, confirming | every `poll_seconds` until funded | a full scan (EVM ~3, Solana ~5, Litecoin 1) |
| Funded, released, refunded | not watched | 0 |
| Expired / cancelled (late-payment watch, `LATE_PAYMENT_WATCH_HOURS`, 72 h) | every 10 min for 2 h, every 30 min to 24 h, then hourly | 1 request, full scan every 6th |

Roughly, per deal: an invoice left unpaid for 30 minutes costs about **180
requests** on Polygon/BSC, **~110** on Ethereum, **~200** on Solana and **~20**
on Litecoin; watching it for late payments for the following three days costs
about **200** more. A paid deal adds a few dozen while its confirmations count.
Several deals on the same network share one "latest block" lookup, and token
decimals are verified once at start instead of every health check. Price feeds
are one CoinGecko request per minute at most, and only while someone needs a
price.

Where the requests go:

* **Litecoin** — `LTC_PROVIDERS=esplora,blockcypher,blockchair`. Esplora
  (litecoinspace.org) is free, needs no key and has no quota, so it is the
  **main provider** (also for old `.env` files that still name
  `CHAIN_PROVIDER`). It is not unlimited in the sense of guaranteed: it is a
  public service with a fair-use rate limit and occasional outages (its
  address lookups returned Cloudflare 524 "origin timed out" for a while on
  2026-09-25). When it does not answer, that check uses BlockCypher (free:
  100 requests/hour), then Blockchair, and esplora sits out a cool-down (2 min,
  doubling to 10 min while it stays down) so checks do not wait on it; the log
  says when it stops and starts answering. For no outside limits at all, run
  your own Litecoin Core + electrs and set `ESPLORA_URL_LITECOIN=`.
* **Ethereum, Polygon, BSC, Solana** — the `RPC_URLS_<NETWORK>` you set, tried in
  order. `config/assets.toml` ships free public endpoints (publicnode and
  others), which work but are rate limited and have no SLA; for real use put a
  free-tier key from Alchemy, Infura or QuickNode (EVM) and Helius or QuickNode
  (Solana) first. At ~200 requests per invoice, a free plan covers thousands of
  invoices a month.

**Admin → Overview → System → API requests** shows the real count per provider
for the last hour and since start, so you can compare it with your plan.
Buyers who do not want to wait can press *Check now* in the deal room.

## Run it locally

Requirements: Python 3.12+ (3.13 recommended), Git.

**Windows**: double-click **`start.bat`** (or run it from a terminal). It finds
Python — the project's `.venv` once it exists, else the `py` launcher — and runs
`start.py`. **Any OS**:

```bash
git clone <your repo> coldmm && cd coldmm
python start.py
```

`start.py` creates `.venv`, installs `requirements.txt`, copies
`.env.example` to `.env` and starts the app on <http://127.0.0.1:5000>.
Out of the box `.env` has `MOCK_CHAINS=true`: every coin runs against a local
simulated chain, **nothing real moves**, sign-in codes are shown on screen and
each invoice gets a *Simulate payment* button. The watcher runs inside the web
process in development.

Manual equivalent:

```bash
python -m venv .venv
.venv/bin/pip install -r requirements.txt        # Windows: .venv\Scripts\pip
cp .env.example .env
.venv/bin/python run.py
```

Make yourself a moderator with `ADMIN_EMAILS=you@example.com` in `.env`, sign
in with that address and open **Admin**.

## Configuration

Everything is in `.env`; [`.env.example`](.env.example) documents every
variable in eight sections. The ones that matter most:

| Variable | Meaning |
|---|---|
| `APP_ENV` | `development` or `production` (production refuses to start with unsafe settings) |
| `NETWORK` | `mainnet` or `testnet` — switches every coin at once (Litecoin testnet, Sepolia, Polygon Amoy, BSC testnet, Solana devnet) |
| `MOCK_CHAINS` | `true` for simulated chains (development only) |
| `LTC_MNEMONIC`, `EVM_MNEMONIC`, `SOLANA_MNEMONIC` | one BIP39 phrase per chain family (see [Seeds](#seeds)); each also accepts `_FILE` and `_ENCRYPTED` forms |
| `LTC_FEE_ADDRESS`, `EVM_FEE_ADDRESS`, `SOLANA_FEE_ADDRESS` | where escrow fees go; no fee is charged on a family without one |
| `PLATFORM_FEE_PERCENT`, `FEE_PERCENT_<ASSET>` | escrow fee, taken from the payout on release (refunds never pay it); editable live in Admin → Settings |
| `RPC_URLS_ETHEREUM` / `_POLYGON` / `_BSC` / `_SOLANA` | JSON-RPC endpoints, comma-separated, tried in order. Use a provider key (Alchemy, Infura, QuickNode, Helius) for real use |
| `BASE_URL` | the public `https://` URL — also turns on Secure cookies and HSTS |
| `SECRET_KEY` | 32+ random characters in production |
| `SMTP_*`, `MAIL_FROM` | sign-in codes are emailed (required in production) |
| `ADMIN_EMAILS` | moderator accounts |
| `TRUSTED_PROXIES` | `1` behind Caddy/nginx, else `0` |

Coins, contracts, decimals, confirmation depths and explorers live in
[`config/assets.toml`](config/assets.toml) (with testnet overrides per
network); `.env` can override the common values (`CONFIRMATIONS_<NETWORK>`,
`ASSET_<ID>_ENABLED=false`, `NETWORK_FEE_<ASSET>`, …).

**Email**: Gmail with an App Password works for testing (`SMTP_HOST=smtp.gmail.com`,
`SMTP_PORT=587`, `SMTP_TLS=true`, `MAIL_FROM` = the same Gmail address). For a
real launch use a transactional provider on your own domain (Brevo, Resend,
Mailgun, Postmark) with SPF and DKIM. Check it with
`python tools/mailtest.py you@example.com`.

## Tests, testnets and proving it works

```bash
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest                 # ~140 tests, a few seconds
.venv/bin/python -m pytest -m live         # real testnet RPC checks (network needed)
```

The suite drives complete deals through the HTTP API against fake chain nodes
that execute the real signed transactions: every coin, underpay + top-up,
overpay, wrong token, wrong network recovery, reorgs, dropped transactions,
empty gas wallet, disputes, admin actions, CSRF, rate limits, CSP.

Then prove each coin on a **real testnet** before taking real money — the
tool uses the same adapter code as the site, including gas top-ups:

```bash
# .env: NETWORK=testnet, MOCK_CHAINS=false, testnet seeds
python tools/testnet_e2e.py SOL --airdrop
python tools/testnet_e2e.py LTC --amount 0.01
python tools/testnet_e2e.py ETH --amount 0.001            # Sepolia
python tools/testnet_e2e.py USDC-POLYGON --amount 1       # Amoy; gas wallet needs POL
python tools/testnet_e2e.py USDT-BSC --amount 1           # gas wallet needs tBNB
python tools/wallet_tool.py preflight                     # the go-live check
```

## Deploy to a server

One small Linux VPS (1 vCPU / 1–2 GB) is plenty. Serverless platforms cannot
run this: it needs a long-running worker, persistent disk and long-lived
event streams. Full step-by-step guide: [deploy/DEPLOY.md](deploy/DEPLOY.md).

### Option A — Docker Compose (recommended)

```bash
cp .env.example .env         # then set production values (below)
export DOMAIN=escrow.example.com
docker compose up -d --build
docker compose logs -f worker
```

Three containers from one image: `web` (site + API), `worker` (watcher +
payouts) and `caddy` (HTTPS with automatic Let's Encrypt certificates). The
SQLite database lives in the `data` volume shared by web and worker.
**Why SQLite, not a database container?** A single escrow server has one
writer at a time and modest volume; SQLite in WAL mode with the app's
`BEGIN IMMEDIATE` deal locks is simpler to run, back up and restore than a
database server, and there is nothing to expose. The data access layer is
isolated in `app/db/` if you ever outgrow it.

### Option B — systemd + Caddy on the host

`deploy/coldmm-web.service`, `deploy/coldmm-worker.service`,
`deploy/coldmm-backup.timer` and `deploy/Caddyfile` — see DEPLOY.md.

### Production `.env` essentials

```ini
APP_ENV=production
NETWORK=mainnet
MOCK_CHAINS=false
BASE_URL=https://escrow.example.com
SECRET_KEY=<python -c "import secrets; print(secrets.token_hex(32))">
TRUSTED_PROXIES=1
ADMIN_EMAILS=you@example.com
SMTP_HOST=… SMTP_USER=… SMTP_PASS=… MAIL_FROM=…
LTC_MNEMONIC_FILE=/run/secrets/ltc_mnemonic      # or _ENCRYPTED, see Seeds
EVM_MNEMONIC_FILE=/run/secrets/evm_mnemonic
SOLANA_MNEMONIC_FILE=/run/secrets/solana_mnemonic
RPC_URLS_ETHEREUM=https://…  RPC_URLS_POLYGON=https://…  RPC_URLS_BSC=https://…  RPC_URLS_SOLANA=https://…
LTC_FEE_ADDRESS=…  EVM_FEE_ADDRESS=…  SOLANA_FEE_ADDRESS=…
WALLET_EXPOSE_KEYS=false
```

With `APP_ENV=production` the app refuses to start without https, SMTP, a
strong secret key or any enabled coin, and warns about everything else it
considers risky. Production also sets: Secure `__Host-` session cookies, HSTS,
a strict Content-Security-Policy (scripts only from the site plus one nonce'd
block), `frame-ancestors 'none'`, same-origin CORS (no cross-origin API access
at all), CSRF tokens plus Origin checks on every write, rate limits, debug off.

Health: `GET /healthz` (database and worker heartbeat, 503 when either is
wrong — point an uptime monitor at it); `GET /healthz?live=1` checks the web
process only.

## Seeds

Each chain family has **one** BIP39 phrase; every deal address is derived from
it, so the phrase *is* the money.

**Create** (on a trusted machine, offline if you can):

```bash
python tools/newwallet.py                  # LTC, EVM and Solana phrases + first addresses
python tools/newwallet.py --family evm --network testnet
```

Write each phrase on paper (or metal) and store two copies in different safe
places **before** any deal uses it. Never photograph it or keep it in cloud
storage, chat or email.

**Give them to the app**, best first:

1. `*_ENCRYPTED` — `python tools/seedcrypt.py encrypt EVM_MNEMONIC` prints an
   `EVM_MNEMONIC_ENCRYPTED=amm1:…` line (AES-256-GCM, scrypt key). Give the
   app the key via `SEED_ENCRYPTION_KEY_FILE` pointing at a file only the service
   can read. A leaked `.env` or backup then reveals nothing.
2. `*_FILE` — `EVM_MNEMONIC_FILE=/run/secrets/evm_mnemonic` (Docker secrets or a
   `chmod 600` file owned by the service user).
3. Plain `EVM_MNEMONIC=…` in `.env` (`chmod 600`) — simplest, least protected.

Seeds and keys are never logged (a redaction filter strips anything that looks
like one), never sent to the browser, and private-key export in Admin is off
unless `WALLET_EXPOSE_KEYS=true`.

**Back up the database too** — nightly with `tools/backup_db.py` (the timer /
compose command does it) and copy the snapshots off the server. The seed
recreates every key; the database says which derivation index belongs to which
deal and what it holds. Backups contain no keys.

**Recover** after losing the server: restore `.env` (or the secret files) and the
latest database snapshot into `data/automm.sqlite3`, start the app, then run
`python tools/wallet_tool.py deals --balances` to see every address and what
it holds. The same seed in any BIP39 wallet (Electrum-LTC, MetaMask/Rabby,
Phantom — using the derivation paths above) reaches the same funds, and
`wallet_tool.py key <DEAL>` / `sweep <DEAL> <to>` work without the web app.

## Setting up the EVM and Solana wallets

One phrase covers **all three EVM chains** (Ethereum, Polygon, BNB Smart
Chain — same addresses on each, so USDT/USDC on Polygon and BSC and ETH share
it); a second phrase covers **Solana**. Use new phrases made for the escrow,
never your personal wallet.

1. **Create them** (on the machine that runs the site, or an offline one):

   ```bash
   .venv\Scripts\python tools\newwallet.py --save          # Windows
   .venv/bin/python tools/newwallet.py --save               # Linux/macOS
   ```

   It creates a phrase only for chain families that have none in `.env` yet
   (it never replaces an existing seed — that one controls deal funds), prints
   each phrase with its first addresses and the **gas wallet** address, asks
   you to type `SAVED` once you have written them down, then writes
   `EVM_MNEMONIC=` / `SOLANA_MNEMONIC=` into `.env` and re-checks the file.
   Without `--save` it only prints them.
2. **Write each phrase down** — two paper copies, kept in different places.
   Anyone with the phrase can take every deal's funds on that chain.
3. **Optional, recommended**: encrypt them at rest —
   `python tools/seedcrypt.py encrypt EVM_MNEMONIC` — and keep the key in the
   file named by `SEED_ENCRYPTION_KEY_FILE` (see [Seeds](#seeds)).
4. **Set fee addresses** (your own wallets, not the escrow ones):
   `EVM_FEE_ADDRESS=0x…` and `SOLANA_FEE_ADDRESS=…`. Without them no escrow fee
   or token network fee is charged on those chains.
5. **RPC endpoints**: add `RPC_URLS_ETHEREUM`, `RPC_URLS_POLYGON`, `RPC_URLS_BSC`
   and `RPC_URLS_SOLANA` with your provider keys (see
   [Payment scanning](#payment-scanning-and-api-calls)).
6. **Fund the gas wallet** (printed as `gas wallet m/44'/60'/1'/0/0 0x…`, also
   shown in Admin → Overview → Gas wallets): a little **POL on Polygon** and
   **BNB on BSC** pays the gas for USDT/USDC payouts. Solana and native ETH/LTC
   deals need no gas wallet — each deposit address pays its own fee.
7. **Restart** (close the window and run `start.bat` again). ETH, SOL, USDT and
   USDC appear in the coin picker; `python tools/wallet_tool.py preflight`
   checks everything.
8. **Try it on testnet first**: `NETWORK=testnet`, testnet phrases
   (`newwallet.py --network testnet`), then `python tools/testnet_e2e.py SOL
   --airdrop` and the other coins — see [Tests](#tests-testnets-and-proving-it-works).

To look at the funds in a normal wallet app, the paths match the usual ones:
MetaMask/Rabby (`m/44'/60'/0'/0/n` — account 1 is deal index 0) and Phantom /
Solflare (`m/44'/501'/n'/0'`). Only import an escrow phrase into a wallet app
on a trusted device, and never while the site could be paying out from the
same address.

## Gas for token payouts

USDT/USDC deposit addresses hold no POL/BNB, so a token payout first sends
native gas from a dedicated **gas wallet** (EVM phrase, `m/44'/60'/1'/0/0`),
then the token transfer. To cover that cost each token payout carries a small
**flat network fee in the token** (e.g. 0.10 USDT, `network_fee` in
`assets.toml`), shown to both traders before they agree and sent to your fee
address. Keep the gas wallet funded: Admin → Overview → *Gas wallets* shows each
balance and warns below `gas_wallet_min`; if it runs dry the payout waits
(never fails) and moderators are alerted until you top it up. Leftover gas at
deposit addresses is dust by design (sized per transfer).

## Adding a coin or a network

A **token on an existing EVM network** is configuration only — add to
`config/assets.toml`:

```toml
[asset."DAI-POLYGON"]
network = "polygon"
symbol = "DAI"
name = "Dai"
kind = "token"
decimals = 18                      # verify on the explorer - the app checks it on chain at start
invoice_decimals = 2
coingecko = "dai"
stable = true
peg_usd = "1"
network_fee = "0.10"
order = 8

  [asset."DAI-POLYGON".mainnet]
  contract = "0x8f3Cf7ad23Cd3CaDbD9735AFf958023239c6A063"

  [asset."DAI-POLYGON".testnet]
  contract = ""                    # empty = disabled on testnet
```

then add its icon to `web/partials/coins.html` / `COIN_SYMBOL` in
`web/static/js/common.js`, and remove it from `watch_tokens` if it was listed
there. The worker's health check refuses a token whose on-chain decimals
disagree with the config.

A **new EVM network** is a `[network.<id>]` block (chain id, RPC URLs,
explorers, confirmations, `tx_type`, testnet sub-table) — the EVM adapter and
key derivation are shared. A **new chain family** needs an adapter implementing
`app/chains/base.py:ChainAdapter` (derive address, get balance, scan deposits,
confirmations, build/sign/broadcast payout, fee estimate, validate address),
registered in `app/chains/registry.py`, plus a fake node for tests.

## Operating it

* **Admin → Overview** — what needs attention (disputes, stuck payouts, blocked
  coins, offline worker, low gas), volume and fees per coin, coins held now.
* **Payouts that need attention** retry from their last recorded step — never
  resend blindly from a wallet while a job exists.
* **Logs** — structured, levels + timestamps + deal code; `LOG_FORMAT=json` for
  log shippers. `docker compose logs -f` / `journalctl -u coldmm-worker -f`.
* **Upgrades** — pull, rebuild/restart; database migrations run automatically
  at start and are recorded in `schema_migrations`. Back up first.
* **Changing confirmations or fees** — Admin → Settings (audited, applies to new
  invoices).

## Project layout

```
app/
  chains/        adapters: litecoin/, evm/, solana/ (+ fake nodes), HD keys, registry
  domain/        amounts (exact integer maths), fees, deal state machine
  services/      deals, funding (watcher), payouts (write-ahead executor), pricing,
                 moderation, overview, notify, auth, users, health, serialise
  db/            SQLite access and numbered migrations
  web/           Flask blueprints: pages, deal/auth/admin/misc APIs
  worker.py      watcher / payouts / housekeeping threads, leader lease, heartbeat
  config.py      .env loading, validation, production guard
config/assets.toml   coins, networks, contracts, confirmations
web/             Jinja templates, CSS design system, vanilla JS
tools/           newwallet, seedcrypt, wallet_tool, testnet_e2e, backup_db, mailtest
tests/           pytest suite (fake chains) + live testnet checks
deploy/          Caddyfile, systemd units, DEPLOY.md
Dockerfile, docker-compose.yml
```
