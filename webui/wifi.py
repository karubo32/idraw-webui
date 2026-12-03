"""Wi-Fi settings for the web UI (NetworkManager via nmcli).

The Pi joins a normal Wi-Fi network. When it cannot reach any known network,
pi-setup/wifi_fallback.py (a root service) opens its own access point
"idraw-setup" at 10.42.0.1 so someone can pick a new network from this page.

nmcli needs the polkit rule installed by pi-setup/install-wifi-setup.sh,
otherwise every call asks for a password and fails.
"""
import json
import os
import re
import socket
import subprocess
import threading
import time
from pathlib import Path

from flask import Blueprint, abort, jsonify, redirect, request

IFACE = "wlan0"
HOTSPOT_CON = "idraw-setup"
HOTSPOT_IP = "10.42.0.1"
HOTSPOT_CONF = Path("/etc/idraw/hotspot.conf")       # ssid=... / psk=... (written by the installer)
RUN_DIR = Path("/run/idraw")                         # flag + scan cache written by wifi_fallback.py
HOTSPOT_FLAG = RUN_DIR / "hotspot"
SCAN_CACHE = RUN_DIR / "scan.json"
AVAILABLE = os.name != "nt"

bp = Blueprint("wifi", __name__)
_log = print                                          # replaced by app.py
attempt = {"ssid": None, "state": None, "message": "", "at": 0}
_lock = threading.Lock()


def init(log_fn):
    global _log
    _log = log_fn


# ------------------------------------------------------------ nmcli helpers
def nm(*args, timeout=20, check=True):
    r = subprocess.run(["nmcli", *args], capture_output=True, text=True, timeout=timeout)
    if check and r.returncode != 0:
        msg = (r.stderr or r.stdout).strip()
        if "Not authorized" in msg or "Insufficient privileges" in msg:
            msg = "権限がありません（pi-setup/install-wifi-setup.sh を sudo で実行してください）"
        raise RuntimeError(msg)
    return r.stdout


def split_terse(line):
    """nmcli -t escapes ':' as '\\:' inside fields."""
    out, cur, esc = [], "", False
    for ch in line:
        if esc:
            cur += ch
            esc = False
        elif ch == "\\":
            esc = True
        elif ch == ":":
            out.append(cur)
            cur = ""
        else:
            cur += ch
    out.append(cur)
    return out


def rows(*args, **kw):
    return [split_terse(l) for l in nm("-t", *args, **kw).splitlines() if l.strip()]


def hotspot_conf():
    conf = {"ssid": HOTSPOT_CON, "psk": None}
    try:
        for line in HOTSPOT_CONF.read_text(encoding="utf-8").splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                conf[k.strip()] = v.strip()
    except OSError:
        pass
    return conf


def hotspot_active():
    if HOTSPOT_FLAG.exists():
        return True
    try:
        return any(r[0] == HOTSPOT_CON for r in rows("-f", "NAME,DEVICE", "con", "show", "--active"))
    except Exception:
        return False


def ip_addrs():
    out = {}
    try:
        for r in rows("-f", "DEVICE", "dev"):
            dev = r[0]
            if dev in ("lo",) or dev.startswith("p2p"):
                continue
            for line in nm("-t", "-f", "IP4.ADDRESS", "dev", "show", dev, check=False).splitlines():
                if ":" in line and line.split(":", 1)[1]:
                    out.setdefault(dev, []).append(line.split(":", 1)[1].split("/")[0])
    except Exception:
        pass
    return out


def wifi_profiles():
    """Saved Wi-Fi networks (excluding the setup hotspot)."""
    out = []
    for name, typ, auto, dev in rows("-f", "NAME,TYPE,AUTOCONNECT,DEVICE", "con", "show"):
        if typ != "802-11-wireless" or name == HOTSPOT_CON:
            continue
        ssid = nm("-g", "802-11-wireless.ssid", "con", "show", name, check=False).strip() or name
        out.append({"name": name, "ssid": ssid, "autoconnect": auto == "yes", "active": bool(dev)})
    return out


def current():
    dev = {}
    for line in nm("-t", "-f", "GENERAL.STATE,GENERAL.CONNECTION", "dev", "show", IFACE,
                   check=False).splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            dev[k] = v
    con = dev.get("GENERAL.CONNECTION", "")
    connected = dev.get("GENERAL.STATE", "").startswith("100")
    if con == HOTSPOT_CON:
        mode = "hotspot"
    elif connected:
        mode = "client"
    elif dev.get("GENERAL.STATE", "").startswith(("40", "50", "60", "70", "80", "90")):
        mode = "connecting"
    else:
        mode = "none"
    ssid = None
    if mode in ("client", "connecting") and con:
        ssid = nm("-g", "802-11-wireless.ssid", "con", "show", con, check=False).strip() or con
    return mode, ssid


# ------------------------------------------------------------ captive portal
@bp.before_app_request
def captive_portal():
    """On the setup hotspot every web address leads here (phones then pop up the page)."""
    if not AVAILABLE or request.path.startswith(("/api/", "/static/", "/files/")):
        return None
    host = (request.host or "").split(":")[0].lower()
    mine = {HOTSPOT_IP, "localhost", "127.0.0.1", socket.gethostname().lower(),
            socket.gethostname().lower() + ".local", "idraw", "idraw.local"}
    if host in mine or re.fullmatch(r"[\d.]+", host):
        return None
    if HOTSPOT_FLAG.exists():
        return redirect(f"http://{HOTSPOT_IP}/wifi", 302)
    return None


