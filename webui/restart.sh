#!/bin/bash
# Restart the iDraw web UI.
# If it is installed as a service (install-autostart.sh), restart the service;
# otherwise start it by hand (tracked by a PID file, so this script never matches itself).
cd "$(dirname "$0")"
if systemctl --user is-enabled idraw-webui.service >/dev/null 2>&1; then
  systemctl --user restart idraw-webui.service
  echo "restarted service idraw-webui"
  exit 0
fi
if [ -f server.pid ] && kill -0 "$(cat server.pid)" 2>/dev/null; then
  kill "$(cat server.pid)"; sleep 1
fi
pkill -f "^$HOME/idraw/venv/bin/python $HOME/idraw/webui/app.py" 2>/dev/null
setsid nohup "$HOME/idraw/venv/bin/python" "$HOME/idraw/webui/app.py" > server.log 2>&1 < /dev/null &
echo $! > server.pid
echo "started pid $(cat server.pid)"
