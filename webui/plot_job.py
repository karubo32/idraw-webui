"""Plot job runner, started by app.py as a subprocess.

Same flow as the original AxiDrawController.py:
  (optional) send "roll" to the Arduino and wait for "complete", then plot one page.

Built for long unattended runs:
  * progress (page, round, mm of pen-down travel) is saved to a state file every
    ~0.5 s, so a job cut off by a power failure can continue where it stopped;
  * pause / resume through a small control file written by app.py
    (pyaxidraw pauses mid-line, raises the pen and can resume from that point);
  * SIGTERM stops the job and raises the pen.

Emits one JSON object per line on stdout.
"""
import json
import os
import re
import signal
import sys
import threading
import time

import serial
from pyaxidraw import axidraw

import svg_fit

cfg = json.load(open(sys.argv[1], encoding="utf-8"))
S = cfg["settings"]
PEN_KEYS = ["pen_pos_up", "pen_pos_down", "pen_rate_raise", "pen_rate_lower",
            "speed_pendown", "speed_penup", "accel", "model", "reordering"]
STATE_FILE = cfg["state_file"]
CONTROL_FILE = cfg["control_file"]
WORK_DIR = cfg["work_dir"]


def emit(**kw):
    print(json.dumps(kw, ensure_ascii=False), flush=True)


class Stop(Exception):
    pass


class RollError(Exception):
    pass


def on_term(signum, frame):
    raise Stop()


signal.signal(signal.SIGTERM, on_term)


# ---------------------------------------------------------------- saved state
state_lock = threading.Lock()
state = {
    "status": "running", "files": cfg["files"], "roll": cfg["roll"], "loop": cfg["loop"],
    "skip_on_repeat": cfg.get("skip_on_repeat", 0), "dry_run": bool(cfg.get("dry_run")), "index": None, "round": 0,
    "phase": "start", "pause_dist_mm": 0.0, "started": time.time(), "updated": time.time(),
}


def save_state(**kw):
    """Write the state atomically so a power cut never leaves a half-written file."""
    with state_lock:
        state.update(kw)
        state["updated"] = time.time()
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(state, fh, ensure_ascii=False)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, STATE_FILE)


# ---------------------------------------------------------------- pause / resume
pause_event = threading.Event()     # handed to pyaxidraw: when set, it pauses the plot
resume_event = threading.Event()
current = None                      # AxiDraw object of the page being plotted


