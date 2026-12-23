#!/usr/bin/env bash
set -euo pipefail

mkdir -p /app/logs /app/auth /app/data /app/artifacts
touch /app/logs/cron.log /app/logs/automation.log /app/logs/runs.jsonl

PYTHON_BIN="$(command -v python3 || command -v python)"
echo "Using Python: ${PYTHON_BIN}"

# Bind VNC, noVNC, and FastAPI strictly to localhost (safe with network_mode: host)
Xvfb :99 -screen 0 1440x1000x24 >/app/logs/xvfb.log 2>&1 &
fluxbox >/app/logs/fluxbox.log 2>&1 &
x11vnc -display :99 -forever -shared -nopw -listen 127.0.0.1 -rfbport 5900 >/app/logs/x11vnc.log 2>&1 &
websockify --web=/usr/share/novnc/ 127.0.0.1:6080 127.0.0.1:5900 >/app/logs/novnc.log 2>&1 &

uvicorn dashboard.app:app --host 127.0.0.1 --port 8000 >/app/logs/dashboard.log 2>&1 &

# Reconcile any updater days missed while laptop or container was off
cd /app && "${PYTHON_BIN}" /app/main.py reconcile >> /app/logs/cron.log 2>&1 || true

cat > /etc/cron.d/naukri-bot <<CRON
SHELL=/bin/bash
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
TZ=Asia/Kolkata
DISPLAY=:99
PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

0 9 * * * cd /app && ${PYTHON_BIN} /app/main.py morning >> /app/logs/cron.log 2>&1
0 9 * * * cd /app && ${PYTHON_BIN} /app/main.py scrape >> /app/logs/cron.log 2>&1
0 21 * * * cd /app && ${PYTHON_BIN} /app/main.py evening >> /app/logs/cron.log 2>&1
0 0 * * * cd /app && ${PYTHON_BIN} /app/main.py apply >> /app/logs/cron.log 2>&1
CRON
chmod 0644 /etc/cron.d/naukri-bot
crontab /etc/cron.d/naukri-bot

echo "Dashboard: http://127.0.0.1:8000"
echo "Manual browser (noVNC): http://127.0.0.1:6080/vnc.html"
echo "Cron: 09:00 updater + scraper | 21:00 fallback updater | 00:00 applier (Asia/Kolkata)"
cron -f
