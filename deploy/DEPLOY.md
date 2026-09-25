# Deploying Cold MM

One small Linux VPS (Ubuntu 24.04, 1 vCPU, 1–2 GB RAM, 20 GB disk) runs the
whole thing. Two ways: **Docker Compose** (A) or **systemd + Caddy on the
host** (B). Both give you the same three pieces:

| Piece | What it does |
|---|---|
| web | site + API (waitress), listens on 127.0.0.1:8000 / the compose network |
| worker | payment watcher, payout executor, expiry, chain health checks |
| Caddy | HTTPS (automatic Let's Encrypt), compression, forwards to web |

The database is SQLite in `data/` (shared by web and worker). Do **not** run
this on serverless platforms: the worker is a long-running process, deal rooms
hold event streams open for minutes, and the database, uploads and secret key
live on disk.

---

## 0. Before the server: seeds and accounts

1. On a trusted machine: `python tools/newwallet.py` → three phrases (Litecoin,
   EVM, Solana). **Write them down offline, twice.** They are the money.
2. Fee addresses you control (one per chain family) for `*_FEE_ADDRESS`.
3. RPC provider keys (Alchemy/Infura/QuickNode for Ethereum/Polygon/BSC,
   Helius/QuickNode for Solana). Public endpoints are rate limited.
4. SMTP credentials on your own domain (SPF + DKIM) for sign-in codes.
5. A domain whose A/AAAA record points at the server.

## 1. Server basics

```bash
sudo apt update && sudo apt upgrade -y
sudo apt install -y ufw unattended-upgrades
sudo ufw allow OpenSSH && sudo ufw allow 80,443/tcp && sudo ufw allow 443/udp
sudo ufw enable
```

The app itself is never exposed: only Caddy listens publicly.

## 2. Configuration (both options)

```bash
sudo mkdir -p /srv/coldmm && sudo chown $USER /srv/coldmm
git clone <your repo> /srv/coldmm && cd /srv/coldmm
cp .env.example .env && chmod 600 .env
```

Edit `.env`:

```ini
APP_ENV=production
NETWORK=mainnet
MOCK_CHAINS=false
BASE_URL=https://escrow.example.com
SECRET_KEY=<python3 -c "import secrets; print(secrets.token_hex(32))">
HOST=127.0.0.1
PORT=8000
TRUSTED_PROXIES=1
ADMIN_EMAILS=you@example.com
SMTP_HOST=...  SMTP_PORT=587  SMTP_USER=...  SMTP_PASS=...  SMTP_TLS=true
MAIL_FROM=Cold MM <no-reply@example.com>
RPC_URLS_ETHEREUM=https://eth-mainnet.g.alchemy.com/v2/<key>
RPC_URLS_POLYGON=https://polygon-mainnet.g.alchemy.com/v2/<key>
RPC_URLS_BSC=https://bsc-dataseed.bnbchain.org
RPC_URLS_SOLANA=https://mainnet.helius-rpc.com/?api-key=<key>
LTC_FEE_ADDRESS=...
EVM_FEE_ADDRESS=0x...
SOLANA_FEE_ADDRESS=...
WALLET_EXPOSE_KEYS=false
```

**Seeds** — pick one (README → Seeds explains each):

* files: `mkdir -m 700 secrets`, one phrase per file (`chmod 600`), and
  `LTC_MNEMONIC_FILE=/run/secrets/ltc_mnemonic` (Docker) or
  `LTC_MNEMONIC_FILE=/srv/coldmm/secrets/ltc_mnemonic` (systemd), same for
  `EVM_` and `SOLANA_`;
* encrypted: `python tools/seedcrypt.py encrypt LTC_MNEMONIC` → paste the
  `LTC_MNEMONIC_ENCRYPTED=amm1:...` line, and keep the key in a file given by
  `SEED_ENCRYPTION_KEY_FILE`.

## 3A. Docker Compose

```bash
curl -fsSL https://get.docker.com | sh
cd /srv/coldmm
# Docker secrets: uncomment the `secrets:` blocks in docker-compose.yml
echo "DOMAIN=escrow.example.com" >> .env      # read by compose for Caddy
docker compose up -d --build
docker compose ps                              # web and worker "healthy"
docker compose logs -f worker
```

Upgrade: `git pull && docker compose up -d --build` (migrations run on start).
Backups: `docker compose exec worker python tools/backup_db.py`, e.g. from the
host's crontab, then copy `/var/lib/docker/volumes/coldmm_data/_data/backups`
off the server.

## 3B. systemd + Caddy

```bash
sudo apt install -y python3-venv caddy
sudo useradd --system --home /srv/coldmm --shell /usr/sbin/nologin coldmm
cd /srv/coldmm
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
sudo mkdir -p data && sudo chown -R coldmm:coldmm data .env secrets 2>/dev/null
sudo chmod 600 .env

sudo cp deploy/coldmm-web.service deploy/coldmm-worker.service \
        deploy/coldmm-backup.service deploy/coldmm-backup.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now coldmm-web coldmm-worker coldmm-backup.timer

sudo cp deploy/Caddyfile /etc/caddy/Caddyfile
echo "DOMAIN=escrow.example.com" | sudo tee /etc/default/caddy
sudo systemctl edit caddy        # add:  [Service]  EnvironmentFile=/etc/default/caddy
sudo systemctl restart caddy
```

Logs: `journalctl -u coldmm-web -u coldmm-worker -f`. Upgrade: `git pull`,
`.venv/bin/pip install -r requirements.txt`, `sudo systemctl restart
coldmm-web coldmm-worker`.

## 4. Prove it before taking money

1. `https://escrow.example.com/healthz` → `{"ok": true, ...}` (point an uptime
   monitor at it).
2. `python tools/wallet_tool.py preflight` (inside the container:
   `docker compose exec worker python tools/wallet_tool.py preflight`) — real
   chains, mainnet, SMTP, https, the production guard, every coin's RPC (chain
   id, token decimals on chain), live prices and gas-wallet balances against
   their minimum, then warnings such as missing fee addresses. It must say READY.