# ------------------------------------------------------------ routes
@bp.get("/api/wifi")
def wifi_status():
    hn = socket.gethostname()
    if not AVAILABLE:
        return jsonify(available=False, hostname=hn)
    try:
        mode, ssid = current()
        profiles = wifi_profiles()
        err = None
    except Exception as e:
        mode, ssid, profiles, err = "unknown", None, [], str(e)
    conf = hotspot_conf()
    return jsonify(available=True, hostname=hn, mode=mode, ssid=ssid, addresses=ip_addrs(),
                   profiles=profiles, attempt=attempt, error=err,
                   hotspot={"ssid": conf["ssid"], "psk": conf["psk"], "ip": HOTSPOT_IP,
                            "installed": conf["psk"] is not None})


@bp.get("/api/wifi/scan")
def wifi_scan():
    if not AVAILABLE:
        return jsonify(networks=[], note="このパソコンでは使えません")
    nets, note = {}, ""
    try:
        r = rows("-f", "SSID,SIGNAL,SECURITY,IN-USE", "dev", "wifi", "list", "ifname", IFACE,
                 "--rescan", "yes", timeout=30)
    except Exception as e:
        r, note = [], str(e)
    if not r and SCAN_CACHE.exists():            # in hotspot mode the radio may not scan
        try:
            r = json.loads(SCAN_CACHE.read_text(encoding="utf-8"))
            note = "設定用Wi-Fiを出す前に調べた一覧です"
        except Exception:
            pass
    known = {p["ssid"] for p in wifi_profiles()}
    hs = hotspot_conf()["ssid"]
    for ssid, signal, sec, inuse in (x[:4] for x in r if len(x) >= 4):
        if not ssid or ssid == hs:
            continue
        s = int(signal or 0)
        if ssid not in nets or s > nets[ssid]["signal"]:
            nets[ssid] = {"ssid": ssid, "signal": s, "security": sec, "secure": bool(sec.strip("- ")),
                          "known": ssid in known, "in_use": inuse.strip() == "*"}
    return jsonify(networks=sorted(nets.values(), key=lambda n: -n["signal"]), note=note)


def _connect_worker(ssid, password, security, hidden):
    was_hotspot = hotspot_active()
    try:
        existing = [p["name"] for p in wifi_profiles() if p["ssid"] == ssid]
        if existing and not password:
            name = existing[0]
        else:
            for n in existing:
                nm("con", "delete", n, check=False)
            name = ssid
            args = ["con", "add", "type", "wifi", "ifname", IFACE, "con-name", name, "ssid", ssid,
                    "connection.autoconnect", "yes", "connection.autoconnect-priority", "10"]
            if hidden:
                args += ["802-11-wireless.hidden", "yes"]
            if password:
                kmgmt = "sae" if ("WPA3" in security and "WPA2" not in security) else "wpa-psk"
                args += ["wifi-sec.key-mgmt", kmgmt, "wifi-sec.psk", password]
            nm(*args)
        _log(f"Wi-Fi: 「{ssid}」につなぎます", "info")
        nm("-w", "45", "con", "up", name, "ifname", IFACE, timeout=60)
        attempt.update(state="ok", message="つながりました", at=time.time())
        _log(f"Wi-Fi: 「{ssid}」につながりました", "ok")
    except Exception as e:
        msg = str(e)
        if "Secrets were required" in msg or "802-1x" in msg or "psk" in msg.lower():
            msg = "パスワードが違うようです"
        attempt.update(state="failed", message=msg, at=time.time())
        _log(f"Wi-Fi: 「{ssid}」につなげませんでした — {msg}", "error")
        if was_hotspot:                                # give the setup network back right away
            nm("con", "up", HOTSPOT_CON, check=False, timeout=40)


@bp.post("/api/wifi/connect")
def wifi_connect():
    if not AVAILABLE:
        abort(400, "このパソコンでは使えません")
    b = request.get_json(force=True) or {}
    ssid = str(b.get("ssid", "")).strip()
    password = str(b.get("password", ""))
    if not ssid or len(ssid) > 32:
        abort(400, "ネットワーク名を確認してください")
    if password and not 8 <= len(password) <= 63:
        abort(400, "Wi-Fiのパスワードは8〜63文字です")
    if not _lock.acquire(blocking=False):
        abort(400, "いま接続中です。少し待ってください")
    attempt.update(ssid=ssid, state="connecting", message="接続中…", at=time.time())

    def run():
        try:
            time.sleep(1.5)            # let this response reach the browser before the radio switches
            _connect_worker(ssid, password, str(b.get("security", "")), bool(b.get("hidden")))
        finally:
            _lock.release()
    threading.Thread(target=run, daemon=True).start()
    return jsonify(ok=True, hotspot=hotspot_active())


@bp.post("/api/wifi/forget")
def wifi_forget():
    if not AVAILABLE:
        abort(400, "このパソコンでは使えません")
    name = str((request.get_json(force=True) or {}).get("name", ""))
    if not name or name == HOTSPOT_CON:
        abort(400, "このネットワークは消せません")
    if name not in {p["name"] for p in wifi_profiles()}:
        abort(400, "見つかりません")
    try:
        nm("con", "delete", name)
    except Exception as e:
        abort(400, str(e))
    _log(f"Wi-Fi: 保存していた「{name}」を消しました", "info")
    return jsonify(ok=True)
