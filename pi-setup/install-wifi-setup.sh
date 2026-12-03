#!/bin/bash
# Make the plotter easy to use for anyone, mostly around Wi-Fi.
#   sudo bash ~/idraw/pi-setup/install-wifi-setup.sh
#
#  1. The web UI may change Wi-Fi (polkit rule for the UI's user).
#  2. With no known Wi-Fi the Pi opens its own Wi-Fi "idraw-setup" (WPA2) and
#     every web address leads to the Wi-Fi page (captive portal).
#  3. Hostname "idraw" -> http://idraw.local ; port 80 -> 8000 (no ":8000" needed).
#  4. Removes the unused Bluetooth-PAN network profiles.
# Safe to run again; the hotspot password is kept once generated.
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "sudo で実行してください: sudo bash $0"; exit 1; }

USER_NAME=${SUDO_USER:-jimay}
HOME_DIR=$(getent passwd "$USER_NAME" | cut -d: -f6)
SETUP_DIR="$HOME_DIR/idraw/pi-setup"
NEW_HOST=${IDRAW_HOSTNAME:-idraw}

echo "== packages (iw, nftables, dnsmasq-base)"
apt-get install -y -q iw nftables dnsmasq-base >/dev/null

echo "== allow the web UI ($USER_NAME) to manage networks"
install -d -m 755 /etc/polkit-1/rules.d
cat > /etc/polkit-1/rules.d/50-idraw-network.rules <<EOF
// iDraw web UI: let $USER_NAME change Wi-Fi without a password prompt
polkit.addRule(function(action, subject) {
  if (action.id.indexOf("org.freedesktop.NetworkManager.") == 0 && subject.user == "$USER_NAME") {
    return polkit.Result.YES;
  }
});
EOF

echo "== setup hotspot"
install -d -m 755 /etc/idraw
if [ ! -s /etc/idraw/hotspot.conf ]; then
  PSK=$(tr -dc 'abcdefghjkmnpqrstuvwxyz23456789' </dev/urandom | head -c 8 || true)
  printf 'ssid=idraw-setup\npsk=%s\n' "$PSK" > /etc/idraw/hotspot.conf
fi
chmod 644 /etc/idraw/hotspot.conf      # the web UI shows it so it can be printed on a label

# On the hotspot, answer every DNS name with the Pi -> phones/PCs pop up the setup page
install -d -m 755 /etc/NetworkManager/dnsmasq-shared.d
cat > /etc/NetworkManager/dnsmasq-shared.d/idraw-captive.conf <<'EOF'
address=/#/10.42.0.1
EOF

cat > /etc/systemd/system/idraw-wifi-fallback.service <<EOF
[Unit]
Description=iDraw: open the setup Wi-Fi when there is no network
After=NetworkManager.service
Wants=NetworkManager.service

[Service]
ExecStart=/usr/bin/python3 $SETUP_DIR/wifi_fallback.py
Restart=always
RestartSec=10
RuntimeDirectory=idraw
RuntimeDirectoryMode=0755

[Install]
WantedBy=multi-user.target
EOF

echo "== port 80 -> 8000"
cat > /etc/idraw/port80.nft <<'EOF'
table ip idraw_web {
  chain pre {
    type nat hook prerouting priority dstnat; policy accept;
    tcp dport 80 redirect to :8000
  }
  chain out {
    type nat hook output priority -100; policy accept;
    ip daddr 127.0.0.0/8 tcp dport 80 redirect to :8000
  }
}
EOF
cat > /etc/systemd/system/idraw-port80.service <<'EOF'
[Unit]
Description=iDraw: web UI also on port 80
After=network-pre.target

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStartPre=-/usr/sbin/nft delete table ip idraw_web
ExecStart=/usr/sbin/nft -f /etc/idraw/port80.nft
ExecStop=/usr/sbin/nft delete table ip idraw_web

[Install]
WantedBy=multi-user.target
EOF

echo "== hostname -> $NEW_HOST"
OLD_HOST=$(hostname)
if [ "$OLD_HOST" != "$NEW_HOST" ]; then
  # cloud-init (Raspberry Pi Imager) re-applies the hostname from user-data at every boot
  if [ -f /boot/firmware/user-data ] && grep -q '^hostname:' /boot/firmware/user-data; then
    cp -n /boot/firmware/user-data /boot/firmware/user-data.before-idraw
    sed -i "s/^hostname:.*/hostname: \"$NEW_HOST\"/" /boot/firmware/user-data
  fi
  sed -i "s/^127\.0\.1\.1.*/127.0.1.1 $NEW_HOST $NEW_HOST/" /etc/hosts
  hostnamectl set-hostname "$NEW_HOST"
  systemctl restart avahi-daemon || true
fi

echo "== remove unused Bluetooth network profiles"
nmcli con delete bt-pan-nap 2>/dev/null || true
nmcli con delete bt-pan-bridge 2>/dev/null || true

systemctl daemon-reload
systemctl enable --now idraw-port80.service
systemctl enable idraw-wifi-fallback.service
systemctl restart idraw-wifi-fallback.service

. /etc/idraw/hotspot.conf
cat <<EOF

完了しました。
  コントロール画面:  http://$NEW_HOST.local   （または http://<ラズパイのIP>）
  Wi-Fi設定:         http://$NEW_HOST.local/wifi
  つながるWi-Fiがないとき、約2分でラズパイが次のWi-Fiを出します:
    名前: $ssid   パスワード: $psk   →  http://10.42.0.1
EOF
