# Deploying the always-on harness

The harness is one Python process with no model behind it by default, so it needs about 256 MB of RAM, no GPU and
no open inbound port: Telegram is reached by outbound long polling only. Anything that can run Docker will do.
Pick one host below. Everything here is free, with the caveats noted.

## What you need first

1. **A `.env` file.** Copy `.env.example` to `.env` and fill in the parts you want:
   - `TELEGRAM_BOT_TOKEN`: message [@BotFather](https://t.me/BotFather), send `/newbot`, copy the token.
   - `TELEGRAM_ALLOWED_CHAT_ID`: leave blank on the first start. Message your bot, read the chat id the log prints
     (`docker compose logs aoh`), put it in `.env`, then restart.
   - `AOH_WEB_TOKEN`: set it to a long random string. Left blank, a new token is generated on every start.
   - `AOH_WEBHOOK_TOKEN`: set it only if you want `POST /hooks/{name}` enabled.
   - Leave `ANTHROPIC_API_KEY` and `CLAUDE_CODE_OAUTH_TOKEN` unset. The harness refuses to start with an API key.
2. **Two folders the container writes to**, `data/` (the database) and `workspace/` (the agent's files and memory).
   On Docker Desktop they just work. On a Linux host the container runs as uid 1000, so:
   ```bash
   mkdir -p data && sudo chown -R 1000:1000 data workspace
   ```

## A. Your own machine (Docker Desktop)

```powershell
docker compose up -d --build        # builds the image, starts it, restarts it after crashes and reboots
docker compose ps                   # STATUS should say "healthy" after about 20 seconds
docker compose logs -f aoh          # the dashboard URL, the engine and the policy summary
```

Open `http://127.0.0.1:8787/?token=<AOH_WEB_TOKEN>`. In Docker Desktop's settings, enable *Start Docker Desktop when
you sign in*, and the container comes back by itself after a reboot (`restart: unless-stopped`).

Your laptop is asleep or off some of the time, so for a harness that is really always on, use B, C or D.

## B. Oracle Cloud Always Free VM

Oracle's *Always Free* tier includes a small VM (an Ampere A1 or AMD micro instance) that costs $0 indefinitely.
**The sign-up asks for a credit card for identity verification.** The Always Free resources themselves are not billed,
but check that the instance you create is labelled "Always Free eligible".

1. Create an Ubuntu instance, add your SSH key, and note its public IP. You do **not** need to open any port.
2. SSH in and install Docker:
   ```bash
   sudo apt update && sudo apt install -y docker.io docker-compose-v2 git
   sudo usermod -aG docker $USER && newgrp docker
   ```
3. Clone and configure:
   ```bash
   git clone https://github.com/pratham-rajesh/Always-on-harness.git && cd Always-on-harness
   cp .env.example .env && nano .env
   mkdir -p data && sudo chown -R 1000:1000 data workspace
   docker compose up -d --build
   ```
4. Check it: `docker compose ps` shows `healthy`, and your bot answers on Telegram.

The dashboard is bound to the VM's `127.0.0.1` only. To see it from your laptop, tunnel over SSH:
`ssh -L 8787:127.0.0.1:8787 ubuntu@<ip>`, then open `http://127.0.0.1:8787/?token=...` locally.

## C. Google Cloud `e2-micro`

The same steps as B on an `e2-micro` instance. It is free only in certain US regions (`us-west1`, `us-central1`,
`us-east1`) and within the monthly allowance, and it also needs a card on file. Check the current free-tier terms
before you create it.

## D. Any spare machine (a desktop, a Raspberry Pi)

Install Docker and follow B from step 3. Nothing else is different.

## Without Docker: a systemd unit

On a Linux machine with Python 3.11+:

```bash
git clone https://github.com/pratham-rajesh/Always-on-harness.git /opt/aoh && cd /opt/aoh
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env && nano .env
```

`/etc/systemd/system/aoh.service`:

```ini
[Unit]
Description=Always-on harness
After=network-online.target
Wants=network-online.target

[Service]
WorkingDirectory=/opt/aoh
ExecStart=/opt/aoh/.venv/bin/python -m aoh run
Restart=always
RestartSec=5
User=aoh

[Install]
WantedBy=multi-user.target
```

```bash
sudo useradd --system --home /opt/aoh aoh && sudo chown -R aoh /opt/aoh
sudo systemctl enable --now aoh && journalctl -u aoh -f
```

## Reaching the dashboard remotely (optional)

Telegram already gives you the phone. For the browser dashboard, the safe options are an SSH tunnel (above) or
[Tailscale](https://tailscale.com) (free personal plan) with `tailscale serve 8787`. Do not publish port 8787 to the
public internet. If you must, keep the token long and put a TLS proxy in front of it.

Webhooks are the one thing that may need to be reachable from outside (a GitHub push, an IFTTT applet). Give
`AOH_WEBHOOK_TOKEN` a long random value, and expose only `/hooks/` through your proxy or tunnel.

## Day-to-day

| Task | Command |
|---|---|
| See what it is doing | `docker compose exec aoh python -m aoh ctl watch` |
| Talk to it from a shell | `docker compose exec aoh python -m aoh ctl say "remind me in 1 minute to stretch"` |
| Try one prompt without the inbox | `docker compose exec aoh python -m aoh once "hello"` |
| Check the environment | `docker compose exec aoh python -m aoh doctor` |
| Update | `git pull && docker compose up -d --build` |
| Stop | `docker compose down` (data and workspace stay on disk) |

## Backups

Everything worth keeping is in two places:

```bash
# a consistent copy of the database, safe while the harness is running
docker compose exec aoh python -c "import sqlite3; s=sqlite3.connect('data/aoh.db'); d=sqlite3.connect('data/backup.db'); s.backup(d)"
cp data/backup.db ~/backups/aoh-$(date +%F).db
cp -r workspace/memory ~/backups/memory-$(date +%F)
```

## The "always on" proof

1. Set a timer: `docker compose exec aoh python -m aoh ctl say "remind me in 3 minutes to stretch"`.
2. Immediately run `docker compose restart`.
3. Wait. The reminder still arrives: the timer is a row in `data/aoh.db`, and the scheduler picks it up after the
   restart. A timer that came due while the container was down fires once, late, rather than being lost.

## Troubleshooting

- **`docker compose ps` says `unhealthy`**: `docker compose logs aoh`. The healthcheck calls `/healthz`, which fails
  when the worker has not ticked in 15 seconds or the process is stuck.
- **`permission denied` writing `data/aoh.db`**: on Linux, run the `chown` from "What you need first".
- **Nothing arrives on Telegram**: `TELEGRAM_ALLOWED_CHAT_ID` must be your chat id, not your username. Messages from
  other chats are ignored, and their ids are logged.
- **The container exits immediately with a message about `ANTHROPIC_API_KEY`**: that is the $0 guard. Unset the
  variable in your shell and in `.env`.
