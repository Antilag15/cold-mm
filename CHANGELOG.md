# Changelog

## Unreleased — multi-coin escrow rebuild

Work is organised in the phases of the rebuild brief. Audit finding IDs
(S = security, B = bug, R = race, P = performance, E = errors) refer to
[AUDIT.md](AUDIT.md).

### Follow-up — litecoinspace.org (esplora) as the main Litecoin provider

- Esplora (litecoinspace.org) now always leads the Litecoin provider chain,
  also for `.env` files that still use the old `CHAIN_PROVIDER` /
  `CHAIN_FALLBACK` names (those become fallbacks). An explicit
  `LTC_PROVIDERS` is still honoured, with a start-up warning if a keyed API is
  first. Your `.env` already had `LTC_PROVIDERS=esplora,blockcypher,blockchair`.
- Found while verifying it: litecoinspace.org's address endpoints went down
  for a while (Cloudflare 524, origin overloaded) while its block-height
  endpoint kept working. Each check then waited ~45 s (15 s timeout, 2
  retries) before falling back. Now: 6 s connect / 12 s read, one retry, and
  a provider that stops answering is moved to the back for a cool-down
  (2 min, doubling to 10 min while it stays down; reset when it answers),
  with a log line when it goes down and when it recovers (covered by tests;
  live, after litecoinspace.org recovered, checks through the real chain were
  answered by esplora alone, with no BlockCypher requests).
- Tests: +3 (fallback order, cool-down growth, last-resort retry). 156 pass.

### Follow-up — API cost of watching payments, explorers, wallets, start.bat

**Watching payments now spends far fewer API calls** (README "Payment scanning
and API calls" explains the whole schedule):
- While an invoice is empty, a visit is **one balance call**
  (`ChainAdapter.quick_received`: ERC-20 `balanceOf`, `eth_getBalance`,
  Solana `getBalance`); the full scan (transfer logs, wrong tokens, the other
  EVM networks) runs every 6th visit, on the visit that decides expiry, and
  the moment anything arrives. Litecoin's scan is already a single esplora call.
- Invoices are polled at the network's pace for 10 minutes, then half as often
  (max 2 min); closed deals under late-payment watch go from every 10 min for
  72 h to 10 min / 30 min / hourly tiers.
- Cross-network check is 1 call per network instead of 3; EVM "latest block"
  is shared by all deals on a network for up to 3 s; token decimals verified
  once per process instead of every 30-minute health check.
- Net effect per unpaid 30-minute invoice: Polygon/BSC ~630 → ~180 requests,
  Solana ~900 → ~200, plus ~90% less for the 72 h late-payment watch.
- **Your `.env` put BlockCypher first** (`CHAIN_PROVIDER=blockcypher`, fallback
  Blockchair - esplora was not used at all), so every Litecoin check spent the
  BlockCypher free quota. Now `LTC_PROVIDERS=esplora,blockcypher,blockchair`,
  and the app warns at start if a keyed provider is first.
- New **Admin → Overview → System → API requests**: requests per provider in
  the last hour and since start (`app/net.py` `Usage`, reported in the worker
  heartbeat).

**Explorers**: BNB Smart Chain links now go to **bsctrace.com** (testnet:
testnet.bsctrace.com); Polygon stays on **polygonscan.com**. New per-network
`explorer_token` - the "contract 0x…" chip on a token invoice links to the
token's page so buyers can check they hold the right USDT/USDC; wrong-token
deposits in the admin case view link the same way.

**Bugs fixed**
- Coins found on the *wrong EVM network* were recorded under the deal's own
  coin, so the admin case view could never say "on BNB Smart Chain" and the
  recovery form did not pre-select that network. Deposits now carry the asset
  they were seen on; one row per network instead of a new row per balance.
- SOL and the four stablecoins had no minimum beyond `MIN_DEAL_USD` (yours is
  $0.02): a first SOL payment below Solana's rent-exempt minimum fails on
  chain, and a token deal below the 0.10 flat fee left the gas unpaid. Minimum
  is now $1 for those (`min_usd` in assets.toml).
- An existing database is now copied to `data/backups/pre-upgrade-v<N>-*.sqlite3`
  before any schema upgrade runs.

**Wallets and setup**
- `tools/newwallet.py --save` creates phrases only for chain families that
  have none, asks you to confirm they are written down, writes them into
  `.env` and verifies it; never replaces an existing seed. README "Setting up
  the EVM and Solana wallets" walks through it (fee addresses, RPC keys, gas
  wallet, testnet first).
