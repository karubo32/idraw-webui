"""iDraw web control panel.

Runs on the Raspberry Pi (inside ~/idraw/venv) and is opened from a PC browser:
    http://<pi-ip>:8000/
"""
import collections
import json
import mimetypes
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import serial
from flask import Flask, Response, abort, jsonify, request, send_file, send_from_directory
from pyaxidraw import axidraw

import svg_fit                               # noqa: E402  (scale pages to the drawable area)

# The same UI also runs on the Windows PC (offline: convert + preview only).
# There, data lives in ../local/idraw next to this folder and the server only listens locally.
PC_MODE = os.name == "nt"
_default_base = (Path(__file__).resolve().parent.parent / "local" / "idraw") if PC_MODE else (Path.home() / "idraw")
BASE = Path(os.environ.get("IDRAW_BASE", str(_default_base)))
SRC = BASE / "src"
DIRS = {"svg": SRC / "svg", "path": SRC / "path_svg", "json": SRC / "json", "img": SRC / "img"}
EXTS = {"svg": (".svg",), "path": (".svg",), "json": (".json",),
        "img": (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif")}
WEB = Path(__file__).resolve().parent
SETTINGS_FILE = WEB / "settings.json"
AXIDRAW_PORT = "/dev/axidraw"
ARDUINO_PORT = "/dev/arduino"
PY = sys.executable

for d in DIRS.values():
    d.mkdir(parents=True, exist_ok=True)

DEFAULTS = {
    # Values taken from the original AxiDrawController.py.
    # Note from the original code: up/down are inverted on this machine.
    "pen_pos_up": 0,                  # servo inverted: 0 = lifted as high as it goes
    "pen_pos_down": 70,
    "pen_rate_raise": 50,
    "pen_rate_lower": 50,
    "speed_pendown": 25,
    "speed_penup": 25,
    "accel": 1,
    "model": 5,
    "reordering": 0,
    "arduino_baud": 115200,
    "roll_timeout": 60,
    # Paper feed per page: motor steps (the Uno moves 1000 steps/s) and direction (1 = reversed).
    "roll_steps": 82000,
    "roll_reverse": 0,
    # Scale every page to fill the drawable area, keeping fit_margin mm free on each side (1 = on).
    "fit_page": 1,
    "fit_margin": 10.0,
    # Start the last job by itself after power-on, once the plotter (and Arduino) answer (1 = on).
    "auto_run": 0,
    # Distance from the machine's home corner to the paper's corner (mm).
    "paper_offset_x": 0.0,
    "paper_offset_y": 25.0,
    # Safety limit: how far the head may go from the origin (paper corner), in mm.
    # pyaxidraw refuses to move past it (pen-up moves included). Measure it with the
    # "今の位置を描ける範囲の端にする" button.
    "limit_x": 517.0,                 # measured on this machine (rail)
    "limit_y": 360.0,                 # measured on this machine (arm)
    # "model": use the travel limit of the selected AxiDraw model (pyaxidraw's own value);
    # "custom": use limit_x / limit_y above.
    "limit_source": "custom",
}
PEN_KEYS = ["pen_pos_up", "pen_pos_down", "pen_rate_raise", "pen_rate_lower",
            "speed_pendown", "speed_penup", "accel", "model", "reordering"]
LIMITS = {
    "pen_pos_up": (0, 100), "pen_pos_down": (0, 100),
    "pen_rate_raise": (1, 100), "pen_rate_lower": (1, 100),
    "speed_pendown": (1, 110), "speed_penup": (1, 110), "accel": (1, 100),
    "model": (1, 10), "reordering": (0, 4),
    "arduino_baud": (1200, 1000000), "roll_timeout": (5, 600),
    "roll_steps": (1, 200000), "roll_reverse": (0, 1),
    "fit_page": (0, 1), "fit_margin": (0, 100), "auto_run": (0, 1),
    "paper_offset_x": (0, 300), "paper_offset_y": (0, 300),
    "limit_x": (10, 1500), "limit_y": (10, 1500),
}

# pyaxidraw keeps the travel limits per model in its config (inches); we overwrite the
# pair for the selected model with our own limit.
TRAVEL_PARAMS = {1: ("x_travel_default", "y_travel_default"), 2: ("x_travel_V3A3", "y_travel_V3A3"),
                 3: ("x_travel_V3XLX", "y_travel_V3XLX"), 4: ("x_travel_MiniKit", "y_travel_MiniKit"),
                 5: ("x_travel_SEA1", "y_travel_SEA1"), 6: ("x_travel_SEA2", "y_travel_SEA2"),
                 7: ("x_travel_V3B6", "y_travel_V3B6")}
STEPS_PER_MM = 80.0       # EBB motor steps per mm at 16x microstepping (20 mm walk = 1600 steps)
from axidrawinternal import axidraw_conf as _conf
# pyaxidraw's original travel limits (inches), so "model" mode can restore them after a custom override
ORIG_TRAVEL = {a: getattr(_conf, a) for pair in TRAVEL_PARAMS.values() for a in pair}
MODEL_NAMES = {1: "V2/V3/SE-A4", 2: "V3-A3/SE-A3", 3: "V3 XLX", 4: "MiniKit", 5: "SE/A1", 6: "SE/A2", 7: "V3/B6"}


def effective_limit(s=None):
    """(x_mm, y_mm) the head may travel from the origin, per the current settings."""
    s = s or settings
    if s.get("limit_source") == "custom":
        return float(s["limit_x"]), float(s["limit_y"])
    xa, ya = TRAVEL_PARAMS.get(int(s["model"]), TRAVEL_PARAMS[1])
    return round(ORIG_TRAVEL[xa] * 25.4, 1), round(ORIG_TRAVEL[ya] * 25.4, 1)


def plot_source(path):
    """(path to plot, fit info). With fit_page on, a copy scaled to the drawable area minus the margin."""
    if not int(settings.get("fit_page", 0)):
        return Path(path), None
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    dst = WORK_DIR / f"fit_{Path(path).name}"
    lx, ly = effective_limit()
    info = svg_fit.fit_file(str(path), str(dst), lx, ly, float(settings["fit_margin"]))
    return dst, info


def load_settings():
    s = dict(DEFAULTS)
    try:
        s.update({k: v for k, v in json.loads(SETTINGS_FILE.read_text()).items() if k in DEFAULTS})
    except (OSError, ValueError):
        pass
    return s


settings = load_settings()

# ---------------------------------------------------------------- log + state
log_lock = threading.Lock()
log_entries = collections.deque(maxlen=500)
log_seq = 0


LOG_DIR = WEB / "logs"
LOG_DIR.mkdir(exist_ok=True)
LOG_FILE = LOG_DIR / "idraw.log"
LOG_MAX_BYTES = 5 * 1024 * 1024     # keep idraw.log + 4 old files (~25 MB) for month-long runs


def _write_log_file(line):
    try:
        if LOG_FILE.exists() and LOG_FILE.stat().st_size > LOG_MAX_BYTES:
            for n in range(3, 0, -1):
                older = LOG_DIR / f"idraw.log.{n}"
                if older.exists():
                    older.replace(LOG_DIR / f"idraw.log.{n + 1}")
            LOG_FILE.replace(LOG_DIR / "idraw.log.1")
        with open(LOG_FILE, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def log(msg, level="info"):
    global log_seq
    with log_lock:
        log_seq += 1
        now = time.time()
        log_entries.append({"id": log_seq, "t": now, "level": level, "msg": msg})
        _write_log_file(f"{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(now))} [{level}] {msg}")


hw_lock = threading.Lock()      # one user of the AxiDraw / Arduino at a time
busy_label = None               # what is holding hw_lock, for the UI
job = {"state": "idle", "proc": None, "files": [], "index": None, "round": 0,
       "started": None, "message": "", "source": None, "paused_at": None}
# Job progress survives power cuts: plot_job.py keeps STATE_FILE up to date.
STATE_FILE = WEB / "job_state.json"
CONTROL_FILE = WEB / "job_control.json"     # app -> plot_job: pause / resume
WORK_DIR = WEB / "work"
recovery = None                             # interrupted job found at startup (dict) or None
AUTORUN_FILE = WEB / "autorun.json"         # the job to start by itself after power-on
autorun = {"state": None, "message": ""}    # waiting / started / failed (shown in the UI)
control_seq = 0
axi_info = {"checked": None, "ok": None, "fw": None, "voltage": None, "error": None}
# started/timeout are set while a roll is in progress (for the countdown in the UI)
arduino_info = {"last": None, "ok": None, "message": None, "started": None, "timeout": None}
# The EBB's step counter is only trustworthy after we zero it at a known spot.
# Until then "go home" could drive the head into the frame, so it is blocked.
origin = {"set": False, "kind": None, "x": 0.0, "y": 0.0, "at": None}
position = {"x": None, "y": None, "at": None}   # head position from the origin (mm), read after moves
versions = {}


class Busy(Exception):
    pass


def hold(label):
    """Context manager that takes the hardware lock or raises Busy."""
    class _H:
        def __enter__(self):
            global busy_label
            if not hw_lock.acquire(blocking=False):
                raise Busy(busy_label or "busy")
            busy_label = label

        def __exit__(self, *exc):
            global busy_label
            busy_label = None
            hw_lock.release()
    return _H()


def axidraw_port():
    # pyaxidraw matches ports against the comports list, so a udev symlink
    # like /dev/axidraw must be resolved to its real name (/dev/ttyACMx).
    return os.path.realpath(AXIDRAW_PORT)


def set_travel_limits(ad, s):
    # ad.params is pyaxidraw's shared config module: restore every original first,
    # then (custom mode) overwrite the selected model's pair.
    for a, v in ORIG_TRAVEL.items():
        setattr(ad.params, a, v)
    if s.get("limit_source") == "custom":
        xa, ya = TRAVEL_PARAMS.get(int(s["model"]), TRAVEL_PARAMS[1])
        setattr(ad.params, xa, float(s["limit_x"]) / 25.4)
        setattr(ad.params, ya, float(s["limit_y"]) / 25.4)


def apply_opts(ad):
    ad.options.port = axidraw_port()
    for k in PEN_KEYS:
        setattr(ad.options, k, settings[k])
    set_travel_limits(ad, settings)


# ---------------------------------------------------------------- AxiDraw ops
def max_lift():
    """Highest pen position the servo allows. On this machine the servo is inverted
    (up=20 < down=70), so 'higher' means a smaller number."""
    return 0 if settings["pen_pos_up"] < settings["pen_pos_down"] else 100


def axi_manual(cmd, dist=None, pen_up=None):
    ad = axidraw.AxiDraw()
    ad.plot_setup()
    ad.options.mode = "manual"
    ad.options.manual_cmd = cmd
    apply_opts(ad)
    if pen_up is not None:
        ad.options.pen_pos_up = pen_up      # walks raise the pen to this height first
    if dist is not None:
        ad.options.dist = dist
    ad.plot_run()
    code = getattr(getattr(ad, "errors", None), "code", 0)
    if code:
        raise RuntimeError(f"AxiDraw error code {code}")


def axi_check():
    ad = axidraw.AxiDraw()
    ad.interactive()
    apply_opts(ad)
    if not ad.connect():
        raise RuntimeError("AxiDraw に接続できません")
    try:
        fw = ad.fw_version_string
        if not fw:
            try:
                fw = ad.usb_query("V\r").strip()
            except Exception:
                fw = None
        v = None
        try:
            raw = ad.query_ebb_voltage()
            v = raw if isinstance(raw, (int, float)) else None
        except Exception:
            pass
        if v is None:
            try:
                resp = ad.usb_query("QC\r")          # "current,voltage" raw ADC
                vraw = int(resp.split(",")[1])
                v = round(vraw * 3.3 / 1023 * 9.2 + 0.3, 1)
            except Exception:
                v = None
        return fw, v
    finally:
        ad.disconnect()


def ebb_query(cmd):
    """Send one raw EBB command (no motion commands here) and return its reply."""
    with serial.Serial(axidraw_port(), 9600, timeout=0.5) as s:
        s.reset_input_buffer()
        s.write((cmd + "\r").encode())
        time.sleep(0.2)
        reply = s.read_all().decode(errors="replace").strip()
    if "Err" in reply:
        raise RuntimeError(f"EBB {cmd}: {reply}")
    return reply


def read_position():
    """Head position relative to the origin, from the EBB step counters (no motion)."""
    try:
        a, b = (int(v) for v in ebb_query("QS").split()[0].split(","))
    except Exception:
        return
    position.update(x=round((a + b) / 2 / STEPS_PER_MM, 1), y=round((a - b) / 2 / STEPS_PER_MM, 1), at=time.time())


def walk(axis, mm):
    axi_manual("raise_pen")                 # never drag the pen while jogging
    axi_manual("walk_mmx" if axis == "x" else "walk_mmy", mm)
    read_position()


def set_limit_here(_body=None):
    """Use the current head position as the far corner of the drawable area."""
    if not origin["set"]:
        raise RuntimeError("先に矢印でヘッドを動かしてください（範囲は紙の端から測ります）")
    read_position()
    if not position["x"] or not position["y"] or position["x"] < 10 or position["y"] < 10:
        raise RuntimeError("ヘッドを原点から離れる向き（レール方向とアーム方向の両方）に動かしてから押してください")
    settings["limit_x"] = float(int(position["x"]))
    settings["limit_y"] = float(int(position["y"]))
    settings["limit_source"] = "custom"
    SETTINGS_FILE.write_text(json.dumps(settings, indent=2))
    log(f"描ける範囲を {settings['limit_x']:.0f} × {settings['limit_y']:.0f} mm に設定しました", "ok")


def walk_arm_lifted(mm):
    """Move along the arm with the pen as high as it goes (the tip must clear the paper edge)."""
    lift = max_lift()
    axi_manual("raise_pen", pen_up=lift)
    time.sleep(0.5)
    axi_manual("walk_mmy", mm, pen_up=lift)
    axi_manual("raise_pen")                 # back to the normal pen-up height


def ensure_origin():
    """Make the EBB step counter's zero the paper edge (where plots start).

    The paper runs along the rail, so only the arm direction has an offset: the paper edge is
    paper_offset_y mm from the 0 position (rail at the left end, arm fully retracted).
    While the origin is unknown (after start-up or motors off) the head is taken to be at the
    0 position. If paper_offset_y changed since the origin was set, the origin follows it."""
    oy = float(settings["paper_offset_y"])
    if not origin["set"]:
        ebb_query("CS")                     # 0 position = 0
        if oy:
            walk_arm_lifted(oy)
        ebb_query("CS")                     # paper edge = 0
        origin.update(set=True, kind="paper", x=0.0, y=oy, at=time.time())
        log(f"0位置から紙の端（アーム方向 {oy:g}mm）へ移動しました")
    elif abs(origin["y"] - oy) > 0.01:
        axi_manual("walk_home")             # old paper edge
        walk_arm_lifted(oy - origin["y"])
        ebb_query("CS")
        log(f"紙の位置の変更に合わせて原点を {origin['y']:g}mm → {oy:g}mm に移しました")
        origin.update(y=oy, at=time.time())
    read_position()


def go_zero(_body=None):
    """Back to the 0 position. If the origin is unknown, the head is already taken to be there."""
    if not origin["set"]:
        log("位置を把握していないので、ヘッドは0位置にあるものとして扱います")
        return
    axi_manual("walk_home")                 # paper edge
    if origin["y"]:
        walk_arm_lifted(-origin["y"])
    read_position()


def walk_known(axis, mm):
    """Jog. Moving would break the 'head is at the 0 position' assumption, so fix the origin first."""
    ensure_origin()
    walk(axis, mm)


def motors_off(_body=None):
    axi_manual("disable_xy")
    origin.update(set=False, kind=None, at=None)   # the head may now be moved by hand
    position.update(x=None, y=None, at=None)


AXI_ACTIONS = {
    "pen_up": ("ペンを上げる", lambda b: axi_manual("raise_pen")),
    "pen_down": ("ペンを下げる", lambda b: axi_manual("lower_pen")),
    "home": ("0位置に戻る", go_zero),
    "motors_on": ("モーターをON", lambda b: axi_manual("enable_xy")),
    "motors_off": ("モーターをOFF", motors_off),
    "walk_x": ("X方向に移動", lambda b: walk_known("x", float(b.get("mm", 10)))),
    "walk_y": ("Y方向に移動", lambda b: walk_known("y", float(b.get("mm", 10)))),
    "limit_here": ("今の位置を描ける範囲の端にする", set_limit_here),
}


# ---------------------------------------------------------------- Arduino ops
def roll_steps(s=None):
    """Signed step count sent to the Uno ("roll <steps>")."""
    s = s or settings
    n = int(s.get("roll_steps", 82000))
    return -n if int(s.get("roll_reverse", 0)) else n


def roll_timeout(s=None):
    """Wait for "complete": the setting, but never shorter than the move itself (1000 steps/s) + 10 s."""
    s = s or settings
    return max(float(s["roll_timeout"]), abs(roll_steps(s)) / 1000 + 10)


def arduino_roll():
    baud = int(settings["arduino_baud"])
    timeout = roll_timeout()
    with serial.Serial(ARDUINO_PORT, baud, timeout=0.5) as ser:
        time.sleep(2.5)                     # opening the port resets the Uno
        boot = ser.read_all().decode(errors="replace").strip()
        if boot:
            log(f"Arduino 起動時の出力: {boot}")
        ser.write(f"roll {roll_steps()}\n".encode())
        t0 = time.time()
        while time.time() - t0 < timeout:
            line = ser.readline().decode(errors="replace").strip()
            if line:
                log(f"Arduino → {line}")
                if line == "complete":
                    return round(time.time() - t0, 1)
        raise TimeoutError(f"{timeout:.0f}秒待っても complete が返ってきません（{baud}bps）")


# ---------------------------------------------------------------- jobs
def job_reader(proc, names):
    for raw in proc.stdout:
        line = raw.rstrip("\n")
        try:
            ev = json.loads(line)
        except ValueError:
            if "physical range" in line or "Warning (bounds)" in line:
                log("描ける範囲（設定の上限）の外に出る部分があったので、その部分は動かさずに描きました", "warn")
            elif line.strip():
                log(line, "debug")
            continue
        kind = ev.get("event")
        if kind == "roll":
            job["message"] = f"{ev['index'] + 1}枚目の前に紙送り中"
            arduino_info.update(ok=None, message="紙送り中", started=time.time(), timeout=ev.get("timeout"))
            log(f"紙送り開始（{ev['index'] + 1}/{len(names)}）" + (f"・{ev['steps']} ステップ" if "steps" in ev else ""))
        elif kind == "roll_done":
            arduino_info.update(last=time.time(), ok=True, message=f"complete（{ev['seconds']}秒）",
                                started=None, timeout=None)
            log(f"紙送り完了（{ev['seconds']}秒）", "ok")
        elif kind == "plot_start":
            job["index"] = ev["index"]
            job["round"] = ev.get("round", 0)
            job["message"] = f"{ev['file']} を描画中"
            log(f"描画開始: {ev['file']}（{ev['index'] + 1}/{len(names)}）")
        elif kind == "plot_done":
            log(f"描画完了: {ev['file']}", "ok")
        elif kind == "error":
            job["message"] = ev.get("message", "")
            job["source"] = ev.get("source")
            if ev.get("source") == "arduino":
                arduino_info.update(last=time.time(), ok=False, message=ev.get("message"),
                                    started=None, timeout=None)
            log(f"ジョブのエラー: {ev.get('message')}", "error")
        elif kind == "paused":
            job["state"] = "paused"
            job["paused_at"] = time.time()
            where = {"plot": f"{ev.get('file')} を {ev.get('mm', 0)} mm 描いたところ",
                     "before_roll": "紙送りの前", "before_plot": "描き始める前"}.get(ev.get("where"), "")
            job["message"] = f"一時停止中（{where}）"
            log(f"一時停止しました（{where}）。ペンは上がっています", "warn")
        elif kind == "resumed":
            job["state"] = "running"
            job["paused_at"] = None
            job["message"] = "再開しました"
            log("再開しました", "ok")
        elif kind == "stopped":
            log("ジョブを停止しました（ペンを上げて0位置に戻ります）", "warn")
        elif kind == "finished":
            log("ジョブが完了しました", "ok")
    rc = proc.wait()
    if arduino_info["started"]:            # job ended mid-roll (e.g. stopped)
        arduino_info.update(ok=None, message=None, started=None, timeout=None)
    global busy_label
    job["state"] = "done" if rc == 0 else ("stopped" if job["state"] == "stopping" else "error")
    job["proc"] = None
    job["paused_at"] = None
    busy_label = None
    hw_lock.release()


def send_control(cmd):
    """Tell the running plot_job.py to pause or resume (it polls this file)."""
    global control_seq
    control_seq = int(time.time() * 1000)
    tmp = CONTROL_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps({"cmd": cmd, "seq": control_seq}))
    os.replace(tmp, CONTROL_FILE)


def start_job(names, roll, loop, skip_on_repeat, start=None, dry_run=False):
    """start = None for a new job, or {start_index, start_round, resume_mm, skip_first_roll}
    to continue an interrupted one."""
    global busy_label, recovery
    if not hw_lock.acquire(blocking=False):
        raise Busy(busy_label or "busy")
    busy_label = "ジョブ実行中"
    try:
        send_control("none")                   # clear any pause left over from an old job
        try:
            ensure_origin()                    # head at the paper edge's zero (from the 0 position if unknown)
        except Exception as e:
            log(f"紙の端への移動に失敗: {e}", "error")
            abort(400, f"紙の端へ移動できませんでした（{e}）")
        cfg = {
            "files": [str(DIRS["path"] / n) for n in names],
            "roll": roll, "loop": loop, "skip_on_repeat": skip_on_repeat,
            "go_home_first": True, "zero_offset_y": origin["y"], "dry_run": bool(dry_run),
            "fit_area": list(effective_limit()),
            "settings": settings, "axidraw_port": axidraw_port(), "arduino_port": ARDUINO_PORT,
            "state_file": str(STATE_FILE), "control_file": str(CONTROL_FILE), "work_dir": str(WORK_DIR),
            "settings_file": str(SETTINGS_FILE),
            **(start or {}),
        }
        cfg_path = WEB / "job.json"
        cfg_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
        proc = subprocess.Popen([PY, "-u", str(WEB / "plot_job.py"), str(cfg_path)],
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                encoding="utf-8", errors="replace", cwd=str(SRC))
    except Exception:
        busy_label = None
        hw_lock.release()
        raise
    recovery = None
    job.update(state="running", proc=proc, files=names, index=(start or {}).get("start_index"),
               round=(start or {}).get("start_round", 0), started=time.time(), message="開始中",
               source=None, paused_at=None)
    log(("ジョブを再開: " if start else "ジョブ開始: ") + f"{len(names)}枚"
        + ("・紙送りあり" if roll else "") + ("・繰り返し" if loop else "")
        + ("・空描き（ペンを下ろさない）" if dry_run else ""))
    threading.Thread(target=job_reader, args=(proc, names), daemon=True).start()


def load_recovery():
    """At startup: was a job cut off (power loss, crash)? Then offer to continue it."""
    global recovery
    try:
        st = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if st.get("status") not in ("running", "paused"):
        return
    names = [Path(f).name for f in st.get("files", [])]
    recovery = {
        "files": names, "roll": st.get("roll", False), "loop": st.get("loop", False),
        "skip_on_repeat": st.get("skip_on_repeat", 0), "index": st.get("index"),
        "round": st.get("round", 0), "phase": st.get("phase"), "pause_dist_mm": st.get("pause_dist_mm", 0.0),
        "updated": st.get("updated"), "was_paused": st.get("status") == "paused",
        "dry_run": bool(st.get("dry_run")),
        "missing": [n for n in names if not (DIRS["path"] / n).exists()],
    }
    job.update(state="interrupted", files=names, index=st.get("index"), round=st.get("round", 0))
    idx = (st.get("index") or 0) + 1
    log(f"前回のジョブが途中で止まっています（{idx}/{len(names)}枚目・{st.get('round', 0) + 1}周目）。"
        "ヘッドを0位置に戻してから「続きから再開」を押してください", "warn")


def discard_recovery():
    global recovery
    recovery = None
    try:
        st = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        st["status"] = "discarded"
        STATE_FILE.write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
    except (OSError, ValueError):
        pass
    if job["state"] == "interrupted":
        job.update(state="idle", index=None)


# ---------------------------------------------------------------- helpers
SAFE_NAME = re.compile(r"^[\w\-. ()]+$")


def safe_name(name, kind):
    name = Path(name or "").name
    if not name or not SAFE_NAME.match(name):
        abort(400, "ファイル名が不正です（日本語や記号を含まない名前にしてください）")
    if not name.lower().endswith(EXTS[kind]):
        abort(400, f"{' / '.join(EXTS[kind])} ファイルだけ扱えます")
    return name


def list_files(kind):
    out = []
    for p in sorted(DIRS[kind].iterdir()):
        if p.is_file() and p.name.lower().endswith(EXTS[kind]):
            st = p.stat()
            item = {"name": p.name, "size": st.st_size, "mtime": st.st_mtime}
            if p.name.lower().endswith(".svg"):
                try:
                    w, h = svg_page_mm(p)
                    if w and h:
                        item["width_mm"], item["height_mm"] = round(w, 1), round(h, 1)
                except (OSError, ValueError, IndexError):
                    pass
            out.append(item)
    return out


def system_info():
    info = {}
    try:
        info["cpu_temp"] = round(int(Path("/sys/class/thermal/thermal_zone0/temp").read_text()) / 1000, 1)
    except OSError:
        info["cpu_temp"] = None
    try:
        info["uptime"] = int(float(Path("/proc/uptime").read_text().split()[0]))
    except OSError:
        info["uptime"] = None
    du = shutil.disk_usage(str(BASE))
    info["disk_free_gb"] = round(du.free / 1e9, 1)
    info["load"] = round(os.getloadavg()[0], 2) if hasattr(os, "getloadavg") else None   # not on Windows
    return info


def run_bg(label, fn, on_ok=None, on_err=None):
    """Run fn() in a thread while holding the hardware lock."""
    def worker():
        try:
            with hold(label):
                res = fn()
            if on_ok:
                on_ok(res)
        except Busy as b:
            log(f"{label}: 他の操作が実行中です（{b}）", "warn")
        except Exception as e:
            log(f"{label}: 失敗 — {e}", "error")
            if on_err:
                on_err(e)
    if busy_label:
        raise Busy(busy_label)
    threading.Thread(target=worker, daemon=True).start()


# ---------------------------------------------------------------- app
app = Flask(__name__, static_folder=None)
app.config["MAX_CONTENT_LENGTH"] = 40 * 1024 * 1024     # phone photos can be large


@app.errorhandler(Busy)
def _busy(e):
    return jsonify(error=f"いまは操作できません: {e}"), 409


@app.errorhandler(400)
def _bad(e):
    return jsonify(error=e.description), 400


@app.get("/")
def index():
    return send_from_directory(WEB / "static", "index.html")


@app.get("/wifi")
def wifi_page():
    return send_from_directory(WEB / "static", "wifi.html")


@app.get("/guide")
def guide_page():
    return send_from_directory(WEB / "static", "guide.html")


import wifi as wifi_mod                     # noqa: E402  (Wi-Fi settings + setup hotspot)
wifi_mod.init(lambda msg, level="info": log(msg, level))
app.register_blueprint(wifi_mod.bp)


@app.get("/static/<path:p>")
def static_files(p):
    return send_from_directory(WEB / "static", p)


@app.get("/api/status")
def status():
    proc = job["proc"]
    return jsonify(
        devices={"axidraw": os.path.exists(AXIDRAW_PORT), "arduino": os.path.exists(ARDUINO_PORT)},
        busy=busy_label,
        job={k: job[k] for k in ("state", "files", "index", "round", "started", "message", "source", "paused_at")}
        | {"running": proc is not None, "recovery": recovery},
        axidraw=axi_info, arduino=arduino_info, settings=settings, origin=origin, position=position,
        limit={"mm": list(effective_limit()), "source": settings.get("limit_source", "model"),
               "model_name": MODEL_NAMES.get(int(settings["model"]), str(settings["model"]))},
        system=system_info(), versions=versions, now=time.time(), pc_mode=PC_MODE,
        autorun=autorun | {"armed": autorun_job()},
    )


@app.get("/api/log")
def get_log():
    after = request.args.get("after", 0, type=int)
    with log_lock:
        return jsonify([e for e in log_entries if e["id"] > after])


def check_axidraw():
    def ok(res):
        fw, v = res
        axi_info.update(checked=time.time(), ok=True, fw=fw, voltage=v, error=None)
        log(f"AxiDraw 接続OK — {fw}" + (f"、電源 {v}V" if v else ""), "ok")

    def err(e):
        axi_info.update(checked=time.time(), ok=False, error=str(e))
    run_bg("AxiDraw の確認", axi_check, ok, err)


@app.post("/api/axidraw/<action>")
def axidraw_action(action):
    if action == "check":
        check_axidraw()
        return jsonify(ok=True)
    if action not in AXI_ACTIONS:
        abort(400, "不明な操作です")
    label, fn = AXI_ACTIONS[action]
    body = request.get_json(silent=True) or {}
    run_bg(label, lambda: fn(body), lambda _: log(f"{label}: 完了", "ok"))
    return jsonify(ok=True)


@app.post("/api/arduino/roll")
def arduino_roll_route():
    if busy_label:
        raise Busy(busy_label)
    arduino_info.update(ok=None, message="紙送り中", started=time.time() + 2.5,
                        timeout=roll_timeout())

    def ok(sec):
        arduino_info.update(last=time.time(), ok=True, message=f"complete（{sec}秒）",
                            started=None, timeout=None)
        log(f"紙送り完了（{sec}秒）", "ok")

    def err(e):
        arduino_info.update(last=time.time(), ok=False, message=str(e), started=None, timeout=None)
    log(f"Arduino に roll {roll_steps()} を送信（{settings['arduino_baud']}bps）")
    run_bg("紙送り", arduino_roll, ok, err)
    return jsonify(ok=True)


@app.post("/api/settings")
def save_settings():
    body = request.get_json(silent=True) or {}
    for k, v in body.items():
        if k == "limit_source":
            if v not in ("model", "custom"):
                abort(400, "上限の種類が不正です")
            settings[k] = v
        elif k in DEFAULTS:
            lo, hi = LIMITS[k]
            try:
                v = type(DEFAULTS[k])(v)
            except (TypeError, ValueError):
                abort(400, f"{k} の値が不正です")
            if not lo <= v <= hi:
                abort(400, f"{k} は {lo}〜{hi} の範囲で指定してください")
            settings[k] = v
    SETTINGS_FILE.write_text(json.dumps(settings, indent=2))
    log("設定を保存しました", "ok")
    if not int(settings.get("auto_run", 0)):
        disarm_autorun("オプションをオフにしたため")
    elif "auto_run" in body and job["proc"] and not AUTORUN_FILE.exists():
        try:                                   # turned on while a job runs: remember that job
            c = json.loads((WEB / "job.json").read_text(encoding="utf-8"))
            arm_autorun([Path(f).name for f in c["files"]], bool(c["roll"]), bool(c["loop"]),
                        int(c.get("skip_on_repeat", 0)), bool(c.get("dry_run")))
        except (OSError, ValueError, KeyError):
            pass
    return jsonify(settings)


@app.post("/api/settings/reset")
def reset_settings():
    """Put every setting back to its default (DEFAULTS above)."""
    settings.clear()
    settings.update(DEFAULTS)
    SETTINGS_FILE.write_text(json.dumps(settings, indent=2))
    log("設定を初期値に戻しました", "ok")
    disarm_autorun("設定を初期値に戻したため")
    return jsonify(settings)


@app.get("/api/files")
def files():
    return jsonify({k: list_files(k) for k in DIRS})


@app.get("/files/<kind>/<name>")
def get_file(kind, name):
    if kind not in DIRS:
        abort(404)
    name = safe_name(name, kind)
    p = DIRS[kind] / name
    if not p.exists():
        abort(404)
    mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
    resp = send_file(p, mimetype=mime, max_age=0)
    resp.headers["Content-Security-Policy"] = "default-src 'none'; style-src 'unsafe-inline'; img-src data:; font-src data:"
    return resp


@app.post("/api/files/<kind>")
def upload(kind):
    if kind not in ("svg", "json", "img", "path"):
        abort(400, "アップロードできるのは SVG・JSON・画像です")
    f = request.files.get("file")
    if not f:
        abort(400, "ファイルがありません")
    raw = Path((f.filename or "").replace("\\", "/")).name      # folder uploads send "folder/name"
    if raw and not SAFE_NAME.match(raw):
        # Japanese (or other) names: keep the extension, replace the rest with a unique name
        ext = Path(raw).suffix.lower()
        base = time.strftime(("image" if kind == "img" else "file") + "_%Y%m%d_%H%M%S")
        n = 1
        while (DIRS[kind] / f"{base}_{n:03d}{ext}").exists():
            n += 1
        raw = f"{base}_{n:03d}{ext}"
    name = safe_name(raw, kind)
    f.save(DIRS[kind] / name)
    log(f"アップロード: {kind}/{name}", "ok")
    return jsonify(ok=True, name=name)


@app.delete("/api/files/<kind>/<name>")
def delete_file(kind, name):
    if kind not in DIRS:
        abort(404)
    name = safe_name(name, kind)
    p = DIRS[kind] / name
    if p.exists():
        p.unlink()
        log(f"削除: {kind}/{name}", "warn")
    return jsonify(ok=True)


CONVERT_SVG = """
import sys
from SVGConverter import SVG2PathSVG
c = SVG2PathSVG()
names = sys.argv[1:]
if names:
    c.svg_files = names
c.create_path_svg()
"""

CONVERT_JSON = """
import sys
from SVGConverter import JSON2SVG
kw = {"header_text": sys.argv[2]} if len(sys.argv) > 2 and sys.argv[2] else {}
JSON2SVG(sys.argv[1], **kw).create_svg()
"""


def run_converter(label, code, args):
    def fn():
        r = subprocess.run([PY, "-c", code, *args], cwd=str(SRC), capture_output=True, text=True, timeout=900)
        out = (r.stdout + r.stderr).strip()
        for line in out.splitlines()[-20:]:
            if "Failed" in line or "Error" in line or "Traceback" in line:
                log(line, "error")
        if r.returncode != 0 or "Failed" in out:
            raise RuntimeError(out.splitlines()[-1] if out else f"exit {r.returncode}")
    run_bg(label, fn, lambda _: log(f"{label}: 完了", "ok"))


@app.post("/api/convert/svg")
def convert_svg():
    body = request.get_json(silent=True) or {}
    names = [safe_name(n, "svg") for n in body.get("files", [])]
    log(f"パス化を開始: {', '.join(names) if names else 'svg フォルダの全ファイル'}")
    run_converter("SVG → パス変換", CONVERT_SVG, names)
    return jsonify(ok=True)


@app.post("/api/convert/json")
def convert_json():
    body = request.get_json(silent=True) or {}
    name = safe_name(body.get("file"), "json")
    header = str(body.get("header", ""))[:200]
    log(f"テキストから SVG を生成: {name}")
    run_converter("JSON → SVG 生成", CONVERT_JSON, [name, header])
    return jsonify(ok=True)


IMG_LIMITS = {"threshold": (1, 254), "width_mm": (5, 800), "offset_x": (0, 500),
              "offset_y": (0, 500), "spacing": (0.2, 20)}


def image_request():
    """Validate an image-conversion request: (name, src path, mode, numeric values)."""
    body = request.get_json(silent=True) or {}
    name = safe_name(body.get("file"), "img")
    src = DIRS["img"] / name
    if not src.exists():
        abort(400, f"{name} がありません")
    mode = body.get("mode", "outline")
    if mode not in ("outline", "hatch", "both"):
        abort(400, "描き方が不正です")
    vals = {}
    for k, (lo, hi) in IMG_LIMITS.items():
        try:
            v = float(body.get(k))
        except (TypeError, ValueError):
            abort(400, f"{k} の値が不正です")
        if not lo <= v <= hi:
            abort(400, f"{k} は {lo}〜{hi} の範囲で指定してください")
        vals[k] = v
    vals["rotate"] = parse_rotate(body)
    return body, name, src, mode, vals


def parse_rotate(body):
    try:
        r = int(body.get("rotate", 0)) % 360
    except (TypeError, ValueError):
        r = -1
    if r not in (0, 90, 180, 270):
        abort(400, "回転は 0 / 90 / 180 / 270 度のどれかです")
    return r


@app.post("/api/convert/image/preview")
def convert_image_preview():
    """Live preview: convert in memory (same settings and resolution as the real conversion)."""
    import base64
    import image_to_svg                     # imported lazily: needs Pillow/numpy/potracer
    body, name, src, mode, v = image_request()
    svg, info, mask = image_to_svg.convert(
        str(src), mode, int(v["threshold"]), bool(body.get("invert")), v["width_mm"],
        v["offset_x"], v["offset_y"], v["spacing"], rotate=v["rotate"], area=effective_limit())
    return jsonify(svg=svg, info=info,
                   mask_png=base64.b64encode(image_to_svg.mask_png(mask)).decode("ascii"))


@app.post("/api/convert/images")
def convert_images():
    """Convert many images with the same settings (one after another, in the background)."""
    body = request.get_json(silent=True) or {}
    names = [safe_name(n, "img") for n in body.get("files", [])]
    if not names:
        abort(400, "変換する画像がありません")
    mode = body.get("mode", "outline")
    if mode not in ("outline", "hatch", "both"):
        abort(400, "描き方が不正です")
    vals = {}
    for k, (lo, hi) in IMG_LIMITS.items():
        try:
            v = float(body.get(k))
        except (TypeError, ValueError):
            abort(400, f"{k} の値が不正です")
        if not lo <= v <= hi:
            abort(400, f"{k} は {lo}〜{hi} の範囲で指定してください")
        vals[k] = v
    invert = bool(body.get("invert"))
    rotate = parse_rotate(body)
    log(f"{len(names)} 枚の画像をまとめて変換します")

    def worker():
        import image_to_svg
        done = 0
        for i, n in enumerate(names, 1):
            try:
                svg, info, _ = image_to_svg.convert(str(DIRS["img"] / n), mode, int(vals["threshold"]), invert,
                                                    vals["width_mm"], vals["offset_x"], vals["offset_y"], vals["spacing"],
                                                    rotate=rotate, area=effective_limit())
                out = DIRS["path"] / f"img_{Path(n).stem}.svg"
                out.write_text(svg, encoding="utf-8")
                done += 1
                log(f"まとめて変換 {i}/{len(names)}: {n} → 印刷用/{out.name}（線 {info['paths']} 本）", "ok")
            except Exception as e:
                log(f"まとめて変換 {i}/{len(names)}: {n} は失敗 — {e}", "error")
        log(f"まとめて変換: 完了（{done}/{len(names)} 枚）", "ok")
    threading.Thread(target=worker, daemon=True).start()
    return jsonify(ok=True)


@app.post("/api/convert/image")
def convert_image():
    body, name, src, mode, vals = image_request()
    out_name = f"img_{Path(name).stem}.svg"
    out = DIRS["path"] / out_name
    args = [PY, str(WEB / "image_to_svg.py"), str(src), str(out), "--mode", mode,
            "--threshold", str(int(vals["threshold"])), "--width-mm", str(vals["width_mm"]),
            "--offset-x", str(vals["offset_x"]), "--offset-y", str(vals["offset_y"]),
            "--spacing", str(vals["spacing"]), "--rotate", str(vals["rotate"]),
            "--area", *[str(v) for v in effective_limit()]]
    if body.get("invert"):
        args.append("--invert")
    label = "画像 → 線に変換"
    log(f"画像を変換: {name}（{ {'outline': '輪郭', 'hatch': '塗りつぶし', 'both': '輪郭＋塗り'}[mode] }）")

    def fn():
        r = subprocess.run(args, capture_output=True, text=True, timeout=300)
        if r.returncode != 0:
            raise RuntimeError((r.stderr or r.stdout).strip().splitlines()[-1])
        info = json.loads(r.stdout.strip().splitlines()[-1])
        for line in r.stderr.strip().splitlines():
            log(line, "warn")
        return info

    def ok(info):
        log(f"{label}: 完了 → 印刷用/{out_name}（{info['width_mm']}×{info['height_mm']}mm、線 {info['paths']} 本）", "ok")
    run_bg(label, fn, ok)
    return jsonify(ok=True, output=out_name)


UNIT_MM = {"mm": 1.0, "cm": 10.0, "in": 25.4, "pt": 25.4 / 72, "pc": 25.4 / 6, "px": 25.4 / 96, "": 25.4 / 96}


def svg_page_mm(path):
    """Page size of an SVG file in mm, from the root width/height (falls back to the viewBox)."""
    head = path.read_text(encoding="utf-8", errors="replace")[:4000]
    m = re.search(r"<svg\b[^>]*>", head, re.S)
    tag = m.group(0) if m else ""

    def dim(name):
        a = re.search(rf'\b{name}="\s*([\d.]+)\s*([a-z%]*)"', tag)
        if a and a.group(2) != "%":
            return float(a.group(1)) * UNIT_MM.get(a.group(2), 25.4 / 96)
        return None
    w, h = dim("width"), dim("height")
    if w is None or h is None:
        vb = re.search(r'viewBox="([^"]+)"', tag)
        if vb:
            parts = [float(v) for v in re.split(r"[ ,]+", vb.group(1).strip())]
            w, h = parts[2] * 25.4 / 96, parts[3] * 25.4 / 96
    return w or 0.0, h or 0.0


def _preview_polylines(svg_text, label):
    """Polylines (in mm) from one layer of pyaxidraw's preview output, in plotting order."""
    g = re.search(rf'inkscape:label="{re.escape(label)}"[^>]*>(.*?)</g>', svg_text, re.S)
    if not g:
        return []
    out = []
    for d in re.findall(r'\bd="([^"]*)"', g.group(1)):
        for sub in d.split("M")[1:]:
            nums = [float(v) for v in re.findall(r"-?\d+(?:\.\d+)?(?:e-?\d+)?", sub)]
            pts = [[round(nums[i] * 25.4, 2), round(nums[i + 1] * 25.4, 2)] for i in range(0, len(nums) - 1, 2)]
            if len(pts) >= 2:
                out.append(pts)
    return out


def _interleave(ups, downs):
    """Rebuild the real move order: each next segment starts where the previous one ended."""
    seq, i, j = [], 0, 0
    # The plot always starts with a pen-up move from home. Home is (0,0) for landscape
    # pages but the top-right corner for portrait pages (pyaxidraw rotates those).
    cur = list(ups[0][0]) if ups else ([0.0, 0.0] if not downs else list(downs[0][0]))
    last = "down"
    while i < len(ups) or j < len(downs):
        cand = []
        if i < len(ups):
            cand.append(("up", ups[i]))
        if j < len(downs):
            cand.append(("down", downs[j]))
        # nearest start wins; on a tie (both start here) the pen alternates up/down
        pen, pts = min(cand, key=lambda c: (round((c[1][0][0] - cur[0]) ** 2 + (c[1][0][1] - cur[1]) ** 2, 2),
                                            c[0] == last))
        if pen == "up":
            i += 1
        else:
            j += 1
        seq.append({"pen": pen, "pts": pts})
        cur = pts[-1]
        last = pen
    return seq


@app.post("/api/preview")
def preview():
    """Simulate a plot (no hardware) and return the real move sequence for the animation."""
    body = request.get_json(silent=True) or {}
    name = safe_name(body.get("file"), "path")
    path = DIRS["path"] / name
    if not path.exists():
        abort(400, f"{name} がありません")
    try:
        path, fit = plot_source(path)
    except ValueError as e:
        abort(400, f"範囲に合わせられません: {e}")
    ad = axidraw.AxiDraw()
    ad.plot_setup(str(path))
    apply_opts(ad)
    ad.options.port = None
    ad.options.preview = True
    ad.options.rendering = 3            # keep both pen-down and pen-up moves
    ad.options.report_time = True
    import contextlib
    import io
    msgs = io.StringIO()
    with contextlib.redirect_stdout(msgs), contextlib.redirect_stderr(msgs):
        out = ad.plot_run(True) or ""
    clipped = "physical range" in msgs.getvalue() or "Warning (bounds)" in msgs.getvalue()
    seq = _interleave(_preview_polylines(out, "Pen-up movement"), _preview_polylines(out, "Pen-down movement"))
    page_w, page_h = svg_page_mm(path)
    home = seq[0]["pts"][0] if seq else [0, 0]
    return jsonify(
        file=name, page_mm=[round(page_w, 2), round(page_h, 2)], segments=seq, home=home,
        rotated=page_h > page_w, clipped=clipped, limit_mm=list(effective_limit()), fit=fit,
        seconds=round(ad.time_estimate or 0, 1),
        pendown_m=round(ad.distance_pendown or 0, 3), total_m=round(ad.distance_total or 0, 3),
        pen_lifts=int(getattr(ad, "pen_lifts", 0) or 0),
        speeds={"down": settings["speed_pendown"], "up": settings["speed_penup"]},
    )


@app.post("/api/estimate")
def estimate():
    body = request.get_json(silent=True) or {}
    names = [safe_name(n, "svg") for n in body.get("files", [])]
    total = 0.0
    dist = 0.0
    for n in names:
        try:
            src, _ = plot_source(DIRS["path"] / n)
        except ValueError as e:
            abort(400, f"{n} を範囲に合わせられません: {e}")
        ad = axidraw.AxiDraw()
        ad.plot_setup(str(src))
        apply_opts(ad)
        ad.options.preview = True
        ad.options.report_time = True
        ad.options.port = None
        ad.plot_run()
        total += ad.time_estimate or 0
        dist += ad.distance_pendown or 0
    return jsonify(seconds=round(total), pendown_m=round(dist, 2))


@app.post("/api/job/start")
def job_start():
    body = request.get_json(silent=True) or {}
    names = [safe_name(n, "svg") for n in body.get("files", [])]
    if not names:
        abort(400, "描くファイルを選んでください")
    for n in names:
        if not (DIRS["path"] / n).exists():
            abort(400, f"{n} が path_svg にありません")
    if body.get("loop") and int(body.get("skip_on_repeat", 0)) >= len(names):
        abort(400, f"繰り返しで飛ばす枚数（{int(body.get('skip_on_repeat', 0))}）がジョブの枚数（{len(names)}）以上です。0 にするか枚数を減らしてください")
    start_job(names, bool(body.get("roll")), bool(body.get("loop")), int(body.get("skip_on_repeat", 0)),
              dry_run=bool(body.get("dry_run")))
    arm_autorun(names, bool(body.get("roll")), bool(body.get("loop")), int(body.get("skip_on_repeat", 0)),
                bool(body.get("dry_run")))
    return jsonify(ok=True)


# ---------------------------------------------------------------- auto start after power-on
def arm_autorun(names, roll, loop, skip_on_repeat, dry_run):
    """Remember a real (not dry-run) job so it starts by itself the next time the Pi boots."""
    if not int(settings.get("auto_run", 0)) or dry_run:
        return
    AUTORUN_FILE.write_text(json.dumps({"files": names, "roll": roll, "loop": loop,
                                        "skip_on_repeat": skip_on_repeat, "armed": time.time()},
                                       ensure_ascii=False), encoding="utf-8")
    log("次に電源を入れたとき、このジョブを自動で始めます", "ok")


def disarm_autorun(reason):
    if AUTORUN_FILE.exists():
        AUTORUN_FILE.unlink()
        log(f"電源を入れたときの自動スタートを取り消しました（{reason}）", "warn")


def autorun_job():
    try:
        return json.loads(AUTORUN_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def autorun_worker():
    """At boot: wait until the plotter (and the Arduino, if the job feeds paper) answer and the
    plotter's motor power is on, then start the remembered job. The head is taken to be at the
    0 position, as always when the Pi does not know where it is."""
    a = autorun_job()
    if not a or not int(settings.get("auto_run", 0)):
        return
    missing = [n for n in a["files"] if not (DIRS["path"] / n).exists()]
    if missing:
        autorun.update(state="failed", message=f"ファイルがありません: {', '.join(missing)}")
        log(f"自動スタートできません: {autorun['message']}", "error")
        return
    autorun.update(state="waiting", message="AxiDraw の電源と接続を待っています")
    log("自動スタート: AxiDraw" + ("と Arduino" if a["roll"] else "") + " の準備ができるのを待っています")
    while True:
        if not int(settings.get("auto_run", 0)) or not AUTORUN_FILE.exists():
            autorun.update(state=None, message="")
            return
        if job["proc"] or busy_label:              # someone started something by hand
            autorun.update(state=None, message="")
            return
        ready = os.path.exists(AXIDRAW_PORT) and (not a["roll"] or os.path.exists(ARDUINO_PORT))
        if ready:
            try:
                with hold("自動スタートの確認"):
                    fw, v = axi_check()
                if v is not None and v < 5:
                    autorun["message"] = f"AxiDraw のモーター電源を待っています（{v}V）"
                    ready = False
            except Busy:
                ready = False
            except Exception as e:
                autorun["message"] = f"AxiDraw の応答を待っています（{e}）"
                ready = False
        if ready:
            break
        time.sleep(3)
    time.sleep(3)                                   # let the Arduino finish its own reset
    start = None
    r = recovery
    if r and r["files"] == a["files"]:              # power was cut mid-job: carry on from that page
        idx, rnd = r["index"] or 0, r["round"] or 0
        if r["phase"] == "done":
            idx += 1
        if idx >= len(a["files"]):
            idx, rnd = 0, rnd + 1
        start = {"start_index": idx, "start_round": rnd, "resume_mm": None,
                 "skip_first_roll": not a["roll"]}
    try:
        start_job(a["files"], a["roll"], a["loop"], a["skip_on_repeat"], start)
        autorun.update(state="started", message=f"{time.strftime('%H:%M')} に自動で描き始めました")
        log("電源が入ったので、前回のジョブを自動で描き始めました", "ok")
    except Exception as e:
        msg = getattr(e, "description", None) or str(e)
        autorun.update(state="failed", message=f"自動スタートに失敗: {msg}")
        log(autorun["message"], "error")


@app.post("/api/job/stop")
def job_stop():
    proc = job["proc"]
    if not proc:
        return jsonify(ok=True)
    job["state"] = "stopping"
    log("停止を要求しました。ペンを上げて0位置に戻ります", "warn")
    disarm_autorun("停止を押したため")
    proc.send_signal(signal.SIGTERM)
    return jsonify(ok=True)


@app.post("/api/job/pause")
def job_pause():
    if not job["proc"] or job["state"] != "running":
        abort(400, "実行中のジョブがありません")
    send_control("pause")
    job["message"] = "一時停止しています…"
    log("一時停止を要求しました（線の区切りでペンを上げて止まります）")
    return jsonify(ok=True)


@app.post("/api/job/resume")
def job_resume():
    if not job["proc"] or job["state"] != "paused":
        abort(400, "一時停止中のジョブがありません")
    send_control("resume")
    job["message"] = "再開しています…"
    return jsonify(ok=True)


@app.post("/api/job/recover")
def job_recover():
    """Continue a job that was cut off by a power failure."""
    body = request.get_json(silent=True) or {}
    action = body.get("action")
    if not recovery:
        abort(400, "再開できるジョブがありません")
    if action == "discard":
        discard_recovery()
        log("前回のジョブを破棄しました", "warn")
        return jsonify(ok=True)
    if action not in ("continue", "restart_page", "next_page"):
        abort(400, "不明な操作です")
    if recovery["missing"]:
        abort(400, f"ファイルが見つかりません: {', '.join(recovery['missing'])}")
    r = recovery
    names, idx, rnd = r["files"], r["index"] or 0, r["round"] or 0
    if action == "next_page":
        idx += 1
        if idx >= len(names):
            if not r["loop"]:
                discard_recovery()
                abort(400, "最後のページだったので、続きはありません（ジョブを終了しました）")
            idx, rnd = 0, rnd + 1
        start = {"start_index": idx, "start_round": rnd, "resume_mm": None, "skip_first_roll": False}
    else:
        if action == "continue" and r["phase"] == "plot":
            # back up 1 mm so the line joins up with what was already drawn
            start = {"start_index": idx, "start_round": rnd,
                     "resume_mm": max(0.0, float(r["pause_dist_mm"] or 0) - 1.0), "skip_first_roll": True}
        elif r["phase"] == "done":
            start = {"start_index": idx + 1 if idx + 1 < len(names) else 0,
                     "start_round": rnd if idx + 1 < len(names) else rnd + 1,
                     "resume_mm": None, "skip_first_roll": False}
        else:
            # restart_page, or the cut happened before drawing (rolling paper): redo this page
            start = {"start_index": idx, "start_round": rnd, "resume_mm": None,
                     "skip_first_roll": action == "restart_page" and r["phase"] == "plot"}
    start_job(names, r["roll"], r["loop"], r["skip_on_repeat"], start, dry_run=r.get("dry_run", False))
    return jsonify(ok=True)


def startup():
    try:
        versions["inkscape"] = subprocess.run(["inkscape", "--version"], capture_output=True, text=True,
                                              timeout=60).stdout.strip().split(" (")[0]
    except Exception:
        versions["inkscape"] = None
    try:
        import importlib.metadata as md
        versions["pyaxidraw"] = md.version("axicli")
    except Exception:
        versions["pyaxidraw"] = None
    if PC_MODE:
        log("このパソコンで起動しました（画像の変換とプレビューだけ使えます）", "ok")
    else:
        log("iDraw コントロールパネルを起動しました", "ok")
        load_recovery()
        if int(settings.get("auto_run", 0)) and AUTORUN_FILE.exists():
            threading.Thread(target=autorun_worker, daemon=True).start()   # it checks the plotter itself
        else:
            check_axidraw()
        return
    load_recovery()


if __name__ == "__main__":
    threading.Thread(target=startup, daemon=True).start()
    # On the PC (IDRAW_HOST=127.0.0.1) the UI is only reachable from this computer.
    app.run(host=os.environ.get("IDRAW_HOST", "127.0.0.1" if PC_MODE else "0.0.0.0"),
            port=int(os.environ.get("IDRAW_PORT", 8000)), threaded=True)
