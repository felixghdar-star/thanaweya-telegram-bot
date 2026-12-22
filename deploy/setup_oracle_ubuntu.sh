#!/usr/bin/env bash
# Run as the 'ubuntu' user on Oracle Cloud Ubuntu 24.04 (or 22.04).
# Usage: bash setup_oracle_ubuntu.sh
set -euo pipefail

APP_DIR=/opt/thanaweya-bot
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

echo "==> 1/7 System update + timezone Africa/Cairo"
sudo apt-get update -y
sudo DEBIAN_FRONTEND=noninteractive apt-get upgrade -y
sudo timedatectl set-timezone Africa/Cairo
timedatectl show -p Timezone --value

echo "==> 2/7 Python 3.12 + venv + build deps for lxml"
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y \
    python3 python3-venv python3-pip python3-dev build-essential \
    libxml2-dev libxslt1-dev zlib1g-dev curl ca-certificates

PY=python3
if ! "$PY" -c 'import sys; sys.exit(0 if sys.version_info[:2] == (3, 12) else 1)'; then
    echo "Python 3.12 not found; adding deadsnakes PPA..."
    sudo DEBIAN_FRONTEND=noninteractive apt-get install -y software-properties-common
    sudo add-apt-repository -y ppa:deadsnakes/ppa
    sudo apt-get update -y
    sudo DEBIAN_FRONTEND=noninteractive apt-get install -y python3.12 python3.12-venv python3.12-dev
    PY=python3.12
fi
"$PY" --version

echo "==> 3/7 Directories + ownership"
sudo mkdir -p "$APP_DIR/data/downloads"
sudo chown -R ubuntu:ubuntu "$APP_DIR"

echo "==> 4/7 Virtualenv + requirements (incl. lxml)"
if [ ! -d "$APP_DIR/.venv" ]; then
    "$PY" -m venv "$APP_DIR/.venv"
fi
"$APP_DIR/.venv/bin/python" -m pip install --upgrade pip
"$APP_DIR/.venv/bin/pip" install -r "$APP_DIR/requirements.txt"
"$APP_DIR/.venv/bin/python" -c "import requests, feedparser, bs4, lxml; print('imports OK:', lxml.__version__)"

echo "==> 5/7 Create $APP_DIR/.env with chmod 600"
if [ ! -f "$APP_DIR/.env" ]; then
    read -r -s -p 'BOT_TOKEN (hidden input): ' BOT_TOKEN
    echo
    if [ -z "${BOT_TOKEN}" ]; then
        echo "ERROR: BOT_TOKEN is empty" >&2
        exit 1
    fi
    umask 077
    cat > "$APP_DIR/.env" <<EOF
BOT_TOKEN=${BOT_TOKEN}
CHAT_ID=9262295366
STORAGE_CHAT_ID=-1005616696724
STORAGE_MIRROR=true
POLL_SECONDS=300
REQUEST_DELAY=2
USER_AGENT=ThanaweyaBot/1.0
EOF
    chmod 600 "$APP_DIR/.env"
    unset BOT_TOKEN
    echo "Created .env (chmod 600)"
else
    echo ".env already exists; leaving untouched. Permissions:"
    stat -c '%a %n' "$APP_DIR/.env"
fi

echo "==> 6/7 Install systemd unit + light cache cleanup timer"
sudo cp "$SCRIPT_DIR/thanaweya-bot.service" /etc/systemd/system/thanaweya-bot.service
sudo cp "$SCRIPT_DIR/thanaweya-bot-cleanup.service" /etc/systemd/system/thanaweya-bot-cleanup.service
sudo cp "$SCRIPT_DIR/thanaweya-bot-cleanup.timer" /etc/systemd/system/thanaweya-bot-cleanup.timer
sudo cp "$SCRIPT_DIR/logrotate-thanaweya" /etc/logrotate.d/thanaweya-bot
sudo chmod 644 /etc/systemd/system/thanaweya-bot*.service /etc/systemd/system/thanaweya-bot-cleanup.timer
sudo chmod 644 /etc/logrotate.d/thanaweya-bot
sudo systemctl daemon-reload
sudo systemctl enable --now thanaweya-bot.service
sudo systemctl enable --now thanaweya-bot-cleanup.timer

echo "==> 7/7 Status"
sudo systemctl status thanaweya-bot.service --no-pager
echo "DONE. Follow logs with: journalctl -u thanaweya-bot -f"