- `tools/upgrade_env.py` rewrites an older `.env` into the current layout
  (renames legacy names, drops obsolete ones, carries everything else over),
  verifies every value and replaces the file atomically - no plaintext backup.
  Your `.env` was upgraded with it: same Litecoin seed (verified by deriving
  the addresses of your existing deals), `LTC_PROVIDERS` fixed,
  `WALLET_EXPOSE_KEYS=false`, `SCAN_*` removed, tagline made multi-coin,
  empty `EVM_MNEMONIC` / `SOLANA_MNEMONIC` / fee-address lines ready to fill.
- **`start.bat`** (double-click on Windows) runs `start.py` with the project's
  `.venv`, else the `py` launcher, else `python`; `start.py` is unchanged.

Tests: +12 (`tests/test_scanning.py`, pre-upgrade copy, wrong-network asset,
live `quick_received` on every testnet). 153 pass, 12 live testnet checks pass.

### Phase 6 — deployment, operations, documentation

- **Docker**: `Dockerfile` (python 3.13-slim, non-root uid 10001, only
  `/data` writable, healthcheck on `/healthz?live=1`) and
  `docker-compose.yml` with three services from one image — `web`, `worker`
  (own healthcheck: `python -m app.worker --healthcheck`, 60 s stop grace)
  and `caddy` (automatic HTTPS). SQLite lives in the shared `data` volume; no
  database container, by design (README explains why). `.env` is mounted
  read-only and parsed by the app itself; seeds can be Docker secrets
  (`*_FILE`). `.dockerignore` keeps `.env`, `secrets/` and `data/` out of the
  build context.
- **systemd**: `deploy/coldmm-web.service`, `deploy/coldmm-worker.service`
  (hardened: `ProtectSystem=strict`, only `data/` writable, `UMask=0077`) and a
  nightly `coldmm-backup.timer`. Replaces the single-process
  `deploy/coldmm.service`, which described the old in-process scanner.
- **Caddyfile** parameterised (`{$DOMAIN}`, `{$UPSTREAM}`) so one file serves
  Docker and a bare VPS; event stream never compressed or buffered.
- **Graceful shutdown**: the web process now handles SIGTERM (as PID 1 in a
  container it previously ignored it and was killed after the timeout); the
  worker already finished its step and released its lease.
- **Health**: `/healthz` = database + worker heartbeat (for uptime monitors);
  `/healthz?live=1` = this web process only (container healthcheck).
- **`tools/backup_db.py`**: consistent online snapshot + integrity check +
  retention, `chmod 600`.
- **Config**: `RUN_WORKER_IN_PROCESS` left empty in `.env.example` (it used to
  force `true`, which would have run a second watcher inside production web
  processes); production warns when `TRUSTED_PROXIES=0`; obsolete `SCAN_*`
  settings are named at start-up; `data_dir()` for tools that need no seeds.
- `wallet_tool.py preflight` checks gas wallets against `gas_wallet_min`.
- **README** rewritten (setup, configuration, tests and testnets, Docker and
  systemd deployment with HTTPS, seeds: create / store / back up / recover,
  gas wallet, adding a coin or network, operations, layout) and
  **deploy/DEPLOY.md** rewritten as a step-by-step server guide ending in a
  go-live checklist.
- Verified: production mode locally (waitress, strict CSP, HSTS, `__Host-`
  Secure/HttpOnly/SameSite cookie, no CORS headers, 1-year static caching,
  cross-site POST refused, JSON logs, readiness flips to 200 once the worker
  runs). Docker itself was not available on the build machine: the image and
  compose file are unbuilt — see "What you need to do".
- Tests: +5 (`tests/test_ops.py`): health endpoints, worker healthcheck,
  backup tool, start-up warnings. 141 pass, plus 12 live testnet checks.

### Phase 5 — design polish and accessibility

- Every page checked in dark and light themes and at 375 px: no horizontal
  scroll, no unlabelled controls, no images without alt text, focus visible,
  reduced motion honoured.
- Strict CSP verified in the browser on every page (landing, dashboard, deal
  room in each state, all admin views, terms, error pages): no violations and
  no console errors in normal use.
