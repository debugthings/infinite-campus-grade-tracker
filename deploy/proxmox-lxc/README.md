# Proxmox Debian LXC Deployment (Hosted Mode)

This guide deploys Infinite Campus Grade Tracker as a hosted service inside an unprivileged **Debian 12/13 LXC** on Proxmox, with:

- **SQLite backing store** (`/var/lib/grade-tracker/data/tracker.db`)
- **OpenBao secrets manager** for Infinite Campus auto-login (AppRole or Token auth)
- **Auto-refresh scheduler** with time-of-day jitter, school-year start/stop range, and holiday blackouts
- **Systemd services** (`grade-tracker-web` + `grade-tracker-scheduler`)

## Recommended LXC Specs

- Template: Debian 12 (Bookworm) or Debian 13 (Trixie)
- Unprivileged container: **Yes**
- CPU: 2 cores
- RAM: 2 GB (Chromium headless needs ~500MB–1GB when refreshing expired sessions)
- Disk: 8 GB

## 1. Install inside the LXC

```bash
git clone -b feat/hosted-lxc <YOUR-REPO-URL> /tmp/grade-tracker
cd /tmp/grade-tracker
bash deploy/proxmox-lxc/install.sh
```

## 2. Store Credentials in OpenBao

Create a KV v2 secret at `secret/grade-tracker/ic` (or your chosen `BAO_KV_MOUNT` / `BAO_SECRET_PATH`):

```json
{
  "ic_username": "parent-username",
  "ic_password": "parent-password",
  "ic_portal_url": "https://YOUR-DISTRICT.infinitecampus.org/campus/portal/parents/INDEX.jsp"
}
```

## 3. Configure `/etc/grade-tracker/env` and `/etc/grade-tracker/config.json`

Edit `/etc/grade-tracker/env` with your `BAO_ADDR` and either `BAO_ROLE_ID` + `BAO_SECRET_ID` (AppRole) or `BAO_TOKEN`.

Open the web app’s **Settings** page to set refresh times, weekdays, the school-year range, and holidays. Those values are stored in `/etc/grade-tracker/config.json` under `scheduler`. The refresh service picks up a save within about 20 seconds.

## 4. Start & Verify

```bash
systemctl start grade-tracker-web grade-tracker-scheduler
systemctl status grade-tracker-web grade-tracker-scheduler
curl http://127.0.0.1:5055/api/health
curl http://127.0.0.1:5055/api/scheduler/status
```

To trigger a one-shot test fetch manually:

```bash
sudo -u gradetracker bash -c 'set -a; source /etc/grade-tracker/env; set +a; /opt/grade-tracker/.venv/bin/python /opt/grade-tracker/scheduler.py --once --force'
```

## 5. Reverse Proxy

Put your LAN reverse proxy (Caddy, Traefik, Nginx, etc.) in front of port `5055` for TLS and authentication.