def read_control():
    try:
        with open(CONTROL_FILE, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def control_loop():
    last_seq = read_control().get("seq", 0)     # ignore anything written before we started
    last_saved = 0.0
    while True:
        c = read_control()
        if c.get("seq", 0) != last_seq:
            last_seq = c.get("seq", 0)
            if c.get("cmd") == "pause":
                resume_event.clear()
                pause_event.set()
            elif c.get("cmd") == "resume":
                pause_event.clear()
                resume_event.set()
        ad = current
        if ad is not None and pause_event.is_set():
            # Hand the pause to pyaxidraw (repeated, in case plot_run just replaced its event).
            ev = getattr(ad, "software_initiated_pause_event", None)
            if ev is not None and not ev.is_set():
                try:
                    ad.transmit_pause_request()
                except Exception:
                    pass
        if ad is not None and state["phase"] == "plot" and state["status"] == "running":
            try:
                mm = round(ad.plot_status.stats.down_travel_inch * 25.4, 2)
                if abs(mm - last_saved) >= 0.5:
                    save_state(pause_dist_mm=mm)
                    last_saved = mm
            except Exception:
                pass
        time.sleep(0.5)


def wait_for_resume(where, **extra):
    """Block while paused between pages (or before a roll)."""
    if not pause_event.is_set():
        return
    save_state(status="paused", phase=where, **extra)
    emit(event="paused", where=where, **extra)
    while not resume_event.wait(0.5):
        pass
    resume_event.clear()
    pause_event.clear()
    save_state(status="running")
    emit(event="resumed")


# ---------------------------------------------------------------- plotting
TRAVEL_PARAMS = {1: ("x_travel_default", "y_travel_default"), 2: ("x_travel_V3A3", "y_travel_V3A3"),
                 3: ("x_travel_V3XLX", "y_travel_V3XLX"), 4: ("x_travel_MiniKit", "y_travel_MiniKit"),
                 5: ("x_travel_SEA1", "y_travel_SEA1"), 6: ("x_travel_SEA2", "y_travel_SEA2"),
                 7: ("x_travel_V3B6", "y_travel_V3B6")}


def apply_opts(ad):
    ad.options.port = cfg["axidraw_port"]
    for k in PEN_KEYS:
        setattr(ad.options, k, S[k])
    # Safety limit: never move further than limit_x / limit_y mm from the origin.
    # ("model" mode: leave pyaxidraw's own travel limit for the selected model untouched)
    if S.get("limit_source") == "custom" and S.get("limit_x") and S.get("limit_y"):
        xa, ya = TRAVEL_PARAMS.get(int(S["model"]), TRAVEL_PARAMS[1])
        setattr(ad.params, xa, float(S["limit_x"]) / 25.4)
        setattr(ad.params, ya, float(S["limit_y"]) / 25.4)
    if cfg.get("preview"):          # test mode: simulate without an AxiDraw
        ad.options.preview = True
    if cfg.get("dry_run"):          # move exactly as in a real plot, but never lower the pen
        ad.options.pen_pos_down = ad.options.pen_pos_up


FIT = bool(int(S.get("fit_page", 0))) and bool(cfg.get("fit_area"))


def plot_source(path):
    """The file to plot: with fit_page on, a copy scaled to the drawable area minus the margin
    (the same as app.py's preview / estimate)."""
    if not FIT:
        return path
    dst = os.path.join(WORK_DIR, "fit_" + os.path.basename(path))
    lx, ly = cfg["fit_area"]
    info = svg_fit.fit_file(path, dst, float(lx), float(ly), float(S.get("fit_margin", 10)))
    print(f"範囲に合わせて {info['size_mm'][0]}×{info['size_mm'][1]}mm（{info['scale']}倍"
           + "）", flush=True)
    return dst


def resume_svg(path, pause_mm, last_x_mm, last_y_mm):
    """Copy of the page with pyaxidraw's <plotdata> resume record, so mode "res_plot"
    continues after `pause_mm` of pen-down travel, starting from (last_x, last_y)."""
    with open(path, encoding="utf-8") as fh:
        txt = fh.read()
    txt = re.sub(r"<(?:svg:)?plotdata\b[^>]*/>", "", txt)
    um = round(max(0.0, pause_mm) * 1000)
    node = (f'<plotdata application="axidraw" model="{S["model"]}" plob_version="n/a" layer="-1" '
            f'pause_dist="{um}" pause_ref="{um}" last_x="{last_x_mm}" last_y="{last_y_mm}" '
            f'rand_seed="0" row="0"/>')
    i = txt.rfind("</svg>")
    txt = txt[:i] + node + txt[i:]
    out = os.path.join(WORK_DIR, "resume_page.svg")
    with open(out, "w", encoding="utf-8") as fh:
        fh.write(txt)
    return out


def plotdata(svg_text):
    m = re.search(r"<(?:svg:)?plotdata\b[^>]*>", svg_text or "")
    return dict(re.findall(r'([\w:]+)="([^"]*)"', m.group(0))) if m else {}


def plot_page(path, index, rnd, resume_mm=None, last=(0.0, 0.0)):
    """Plot one page; handles any number of pause/resume cycles inside it."""
    global current
    name = os.path.basename(path)
    path = plot_source(path)
    while True:
        ad = axidraw.AxiDraw()
        ad.plot_setup(path if resume_mm is None else resume_svg(path, resume_mm, *last))
        apply_opts(ad)
        ad.options.mode = "plot" if resume_mm is None else "res_plot"
        # Pausing: plot_run() creates its own pause event at start, so control_loop() calls
        # ad.transmit_pause_request() on this object while our pause_event is set.
        save_state(status="running", phase="plot", index=index, round=rnd, pause_dist_mm=resume_mm or 0.0)
        current = ad
        out = ad.plot_run(True)
        current = None
        code = getattr(getattr(ad, "errors", None), "code", 0)
        if code == 101:                             # could not connect (USB hiccup): retry a few times
            connect_fails = getattr(plot_page, "fails", 0) + 1
            plot_page.fails = connect_fails
            if connect_fails <= 3:
                print(f"AxiDraw に接続できません。{connect_fails}回目の再試行…", flush=True)
                time.sleep(2 * connect_fails)
                continue
        plot_page.fails = 0

        pd = plotdata(out)
        mm = int(pd.get("pause_dist", -1)) / 1000
        if pause_event.is_set() and mm < 0:
            # The pause arrived just as the page finished (pyaxidraw stores -1 inch for "complete").
            # Treat the page as done; wait_for_resume() pauses before the next page.
            return
        if pause_event.is_set():                       # paused mid-page
            lx, ly = float(pd.get("last_x", 0)), float(pd.get("last_y", 0))
            save_state(status="paused", phase="plot", pause_dist_mm=mm, last_x=lx, last_y=ly)
            emit(event="paused", where="plot", file=name, mm=round(mm, 1))
            while not resume_event.wait(0.5):
                pass
            resume_event.clear()
            pause_event.clear()
            emit(event="resumed")
            resume_mm, last = mm, (lx, ly)             # the head is still where it paused
            continue
        if code:
            raise RuntimeError(f"{name} の描画で AxiDraw エラー（code {code}）")
        return


def manual(cmd, dist=None, pen_up=None):
    ad = axidraw.AxiDraw()
    ad.plot_setup()
    ad.options.mode = "manual"
    ad.options.manual_cmd = cmd
    apply_opts(ad)
    if pen_up is not None:
        ad.options.pen_pos_up = pen_up
    if dist is not None:
        ad.options.dist = dist
    ad.plot_run()


def return_to_zero():
    """After the last page: from the paper edge (the plot origin) back to the 0 position,
    with the pen as high as it goes so the tip clears the paper edge."""
    oy = float(cfg.get("zero_offset_y") or 0)
    manual("walk_home")
    if oy:
        lift = 0 if S["pen_pos_up"] < S["pen_pos_down"] else 100     # servo is inverted on this machine
        manual("raise_pen", pen_up=lift)
        time.sleep(0.5)
        manual("walk_mmy", -oy, pen_up=lift)
        manual("raise_pen", pen_up=S["pen_pos_up"])
    print("Returned to the 0 position", flush=True)


SETTINGS_FILE = cfg.get("settings_file") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "settings.json")
ROLL_KEYS = ("roll_steps", "roll_reverse", "roll_timeout")