- Badges no longer double up a status dot and an emoji; chips in tables no
  longer wrap; long addresses in chips wrap instead of overflowing; landing
  says "Test mode — mock chains" instead of "live on mainnet" when mocked.
- Frontend is ~235 KB uncompressed over 8 files, served with a one-year cache
  on versioned URLs and compressed by the proxy — no build step added.

### Phase 4 — moderator console

The admin page (`web/admin.html`, `web/static/js/admin.js`) was rewritten in
the new design. It has no inline event handlers any more, so the
`LEGACY_INLINE_HANDLERS` escape hatch is gone and the CSP is strict:
`script-src 'self' 'nonce-…'` (a test fails if an `on…=` handler reappears).

| Section | What it does |
|---|---|
| Overview | KPI tiles (active deals, open disputes, volume released, held in escrow); an attention list (watcher offline, blocked coins, disputes, stuck payouts, low gas wallets); a 30-day "released per day" column chart with per-day hover/focus tooltip and a table view; deal pipeline; per-coin table (released volume, escrow fees earned, token network fees, coins held now); gas-wallet balances on demand; system health per coin |
| Cases | Disputes and refund requests, most money at stake first |
| Case view (`#deal=CODE`) | Transcript, evidence, moderator audit trail; money facts; deposits (wrong token / other network flagged); payout jobs; both traders' profiles; **Decide**: force release / refund (optional address, explicit confirmation), dismiss dispute; on-chain balance check; **recover funds** (wrong token, other EVM network, late payment); private notes; archive / restore / delete |
| Deals | Search by code, username or deposit address; filter by status, coin, archived; bulk delete with preview |
| Users / profile (`#user=ID`) | Search; profile with linked accounts, join date, last active, last sign-in; stats (deals, completed, cancelled, disputed, success rate, volume per coin and USD, largest deal); deal history; suspend / unban / delete |
| Payouts | Every payout job with its transactions; filter by state; retry for jobs needing attention |
| Wallets | Per chain family: wallet configured, fee address, coins on/off; LTC xpub; every issued deposit address with seed check and on-demand balance; key reveal only when `WALLET_EXPOSE_KEYS=true` |
| Settings | Escrow fee per coin and confirmations per network, reviewed in a confirm dialog before saving |
| Audit log / Data | Filterable audit log; table browser, CSV export, consistent backup download |

API additions: `GET /api/admin/overview` (database only, cached 10 s; amounts
summed as integers), `GET /api/admin/gas` (chain calls, rate limited like the
other chain lookups). The case payload now carries `resolvable`,
`dismissable`, `archived`, `recovery_assets` and per-deposit network info; the
users list carries each trader's released USD volume. Settings changes are
audited as `before → after`. New per-network `gas_wallet_min` in
`config/assets.toml` (env `GAS_WALLET_MIN_<NETWORK>`) drives the low-gas
warning. Chart colour validated for both themes (single hue, 3:1 contrast).

### Phase 3 — deal flow and deal room

Walked end to end in the browser on mock chains (USDT on Polygon with an
underpayment and top-up, SOL with a dispute) and fixed what that turned up:

- **Stablecoin estimate was wrong**: the amount step showed "≈ 250.04 USDT"
  from the market price in float maths, while the invoice is issued at the
  1:1 peg. The server now sends `amount_estimate`, computed with the same
  exact code path as the invoice; the browser no longer fetches prices.
- **Shortfall shown only after confirmation**: an underpayment now shows the
  missing amount (and a QR for just that amount) as soon as it is seen.
- **Risk of paying twice**: once the full amount is seen, the payment step
  stops showing "Send exactly … / QR" and says nothing more is needed.
- **Duplicate form submissions**: stage re-renders that changed nothing
  attached another submit listener each time, so after a few live updates one
  click on "Save terms" / "State amount" sent several requests. Fixed.
- Payout address: instant format pre-check (EVM/base58/bech32 shape, spaces,
  EVM address on a non-EVM coin) with an inline error; the server still does
  the checksum and network checks.
- Release confirmation states exactly what the seller receives and which fees
  apply; the payout step shows what the executor is doing ("Topping up gas",
  "waiting for the network") instead of a raw job state.
- Progress bar: cancelled / expired / disputed deals keep the steps they
  reached ticked and mark the final step red.
