#!/usr/bin/env python3
"""Open the setup Wi-Fi "idraw-setup" when the Pi has no network.

Runs as root (systemd: idraw-wifi-fallback.service). Every few seconds:
  * Wi-Fi (or Ethernet) connected      -> nothing to do
  * offline for GRACE seconds          -> scan, save the list, start the hotspot
  * hotspot up for RETRY_AFTER seconds and nobody connected to it
                                       -> stop it so NetworkManager retries the
                                          known networks (e.g. the router came back
                                          after a power cut), then repeat.
The web UI (/wifi) connects to a new network; if that fails it brings the
hotspot back itself, and this loop does it too at the latest after GRACE.
"""
import json
import os
import subprocess
import time
from pathlib import Path

IFACE = "wlan0"
CON = "idraw-setup"
CONF = Path("/etc/idraw/hotspot.conf")
RUN = Path("/run/idraw")
FLAG = RUN / "hotspot"
SCAN = RUN / "scan.json"
GRACE = 100            # s offline before the hotspot starts (boot + router reboot take a while)
RETRY_AFTER = 300      # s of empty hotspot before trying the known networks again
TICK = 5


def log(msg):
    print(msg, flush=True)


def nm(*args, timeout=40):
    return subprocess.run(["nmcli", *args], capture_output=True, text=True, timeout=timeout)


def conf():
    c = {"ssid": CON, "psk": ""}
    for line in CONF.read_text(encoding="utf-8").splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            c[k.strip()] = v.strip()
    return c


def ensure_profile():
    c = conf()
    settings = ["connection.autoconnect", "no", "802-11-wireless.ssid", c["ssid"],
                "802-11-wireless.mode", "ap", "802-11-wireless.band", "bg", "802-11-wireless.channel", "6",
                "ipv4.method", "shared", "ipv4.addresses", "10.42.0.1/24", "ipv6.method", "disabled",
                "wifi-sec.key-mgmt", "wpa-psk", "wifi-sec.psk", c["psk"],
                "wifi-sec.proto", "rsn", "wifi-sec.pairwise", "ccmp", "wifi-sec.group", "ccmp"]
    uuids = [l.rsplit(":", 1)[1] for l in nm("-t", "-f", "NAME,UUID", "con", "show").stdout.splitlines()
             if l.rsplit(":", 1)[0] == CON]
    for extra in uuids[1:]:                       # older versions created a duplicate on every restart
        nm("con", "delete", "uuid", extra)
    if uuids:
        nm("con", "modify", "uuid", uuids[0], *settings)
    else:
        r = nm("con", "add", "type", "wifi", "ifname", IFACE, "con-name", CON, *settings)
        log(f"created hotspot profile: {r.returncode} {r.stderr.strip()}")


def dev_state():
    """{device: (state, connection)}"""
    out = {}
    for line in nm("-t", "-f", "DEVICE,TYPE,STATE,CONNECTION", "dev").stdout.splitlines():
        p = line.replace("\\:", "\x00").split(":")
        if len(p) >= 4:
            out[p[0]] = (p[1], p[2], p[3].replace("\x00", ":"))
    return out


def stations():
    r = subprocess.run(["iw", "dev", IFACE, "station", "dump"], capture_output=True, text=True)
    return r.stdout.count("Station ")


def save_scan():
    nm("dev", "wifi", "rescan", "ifname", IFACE)
    time.sleep(6)
    rows = []
    for line in nm("-t", "-f", "SSID,SIGNAL,SECURITY,IN-USE", "dev", "wifi", "list", "ifname", IFACE).stdout.splitlines():
        p = line.replace("\\:", "\x00").split(":")
        rows.append([x.replace("\x00", ":") for x in p])
    tmp = SCAN.with_suffix(".tmp")
    tmp.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, SCAN)
    log(f"saved scan ({len(rows)} networks)")


def main():
    RUN.mkdir(parents=True, exist_ok=True)
    ensure_profile()
    offline_since = time.monotonic()
    hotspot_since = None
    while True:
        try:
            st = dev_state()
            wl = st.get(IFACE, ("", "", ""))
            hotspot = wl[2] == CON and wl[1].startswith("connected")
            online = (wl[1] == "connected" and wl[2] != CON) or any(
                t == "ethernet" and s == "connected" for t, s, _ in st.values())
            now = time.monotonic()
            if hotspot:
                FLAG.touch()
                hotspot_since = hotspot_since or now
                if stations():
                    hotspot_since = now                    # someone is setting it up: keep it
                elif now - hotspot_since > RETRY_AFTER:
                    log("hotspot idle, retrying known networks")
                    nm("con", "down", CON)
                    hotspot_since = None
                    offline_since = now
            else:
                FLAG.unlink(missing_ok=True)
                hotspot_since = None
                if online:
                    offline_since = None
                else:
                    offline_since = offline_since or now
                    if now - offline_since > GRACE:
                        log("offline, starting setup hotspot")
                        try:
                            save_scan()
                        except Exception as e:
                            log(f"scan failed: {e}")
                        r = nm("con", "up", CON)
                        log(f"hotspot up: {r.returncode} {(r.stderr or r.stdout).strip()}")
                        offline_since = now                # if it failed, try again after GRACE
        except Exception as e:
            log(f"error: {e}")
        time.sleep(TICK)


if __name__ == "__main__":
    main()