def roll_settings():
    """The paper-feed settings as saved right now, so a change made while the job runs is used
    from the next feed on. Falls back to the values the job started with."""
    r = {k: S.get(k) for k in ROLL_KEYS}
    try:
        with open(SETTINGS_FILE, encoding="utf-8") as fh:
            saved = json.load(fh)
        for k in ROLL_KEYS:
            if k in saved:
                float(saved[k])                  # ignore anything that is not a number
                r[k] = saved[k]
    except (OSError, ValueError, TypeError):
        pass
    if any(r[k] != S.get(k) for k in ROLL_KEYS):
        print(f"紙送りの設定が変わりました: {r['roll_steps']} ステップ"
              + ("（逆向き）" if int(float(r.get("roll_reverse") or 0)) else ""), flush=True)
        S.update(r)
    return r


def roll(ser, index):
    # Same as roll_steps()/roll_timeout() in app.py (older settings files lack the roll_* keys).
    R = roll_settings()
    steps = int(float(R.get("roll_steps") or 82000)) * (-1 if int(float(R.get("roll_reverse") or 0)) else 1)
    timeout = max(float(R.get("roll_timeout") or 30), abs(steps) / 1000 + 10)
    emit(event="roll", index=index, timeout=timeout, steps=steps)
    ser.reset_input_buffer()
    ser.write(f"roll {steps}\n".encode())
    t0 = time.time()
    while time.time() - t0 < timeout:
        line = ser.readline().decode(errors="replace").strip()
        if line == "complete":
            emit(event="roll_done", index=index, seconds=round(time.time() - t0, 1))
            return
        if line:
            print(f"Arduino: {line}", flush=True)
    raise RollError(f"紙送りが {timeout:.0f} 秒以内に complete を返しませんでした（{S['arduino_baud']}bps）")