- Terms step reflects who has accepted; amount step says "waiting for your
  partner" after you confirm; misleading "amount already locked in" error
  during the terms step replaced.
- Star rating control (keyboard accessible), "Change your rating" after
  rating; role-aware dispute placeholder; stablecoin amounts always show cents
  (`Asset.fmt`); dashboard and landing fees now agree with the deal room when
  no fee address is set (no fee is charged then).
- Performance: adapters (and eth-account) are warmed in the background at
  start-up - the first EVM deal request went from ~0.6 s to a few ms; the deal
  sidebar and header repaint only when their content changes (avatars were
  re-requested on every refresh); `/favicon.ico` served.
- Mobile: dashboard stats in a 2×2 grid, deal rows re-laid out for phones,
  full-width search; verified no horizontal scroll at 375 px.

### Phase 2 — multi-coin escrow

#### New coins
| Asset | Network | Type | Decimals | Contract (mainnet) |
|---|---|---|---|---|
| LTC | Litecoin | native | 8 | — |
| ETH | Ethereum | native | 18 | — |
| SOL | Solana | native | 9 | — |
| USDT | Polygon | ERC-20 | 6 | `0xc2132D05D31c914a87C6611C10748AEb04B58e8F` |
| USDC | Polygon | ERC-20 | 6 | `0x3c499c542cEF5E3811e1192ce70d8cC03d5c3359` (native Circle USDC) |
| USDT | BNB Smart Chain | BEP-20 | 18 | `0x55d398326f99059fF775485246999027B3197955` |
| USDC | BNB Smart Chain | BEP-20 | 18 | `0x8AC76a51cc950d9822D68b83fE1Ad97B32Cd580d` |

Contracts and decimals were read on-chain (`decimals()`, `symbol()`); the
worker re-verifies chain ids and token decimals every 30 minutes and blocks a
coin whose on-chain values disagree with `config/assets.toml`. Testnet
equivalents: Sepolia, Polygon Amoy (USDC only — Tether has no official Amoy
token), BSC testnet, Solana devnet, Litecoin testnet.

#### Chain adapters (`app/chains/`)
- One `ChainAdapter` interface: `derive_address`, `validate_address`,
  `check_deposits`, `get_balance`, `confirmations`, `estimate_fee`, and
  step-wise payouts (`next_payout_txs` → `broadcast` → `tx_status`). Adding a
  coin on an existing chain is a config entry; a new chain family is one
  adapter plus a line in `registry.py`.
- **EVM** (`chains/evm/`): plain JSON-RPC with endpoint failover (no web3.py),
  `eth-account` for signing, EIP-1559 on Ethereum/Polygon and legacy gas
  price on BSC. Native deposits are read at depth (balance at
  `tip - confirmations + 1`) with a cached binary search for the counter;
  token deposits from `Transfer` logs with an incremental cursor that re-reads
  a reorg margin each check. Log queries name their contracts (public RPCs
  refuse anything else): the configured tokens plus look-alikes per network
  (USDC.e and DAI on Polygon, BUSD on BSC, USDT/USDC on Ethereum).
- **Solana** (`chains/solana/`): `solders` for keys and transactions,
  SLIP-10 `m/44'/501'/n'/0'` (Phantom-compatible). Received at "confirmed",
  funded at "finalized"; counter 0–32. Payouts sweep to zero in one
  transaction; destinations that would be new accounts below the
  rent-exempt minimum are refused up front (a fee output below it is dropped
  instead). An expired, never-landed transaction is re-planned — never
  double-sent.
- HD derivation in one place (`chains/hd.py`): BIP39, BIP32, SLIP-10 — checked
  against the BIP32, SLIP-10 and standard wallet vectors (MetaMask
  `0x9858…Da94`, Phantom `HAgk…pqk` for the "abandon … about" phrase).
- One seed per family; EVM deals share one index counter so no two deals
  share an address on any EVM chain.

#### Gas for token payouts (decision taken with the owner)
USDT/USDC deposit addresses hold no gas. A **gas wallet** (`m/44'/60'/1'/0/0`
on the EVM phrase — one address on every EVM chain) tops up the deposit
address with exactly the gas the transfers need (+10%), waits for that to
confirm, then the token transfers are signed with fresh fee prices and sent.
A flat per-payout `network_fee` in the token (0.10 by default) is deducted
from the payout and sent to `EVM_FEE_ADDRESS`, repaying the gas wallet on
average. If the gas wallet runs dry the payout waits (the funds are safe),
moderators are alerted, and it resumes by itself once the wallet is funded.

