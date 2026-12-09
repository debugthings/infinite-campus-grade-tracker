#!/usr/bin/env bash
set -euo pipefail

# Proxmox Debian 12/13 LXC installer for Infinite Campus Grade Tracker (Hosted Mode)
# Run as root inside the Debian LXC container.

APP_USER="gradetracker"
APP_DIR="/opt/grade-tracker"
DATA_DIR="/var/lib/grade-tracker"
CONF_DIR="/etc/grade-tracker"
REPO_SRC="${1:-$(pwd)}"

echo "[1/6] Installing system packages..."
apt-get update
apt-get install -y --no-install-recommends \
  python3 python3-venv python3-pip git sqlite3 ca-certificates curl tzdata

echo "[2/6] Creating service user and directories..."
if ! id -u "${APP_USER}" >/dev/null 2>&1; then
  useradd --system --create-home --home-dir "${DATA_DIR}" --shell /usr/sbin/nologin "${APP_USER}"
fi
mkdir -p "${APP_DIR}" "${DATA_DIR}/data" "${DATA_DIR}/output" "${CONF_DIR}"

echo "[3/6] Syncing application code to ${APP_DIR}..."
if [ "${REPO_SRC}" != "${APP_DIR}" ]; then
  cp -a "${REPO_SRC}/." "${APP_DIR}/"
fi
rm -rf "${APP_DIR}/.venv" "${APP_DIR}/data" "${APP_DIR}/output" "${APP_DIR}/browser_profile" "${APP_DIR}/config.json"

echo "[4/6] Setting up Python virtualenv & Playwright Chromium..."
python3 -m venv "${APP_DIR}/.venv"
"${APP_DIR}/.venv/bin/pip" install --upgrade pip
"${APP_DIR}/.venv/bin/pip" install -r "${APP_DIR}/requirements.txt"
"${APP_DIR}/.venv/bin/playwright" install --with-deps chromium

echo "[5/6] Installing default config & environment files..."
if [ ! -f "${CONF_DIR}/env" ]; then
  cp "${APP_DIR}/deploy/proxmox-lxc/grade-tracker.env.example" "${CONF_DIR}/env"
  chmod 640 "${CONF_DIR}/env"
fi
if [ ! -f "${CONF_DIR}/config.json" ]; then
  cp "${APP_DIR}/deploy/proxmox-lxc/config.hosted.example.json" "${CONF_DIR}/config.json"
  chmod 640 "${CONF_DIR}/config.json"
fi

chown -R "${APP_USER}:${APP_USER}" "${APP_DIR}" "${DATA_DIR}" "${CONF_DIR}"

echo "[6/6] Installing systemd units..."
cp "${APP_DIR}/deploy/proxmox-lxc/grade-tracker-web.service" /etc/systemd/system/
cp "${APP_DIR}/deploy/proxmox-lxc/grade-tracker-scheduler.service" /etc/systemd/system/
systemctl daemon-reload
systemctl enable grade-tracker-web.service grade-tracker-scheduler.service

echo ""
echo "Installation complete!"
echo "Next steps:"
echo "  1. Edit ${CONF_DIR}/env with your OpenBao connection (BAO_ADDR + AppRole or Token)."
echo "  2. Edit ${CONF_DIR}/config.json with your Infinite Campus portal URL, school year dates, and holidays."
echo "  3. Start services: systemctl start grade-tracker-web grade-tracker-scheduler"
echo "  4. Check status:   curl http://127.0.0.1:5055/api/health"
