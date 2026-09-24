# Deploying Cold MM

One small VPS. 1 vCPU and 1 GB is plenty — the app is idle by design, because
nothing reads the blockchain on a timer.

## Why not somewhere easier

**Vercel, Netlify and anything serverless will not run this.** Three reasons,
all structural rather than fixable with configuration:

* The scan worker is a background thread started inside the process
  (`app/scanner.py`). Serverless has no process to keep it in.
* Deal rooms hold an open `text/event-stream` connection for up to 15 minutes.
  Serverless request timeouts are seconds.
* SQLite, uploaded evidence, `secret_key` and `dev_seed.hex` all live on local
  disk and must survive a restart.

Render, Railway and Heroku can work, but only pinned to **one** instance with a
persistent volume attached. The moment the platform scales you to two, you have
two scan workers spending twice your chain API budget on the same deals.

## 1. Server

Ubuntu 24.04 (Caddy is in its standard repositories; on 22.04 you would have
to add Caddy's own apt repository first). As a user with sudo:

```bash
sudo apt update && sudo apt install -y python3-venv caddy rsync
```

Create a dedicated account so the app is not running as you:

```bash
sudo useradd --system --home /srv/coldmm --shell /usr/sbin/nologin coldmm
```

## 2. Code

From your machine — note the exclusions, especially `.env`:

```bash
rsync -av --exclude .venv --exclude data --exclude .env --exclude __pycache__ --exclude .claude ./ you@your-server:/tmp/coldmm/
```

On the server:

```bash
sudo mv /tmp/coldmm /srv/coldmm && cd /srv/coldmm && sudo python3 -m venv .venv
```

**From Windows** there is no `rsync`, but Windows 10 and 11 ship `tar` and
`scp`. Pack the project without the secrets, the database or the venv (run in
PowerShell from anywhere):

```powershell
tar --exclude=.venv --exclude=data --exclude=.env --exclude=__pycache__ --exclude=.claude -czf "$HOME\coldmm.tar.gz" -C "C:\Auto mm" .
```

```powershell
scp "$HOME\coldmm.tar.gz" you@your-server:/tmp/
```

and unpack it on the server instead of the `mv` above:

```bash
sudo mkdir -p /srv/coldmm && sudo tar xzf /tmp/coldmm.tar.gz -C /srv/coldmm && cd /srv/coldmm && sudo python3 -m venv .venv
```

```bash
sudo /srv/coldmm/.venv/bin/pip install -r requirements.txt waitress
```

`waitress` is deliberately not in `requirements.txt` — it is only needed here.

## 3. Configuration

Write `/srv/coldmm/.env` by hand on the server. Never copy the development one
up: it points at localhost, and its wallet phrase has been on your laptop.

Start from the blank template and fill it in:

```bash
sudo cp /srv/coldmm/.env.example /srv/coldmm/.env && sudo nano /srv/coldmm/.env
```

Generate a **fresh** wallet phrase on the server and write it down offline:

```bash
sudo /srv/coldmm/.venv/bin/python /srv/coldmm/tools/newwallet.py
```

These differ from the development defaults and all of them matter:

| Setting | Production value | Why |
|---|---|---|
| `BASE_URL` | `https://your-domain` | the `https://` prefix is what marks the session cookie Secure |
| `HOST` | `127.0.0.1` | Caddy reaches it on localhost; never bind this publicly |
| `PORT` | `8000` | must match the unit file and the Caddyfile |
| `WALLET_EXPOSE_KEYS` | `false` | otherwise a moderator can reveal a spendable key in a browser |
| `CHAIN_PROVIDER` | `blockcypher` | `mock` moves no real coins |
| `NETWORK` | `mainnet` | |
| `BLOCKCYPHER_TOKEN` | your token | the tokenless tier throttles within a few deals |
| `REQUIRED_CONFIRMATIONS` | `2` | one confirmation is fine on a laptop, thin for real money |
| `MAX_DEAL_USD` | what you will stand behind | |
| `SMTP_HOST` etc. | a real provider | with SMTP empty, sign-in codes only print to the journal |
| `ADMIN_EMAILS` | your address | these accounts get `/admin` |

Then lock the file down — it holds the phrase that controls every deal's funds:

```bash
sudo chown -R coldmm:coldmm /srv/coldmm && sudo chmod 600 /srv/coldmm/.env
```

## 4. Service

```bash
sudo cp /srv/coldmm/deploy/coldmm.service /etc/systemd/system/coldmm.service
```

```bash
sudo systemctl daemon-reload && sudo systemctl enable --now coldmm
```

```bash
sudo systemctl status coldmm
```

The thread count in that unit is not arbitrary. Every open deal room holds one
thread for its event stream, and waitress defaults to four — with the default,
the fifth visitor hangs. If you would rather not think about it, set
`SSE_ENABLED=false` and the rooms poll instead.

## 5. TLS

Point your domain's A record at the server **first**; Caddy fetches the
certificate on the first request and needs DNS to already resolve.

Edit the domain on line 10, then:

```bash
sudo cp /srv/coldmm/deploy/Caddyfile /etc/caddy/Caddyfile && sudo systemctl reload caddy
```

That is the whole TLS setup. No certbot, no renewal cron.

## 6. Prove it before taking money

```bash
sudo -u coldmm /srv/coldmm/.venv/bin/python /srv/coldmm/tools/wallet_tool.py preflight
```

It refuses to pass while the mock provider is on, no wallet is configured, or
the chain API is unreachable.

```bash
sudo -u coldmm /srv/coldmm/.venv/bin/python /srv/coldmm/tools/mailtest.py you@example.com
```

Then open the site, sign in with a real code, and run one deal end to end with
an amount you are willing to lose.

## Backups

**Back up the mnemonic and `data/automm.sqlite3` together.** Neither is any use
alone — the phrase derives the keys, the database maps each deal to its
derivation index. With only the phrase you cannot tell which address belongs to
whom.

`data/uploads/` holds the evidence files a moderator needs to judge a dispute,
so it is worth copying too.

```bash
sudo tar czf ~/coldmm-$(date +%F).tar.gz -C /srv/coldmm data
```

Keep the phrase somewhere the server cannot reach. A backup of both, stored on
the same machine, protects you from nothing.

## Day to day

```bash
journalctl -u coldmm -f
```

```bash
sudo systemctl restart coldmm
```

Restart after any change to `.env` or to Python. Edits to HTML, CSS or JS need
only a browser refresh — those are served with an `?v=<mtime>` stamp, so a
changed file is picked up on the next load.

## Before you are live

Hosting this publicly means holding other people's money in your name. Most
countries regulate custodial money transmission, and "it is automated" is not a
defence. Know where you stand before you accept a deposit from someone who is
not you.