# ---------------------------------------------------------------- main
ser = None
rc = 0
stopped = False
try:
    os.makedirs(WORK_DIR, exist_ok=True)
    save_state()
    threading.Thread(target=control_loop, daemon=True).start()
    files = cfg["files"]
    if cfg.get("go_home_first"):
        # app.py zeroed the step counter at the paper edge; start there (the head may be at the 0 position).
        home = axidraw.AxiDraw()
        home.plot_setup()
        home.options.mode = "manual"
        home.options.manual_cmd = "walk_home"
        apply_opts(home)
        home.plot_run()
        print("Returned to origin before plotting", flush=True)
    if cfg["roll"]:
        ser = serial.Serial(cfg["arduino_port"], int(S["arduino_baud"]), timeout=0.5)
        time.sleep(2.5)  # opening the port resets the Uno

    # Where to start: a normal job starts at page 0; a recovered job starts mid-way.
    start_index = int(cfg.get("start_index", 0))
    rnd = int(cfg.get("start_round", 0))
    first_resume_mm = cfg.get("resume_mm")           # None = draw the first page from the start
    skip_first_roll = bool(cfg.get("skip_first_roll"))
    first = True
    while True:
        plotted = 0
        for i, path in enumerate(files):
            if first and i < start_index:
                continue
            if rnd > 0 and i < cfg.get("skip_on_repeat", 0) and not first:
                continue
            name = os.path.basename(path)
            if ser and not (first and skip_first_roll):
                wait_for_resume("before_roll", index=i, round=rnd)
                save_state(status="running", phase="roll", index=i, round=rnd, pause_dist_mm=0.0)
                roll(ser, i)
            wait_for_resume("before_plot", index=i, round=rnd)
            emit(event="plot_start", index=i, round=rnd, file=name,
                 resume_mm=first_resume_mm if first else None)
            plot_page(path, i, rnd, first_resume_mm if first else None)
            first = False
            plotted += 1
            save_state(phase="done", pause_dist_mm=0.0)
            emit(event="plot_done", index=i, round=rnd, file=name)
        if rnd > 0 and plotted == 0 and cfg["loop"]:
            raise RuntimeError("繰り返しで描くページがありません（飛ばす枚数がジョブの枚数以上です）")
        first = False
        rnd += 1
        if not cfg["loop"]:
            break
    if not cfg.get("preview"):
        return_to_zero()
    save_state(status="finished")
    emit(event="finished")
except (Stop, KeyboardInterrupt):
    stopped = True
    save_state(status="stopped")
    emit(event="stopped")
    rc = 3
except (RollError, serial.SerialException) as e:
    save_state(status="error", error=str(e))
    emit(event="error", source="arduino", message=str(e))
    rc = 1
except Exception as e:
    save_state(status="error", error=str(e))
    emit(event="error", message=str(e))
    rc = 1
finally:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    if ser:
        ser.close()
    try:
        if current is not None:
            current.disconnect()
    except Exception:
        pass
    try:
        if not cfg.get("preview"):
            ad = axidraw.AxiDraw()
            ad.interactive()
            apply_opts(ad)
            if ad.connect():
                ad.penup()
                ad.disconnect()
    except Exception as e:
        print(f"pen-up after job failed: {e}", flush=True)
    if stopped and not cfg.get("preview"):
        try:                                    # stopped by hand: back to the 0 position too
            time.sleep(1)                       # let the moves already sent to the EBB finish
            return_to_zero()
        except Exception as e:
            print(f"0位置に戻れませんでした: {e}", flush=True)
sys.exit(rc)