3. Admin → Overview: every coin "ok", watcher running, gas wallets checked.
4. **Fund the gas wallets** (Admin → Overview → Gas wallets shows the
   addresses): a little POL on Polygon and BNB on BSC; ETH only if you add
   Ethereum tokens.
5. Run one small real deal per coin between two accounts you own, all the way
   to payout, and one refund.

## 5. Day to day

* **Admin → Overview** first thing: disputes, stuck payouts, low gas, offline
  watcher, blocked coins.
* **Backups**: nightly snapshot (timer / cron) + copy off the server. Test a
  restore once: stop the app, copy a snapshot to `data/automm.sqlite3`, start.
* **Secrets rotation**: a leaked `.env` means moving funds — create new
  phrases, set them, and sweep old deal addresses with `wallet_tool.py sweep`
  after their deals close (old deals keep using their own keys; never delete
  an old phrase while any deal address from it may hold funds).
* **Scaling**: one web + one worker handles thousands of deals a day. More
  web threads: `WEB_THREADS`. Do not run a second server against a copy of the
  database.

## Go-live checklist

- [ ] Seed phrases written down offline (two copies, two places); none in chat, email or cloud
- [ ] Seeds supplied as `_FILE` or `_ENCRYPTED`, `.env` is `chmod 600`, `WALLET_EXPOSE_KEYS=false`
- [ ] Old plaintext seed backups deleted (`data/backups/env-*.bak` from the old tool — see AUDIT.md 3.6)
- [ ] `APP_ENV=production`, `MOCK_CHAINS=false`, `NETWORK=mainnet`, `BASE_URL=https://…`, strong `SECRET_KEY`
- [ ] SMTP on your own domain with SPF/DKIM; `tools/mailtest.py` delivers to Gmail and Outlook inboxes
- [ ] Paid RPC endpoints for every network; `preflight` all green
- [ ] Fee addresses set for every chain family you charge on; fees/confirmations reviewed in Admin → Settings
- [ ] Gas wallets funded on Polygon and BSC; low-gas thresholds (`gas_wallet_min`) sensible
- [ ] `ADMIN_EMAILS` set; moderators know the dispute process; `MOD_ALERT_EMAILS` reaches someone
- [ ] Every coin run end-to-end on its testnet (`tools/testnet_e2e.py`) and once for real with small amounts
- [ ] HTTPS works, HTTP redirects, HSTS on; `/healthz` monitored
- [ ] Nightly backups running and copied off-site; one restore tested
- [ ] Firewall: only 22, 80, 443 open; SSH keys only; unattended upgrades on
- [ ] Terms page (`/tos`) reviewed for your jurisdiction; you understand this is a custodial service
