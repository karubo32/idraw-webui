#!/bin/bash
# Start the iDraw web UI automatically (also after a power cut). No sudo needed:
# it runs as a systemd *user* service, which starts when the Pi logs in (desktop autologin).
set -e
mkdir -p ~/.config/systemd/user
cp "$(dirname "$0")/idraw-webui.service" ~/.config/systemd/user/idraw-webui.service

# stop a copy started by hand with restart.sh, if any
if [ -f ~/idraw/webui/server.pid ] && kill -0 "$(cat ~/idraw/webui/server.pid)" 2>/dev/null; then
  kill "$(cat ~/idraw/webui/server.pid)"; sleep 1
fi
rm -f ~/idraw/webui/server.pid

systemctl --user daemon-reload
systemctl --user enable --now idraw-webui.service
# Keep the user services running even without a login session, if allowed (may need a password; optional).
loginctl enable-linger "$USER" 2>/dev/null || echo "(linger not enabled; the UI starts when the desktop logs in)"
sleep 3
systemctl --user --no-pager status idraw-webui.service | head -5