#### Deposit edge cases
- Underpayment (strict, owner's choice): shortfall shown, sender tops up.
- Overpayment (owner's choice): sender picks receiver-keeps or return-to-me.
- Wrong token on the right address: flagged, never counted, moderators
  alerted; recoverable by contract from the admin panel or `wallet_tool.py`.
- **Wrong network** (e.g. USDT sent on BSC to a Polygon deal): the same EVM
  key controls the same address on every EVM chain, so the watcher checks
  the other EVM networks every few checks, flags it, and a moderator can
  recover it on that network with the deal's key.
- Late payment after cancel/expiry, reorgs and dropped payments: as Phase 1.

#### Pricing and fees
- Multi-asset USD prices: one CoinGecko call for every symbol, Coinbase and
  Kraken per-symbol fallbacks, 60 s cache, failure back-off, per-symbol
  configured fallbacks. Invoices refuse quotes older than
  `PRICE_MAX_AGE_SECONDS`; stablecoins are invoiced at their peg.
- Invoices round **up** to a friendly precision per coin (LTC 8, ETH/SOL 6,
  stablecoins 2 decimals) so the receiver is never short a rounding step.
- Escrow fee per coin (`FEE_PERCENT_<ID>` or live in Admin), frozen on the
  deal when the invoice is issued; the fee preview is part of the deal.
- Payment QR codes use each chain's URI scheme (BIP21, Solana Pay, EIP-681
  with chain id).

#### Tools
- `tools/newwallet.py` — a phrase per family, first addresses, gas wallet.
- `tools/seedcrypt.py` — encrypt a phrase for `*_ENCRYPTED`.
- `tools/wallet_tool.py` — rewritten for every chain: preflight (incl. gas
  wallet balances), info, deal balances, key export, and sweeps (incl.
  wrong-network and wrong-token) that work with the site down.
- `tools/testnet_e2e.py` — real-testnet deposit → confirm → payout with the
  production adapters.

#### Tests
- Fake EVM and Solana nodes that verify signatures and execute the signed
  transactions (nonces, gas, rent, blockhash expiry), so the adapters run end
  to end offline: 129 tests.
- `pytest -m live`: 12 read-only checks against the real public testnets
  (chain ids, on-chain decimals, fee parameters, response parsing). They
  caught that public RPCs refuse unfiltered log queries.

### Phase 1 — cleanup, fixes, refactor, performance

#### Security
- **S1** Sign-in codes are shown on the page only with the mock chains in
  development. On a live chain without SMTP they print to the server console
  only; production refuses to start without SMTP.
- **S4** Deals are looked up by their random code only — the sequential
  numeric id is never accepted from a client. A non-member sees a join
  *preview* (no transcript) and only for an open deal that is not reserved
  for someone else.
- **S5** CSRF: every state-changing request needs the session's
  `X-CSRF-Token`, and a foreign `Origin` is refused. Covers JSON, multipart
  uploads and body-less posts.
- **S6** Templates receive a public view of the configuration; secrets live in
  a private store on the config object.
- **S7** `X-Forwarded-For` is only trusted for `TRUSTED_PROXIES` hops.
- **S8** Rate limits (per IP and per user) on sign-in, deal actions, chat,
  uploads, QR codes, reads and admin endpoints; invites are capped at 10/hour
  per user so the site cannot be used as a spam relay. `/api/qr` now requires
  sign-in.
- **S9** Security headers: CSP with a per-request nonce (inline handlers still
  allowed until the frontend redesign removes them), HSTS on https, COOP/CORP,
  Permissions-Policy, `no-store` on API responses, sandboxed file downloads.
- **S10** `APP_ENV=production` refuses to start without https `BASE_URL`,
  SMTP, an explicit 32+ char `SECRET_KEY`, real chains and at least one
  enabled asset. Secure `__Host-` session cookie on https.
- **S11** Only the two traders can rate a deal (moderators no longer can).
- **S12** Live-update streams are capped overall (`SSE_MAX_STREAMS`) and per
  user (`SSE_MAX_PER_USER`) and time out after 5 minutes; the browser falls
  back to polling.
- **S14** Emails are masked in logs; sign-in codes never reach a production log.
- **S15** Seeds can come from `*_FILE` (Docker/systemd secrets) or
  `*_ENCRYPTED` (AES-256-GCM, scrypt key from `SEED_ENCRYPTION_KEY`).
- Every log line passes a redaction filter that removes the configured secret
  values and anything shaped like an extended private key or WIF key.
- CSV exports neutralise spreadsheet formulas in user text.
- One seed per chain family (`LTC_MNEMONIC`, `EVM_MNEMONIC`,
  `SOLANA_MNEMONIC`); `WALLET_MNEMONIC` keeps working for Litecoin.

#### Bugs
- **B1** `NaN`, infinity, negative and sub-cent amounts are refused (NaN used
  to be stored and broke the deal room permanently).
- **B2** Deposit confirmations are those of the funds that reach the invoice,
  deepest first — dust sent later cannot hold a deal back.
- **B3** No silent 2 % underpayment: a deal funds only when the confirmed
  amount reaches the invoice (tolerance configurable, default 0). The room
  shows the exact shortfall and the sender tops up the same address.
- **B4/B6** Cancelling or expiring an invoice never abandons its address: it
  stays watched for `LATE_PAYMENT_WATCH_HOURS`, and a late payment freezes the
  deal as *disputed* for a moderator.
- **B5** Payouts are write-ahead: the signed transaction is stored before it
  is broadcast, and a crash resumes by re-broadcasting the same bytes. A deal
  can no longer be stuck in `paying` with no record of the transaction.
- **B7** A seen payment that disappears (reorg, double spend, replaced tx)
  moves the deal back to *awaiting payment*.
- **B8** Payouts only ever spend coins with the full confirmation depth, and a
  deal is settled only when its payout transaction has landed.
- **B9** Unpaid invoices expire when their quote runs out — decided only by a
  chain check made after the expiry time, never blind.
- **B10** A moderator can only force a payout on a deal that has received
  funds, from a state where that makes sense.
- **B11** The deposit shown is the largest one, not whichever came first.
- **B12** The escrow fee is exact integer maths on the *invoiced* amount;
  an overpayment no longer raises the fee.
- **B13** Sign-in emails are sent synchronously; a delivery failure is
  reported to the person waiting for the code.
- **B14** Trader statistics are computed from the deals themselves; the
  denormalised `deals_done`/`volume_usd` columns are gone.
- **B15** No unbounded per-deal lock dictionary (locking moved to the database).
- **B16** Upload and wallet errors use the common error format.
- **B17** Only the newest 10 admin database backups are kept on disk.
- Overpayment (decision taken with the owner): both sides are told when it is
  detected; at release the sender either gives a return address for the excess
  or lets the receiver keep it. Excess within 0.5 % just goes to the receiver.
- The old admin "reset address counter" after purges is removed: it could
  hand a used deposit address to a new deal. Indexes are never reused, and a
  unique index enforces one deal per (family, index).

#### Races and consistency
- **R1/R2** Every deal action runs in one `BEGIN IMMEDIATE` transaction — the
  database write lock is the deal lock, across processes — and every write
  is a compare-and-swap on the deal's version. Status changes are checked
  against an explicit transition table (`app/domain/states.py`).
- **R3** The deposit-index counter moves inside the invoice's transaction.
- Payout idempotency: one active payout job per deal (unique index); 6
  simultaneous "confirm payout" clicks produce exactly one job and one
  transaction (tested).

#### Performance
- **P1** Case-insensitive index on deal codes — deal lookups no longer scan
  the table.
- **P2/P3** No chain or price calls while holding a lock; chain access moved
  to the worker. Bulk delete no longer sleeps inside the request and checks
  at most 25 addresses per request.
- **P5** New indexes: sender, receiver, updated_at, asset+status, watch queue,
  login codes by email+time, deposits, payout jobs, notifications.
- **P6** Long-lived `Cache-Control` on versioned static files in production.
- Deal-room names and completed-deal counts are fetched in one query each.

#### Error handling and logging
- One JSON error shape everywhere: `{"error", "code", "ref"}`; unexpected
  errors show only a reference, the traceback goes to the log.
- All outbound HTTP (chain APIs, RPC nodes, price feeds) goes through one
  client with timeouts, retries with exponential backoff and jitter,
  `Retry-After`, endpoint failover and query-string-free error messages.
- The watcher never dies on a failed request: failures are recorded on the
  deal and retried with backoff; each loop restarts itself after a crash.
- Structured logging: `LOG_FORMAT=pretty` (the familiar console) or `json`
  with request id and deal code on every line.

#### Architecture
- `app/` split into `config`, `db/` (connection + numbered migrations),
  `domain/` (amounts, fees, states — pure), `chains/` (adapter interface,
  HD derivation, Litecoin adapter), `services/` (deals, funding, payouts,
  moderation, users, notifications, pricing, serialisation), `web/`
  (blueprints), `security.py`, `worker.py`.
- Chain assets, contracts, decimals, RPC endpoints and confirmation depths
  moved to `config/assets.toml`.
- The watcher is its own process in production (`python -m app.worker`) with
  a leader lease, heartbeat and graceful shutdown; it runs in-process in
  development. Live updates cross processes by tailing the events table.
- Deposit detection is automatic (the manual 2-minute scan window is gone);
  "Check now" moves a deal to the front of the queue.
- Litecoin providers: new Esplora provider (litecoinspace.org — free, and the
  only one serving Litecoin testnet); BlockCypher/Blockchair kept as fallbacks.
- Database migration 2 converts amounts to exact base-unit strings (18-decimal
  tokens overflow 64-bit integers), adds the asset, watcher, payout-job,
  deposit, notification and settings tables. Verified on a copy of the live
  database: the two completed deals keep identical amounts, fees and indexes.
- **Litecoin derivation is unchanged** (`m/44'/2'/0'/0/n`, same counter):
  verified against the addresses of the existing deals.

#### Removed
| Path | Why |
|---|---|
| `app/escrow.py` | split into `services/deals.py`, `funding.py`, `payouts.py`, `moderation.py`, `users.py`, `serialise.py` |
| `app/routes.py` | split into `app/web/*.py` blueprints |
| `app/scanner.py` | replaced by `app/worker.py` |
| `app/wallet.py` | replaced by `app/chains/wallets.py` + adapters |
| `app/console.py` | replaced by `app/log.py` |
| `app/db.py` | replaced by `app/db/` |
| `app/ltc/rates.py` | replaced by `app/services/pricing.py` (multi-asset) |
| `app/ltc/` | moved to `app/chains/litecoin/` (history kept) |
| `tools/refactor_env.py` | one-off `.env` formatter that wrote plaintext secret backups |
| `tools/selftest.py` | ported to `tests/test_hd_litecoin.py` (+ SLIP-10 vectors) |
| `tools/e2e.py` | ported to `tests/test_flow_ltc.py` (runs in-process, no server needed) |
| `restart.ps1` | Windows-only process killer; `python start.py`, systemd and Docker replace it |
| `deploy/coldmm.service` (Phase 6) | single-process unit for the old in-process scanner; replaced by `coldmm-web`, `coldmm-worker` and `coldmm-backup` units |
| `LEGACY_INLINE_HANDLERS` (Phase 4) | CSP escape hatch for the old admin page's inline `onclick=` handlers; the rewrite has none |
| `__pycache__/` (repo root) | build artefact |
| settings `SCAN_WINDOW_SECONDS`, `SCAN_POLL_SECONDS`, `SCAN_MAX_PER_HOUR`, `CHAIN_PROVIDER` (now `MOCK_CHAINS` / `LTC_PROVIDERS`), `FEE_RATE_LITOSHI_PER_VBYTE` (now `LTC_FEE_RATE`), `DEV_MODE` (derived) | superseded |
| columns `deals.scan_*`, `*_litoshi`, `platform_fee`, `network_fee`, `rate_usd`, `amount_usd`, `users.deals_done`, `users.volume_usd` | replaced by exact base-unit / cents columns (data migrated) |

#### Tests
- `pytest` suite: amounts, fees, payout planning, state machine, BIP32/BIP39/
  SLIP-10/BIP173 vectors, Litecoin transaction signatures re-verified by an
  independent parser, security findings, and ten end-to-end Litecoin deal
  flows (release, refund, dispute, underpay + top-up, dust, overpay return,
  expiry + late payment, cancel + late payment, concurrent payout, address
  validation). 99 tests.
