#!/usr/bin/env python3
"""
tvcal - a small local app around tvcal.py.

Runs a web server on this Mac (http://127.0.0.1:8765) and opens it in your browser. Devices on
your network can only use it after pairing with the code shown in the app (the iPhone app does
this). Nothing is sent anywhere else. Quit from the app's sidebar.

    python3 tvcal_app.py          # with the meter
    python3 tvcal_app.py --sim    # demo with a simulated TV + meter
"""

import argparse
import collections
import functools
import json
import math
import os
import random
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import traceback
import time
import webbrowser

if os.name == "nt" and not sys.flags.utf8_mode:      # Windows: re-run in UTF-8 mode (files hold cd/m², ›, …)
    sys.exit(subprocess.call([sys.executable, "-X", "utf8"] + sys.argv))
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

HERE = os.path.dirname(os.path.abspath(__file__))
print = functools.partial(print, flush=True)      # messages reach the log right away
sys.path.insert(0, HERE)
import tvcal as T  # noqa: E402

PORT = 8765
APP_VERSION = os.environ.get("TVCAL_VERSION", "2026.11.12d")
PID_FILE = os.path.expanduser("~/tvcal/app-{port}.pid")
IDLE_QUIT = 20 * 60          # quit after 20 minutes with no browser tab or iPhone talking to it
LAST_ACTIVITY = time.time()
APP_DIR = os.path.expanduser("~/tvcal")
SETTINGS = os.path.join(APP_DIR, "_app.json")
SIM = False
LOCK = threading.Lock()        # one thing talks to the meter at a time
PAIR_CODE = f"{secrets.randbelow(10000):04d}"   # shown in the Mac app; typed on the iPhone once


# ======================================================================== settings & state

def load_settings():
    os.makedirs(APP_DIR, exist_ok=True)
    for _ in range(5):
        if not os.path.exists(SETTINGS):
            break
        try:
            with open(SETTINGS) as f:
                return json.load(f)
        except (ValueError, OSError):
            time.sleep(0.05)            # caught it mid-write (older copies wrote in place); try again
    return {"tvs": {}, "spotread_args": "-y n"}


def save_settings(s):
    T.write_json_atomic(SETTINGS, s)


def tv_key(name):
    return name + ("-sim" if SIM else "")


def state_for(name, hdr):
    path = T.state_path(tv_key(name), hdr)
    if os.path.exists(path):
        with open(path) as f:
            st = json.load(f)
        if st.get("version", 1) < T.STATE_VERSION:
            return path, None
        return path, st
    return path, {"version": T.STATE_VERSION, "rounds": [], "sens": {}}


def discover_tvs(settings):
    """TVs from app settings plus any history files the terminal tool created."""
    names = set(settings["tvs"])
    known = {re.sub(r"[^A-Za-z0-9_-]+", "_", n) for n in names}
    if os.path.isdir(APP_DIR):
        for fn in os.listdir(APP_DIR):
            m = re.match(r"(.+)-(sdr|hdr)\.json$", fn)
            if m and not fn.startswith("_"):
                n = m.group(1)
                if SIM and n.endswith("-sim"):
                    n = n[:-4]
                elif SIM or n.endswith("-sim"):
                    continue
                # Dolby Vision / HDR10+ files are a known TV's own extra modes ("<tv>-dv-hdr.json"), not new TVs
                if any(n.endswith(suf) and n[:-len(suf)] in known for suf in ("-dv", "-hdr10p", "-hgig")):
                    continue
                if n not in known:
                    names.add(n)
    for n in names:
        settings["tvs"].setdefault(n, {"points": 20, "cms": "samsung"})
    return sorted(names, key=str.lower)


# ======================================================================== JSON views of engine data

def tv_gamma(name):
    """The SDR target gamma chosen for this TV profile: 2.4 (BT.1886, dark room) unless set to 2.2."""
    try:
        return float(load_settings()["tvs"].get(name, {}).get("gamma", 2.4))
    except (TypeError, ValueError):
        return 2.4


def tint_only(mode):
    """Dolby Vision: the TV's DV display mapping sets the brightness, so only the tint is judged."""
    return mode == "dv"


def report_json(rep, hdr):
    if not rep:
        return None
    greys = [{"id": g["id"], "name": g["name"], "level": g["level"], "Y": g["Y"], "targetY": g["targetY"],
              "bal": g["bal"], "de": g["de"], "clipped": g.get("clipped", False),
              "low_conf": g["Y"] < LOW_CONF_Y,          # near the meter's floor: info only, not in the scores
              "uv": T.upvp(*T.xyz_to_xy(*g["XYZ"]))} for g in rep["greys"]]
    judged = dict(rep, greys=[g for g in rep["greys"] if g["Y"] >= LOW_CONF_Y])
    cols = [{"name": c["name"], "de": c["de"], "sat": c["sat"], "hue": c["hue"], "lum": c["lum"],
             "uv": T.upvp(*c["xy"]), "tuv": T.upvp(*c["txy"])} for c in rep["colours"]]
    gamma = None
    if not hdr and rep.get("white"):
        gs = [math.log(g["Y"] / rep["white"][1]) / math.log(g.get("sig", g["level"]))
              for g in rep["greys"] if 0.1 <= g["level"] <= 0.9 and g["Y"] > 0]
        gamma = sum(gs) / len(gs) if gs else None
    white_uv = T.upvp(*T.xyz_to_xy(*rep["white"])) if rep.get("white") else None
    pq_track = None
    if hdr:
        trk = [g["Y"] / g["targetY"] - 1 for g in rep["greys"] if g["targetY"] < 300 and g["targetY"] > 0]
        pq_track = 100 * sum(trk) / len(trk) if trk else None
    return {"greys": greys, "colours": cols, "gamma": gamma, "drift": rep.get("drift"), "pq_track": pq_track,
            "warnings": rep["warnings"], "grey_avg": T.grey_avg(judged, hdr) if judged["greys"] else None,
            "colour_avg": T.colour_avg(rep) if rep["colours"] else None,
            "white_Y": rep["white"][1] if rep.get("white") else None, "white_uv": white_uv,
            "d65_uv": T.upvp(*T.D65), "tint_only": rep.get("tint_only", False)}


def tv_view(name, hdr):
    settings = load_settings()
    path, st = state_for(name, hdr)
    if st is None:
        return {"name": name, "hdr": hdr, "old": True}
    rounds = []
    for i, r in enumerate(st["rounds"]):
        rep = T.analyse(r["meas"], hdr)
        rounds.append({"n": i + 1, "time": r.get("time"), "kind": r.get("kind"), "applied": bool(r.get("applied")),
                       "grey": T.grey_avg(rep, hdr) if rep["greys"] else None,
                       "colour": T.colour_avg(rep) if rep["colours"] else None})
    last = prev = None
    if st["rounds"]:
        last = report_json(T.analyse(st["rounds"][-1]["meas"], hdr), hdr)
    if len(st["rounds"]) >= 2:
        prev = report_json(T.analyse(st["rounds"][-2]["meas"], hdr), hdr)
    cfg = settings["tvs"].get(name, {"points": 20, "cms": "samsung"})
    model, prof = profile_and_model(PHONE.model)
    return {"name": name, "hdr": hdr, "rounds": rounds, "last": last, "prev": prev,
            "camera": profile_summary(prof, model, name),
            "pending": st.get("pending"), "settings": cfg,
            "video": "tvcal_auto_HDR.mp4" if hdr else "tvcal_auto_SDR.mp4",
            "video_len": T.video_length(hdr)}


# ======================================================================== per-TV folder: readable log + export

def tv_folder(name):
    safe = re.sub(r"[^A-Za-z0-9 _-]+", "_", name).strip() or "TV"
    d = os.path.join(APP_DIR, "TVs", safe + (" (demo)" if SIM else ""))
    os.makedirs(d, exist_ok=True)
    return d


def tv_files(name):
    """Every data file that belongs to one TV name: one per signal mode (SDR, HDR10, HDR10+, DV)."""
    return sorted({T.state_path(guide_key(name, m), MODES[m]) for m in MODES})


def tv_busy(name):
    return (JOB.phase in ("starting", "waiting", "measuring") and JOB.tv == name) or (GUIDE.on and GUIDE.tv == name)


def rename_tv(old, new):
    s = load_settings()
    if old not in s["tvs"]:
        return "That TV isn't in the list."
    if new in s["tvs"]:
        return f"There's already a TV called {new}."
    if tv_busy(old):
        return "Stop the measurement on this TV first."
    pairs = list(zip(tv_files(old), tv_files(new)))
    old_dir = os.path.join(APP_DIR, "TVs", os.path.basename(tv_folder(old)))
    new_dir = os.path.join(APP_DIR, "TVs", re.sub(r"[^A-Za-z0-9 _-]+", "_", new).strip() + (" (demo)" if SIM else ""))
    clash = [b for a, b in pairs if os.path.exists(a) and os.path.exists(b)]
    if clash or (os.path.isdir(new_dir) and os.listdir(new_dir) and os.path.normcase(new_dir) != os.path.normcase(old_dir)):
        return f"Files for the name {new} already exist. Pick another name."
    for a, b in pairs:
        if os.path.exists(a) and os.path.normcase(a) != os.path.normcase(b):
            os.replace(a, b)
    if os.path.normcase(old_dir) != os.path.normcase(new_dir):
        if os.path.isdir(new_dir):
            os.rmdir(new_dir)               # empty: made by tv_folder() on an earlier look-up
        os.replace(old_dir, new_dir)
    s["tvs"][new] = s["tvs"].pop(old)
    save_settings(s)
    return None


def delete_tv(name):
    """Move the TV's files to ~/tvcal/deleted/<name> <time>/ (nothing is erased) and drop it from the list."""
    s = load_settings()
    if name not in s["tvs"]:
        return "That TV isn't in the list."
    if tv_busy(name):
        return "Stop the measurement on this TV first."
    dest = os.path.join(APP_DIR, "deleted", re.sub(r"[^A-Za-z0-9 _-]+", "_", name).strip()
                        + datetime.now().strftime(" %Y%m%d-%H%M%S"))
    os.makedirs(dest, exist_ok=True)
    for p in tv_files(name):
        if os.path.exists(p):
            os.replace(p, os.path.join(dest, os.path.basename(p)))
    d = tv_folder(name)
    os.replace(d, os.path.join(dest, "log folder"))
    with open(os.path.join(dest, "settings.json"), "w") as f:
        json.dump({name: s["tvs"][name]}, f, indent=1)
    del s["tvs"][name]
    save_settings(s)
    return None


def _append(name, text):
    with open(os.path.join(tv_folder(name), "log.md"), "a", encoding="utf-8") as f:
        f.write(text)


def _changes_md(changes):
    if not changes:
        return "  (none)\n"
    lines = []
    for k in sorted(changes):
        parts = k.split(":")
        if parts[0] in ("gain", "offset"):
            label = f"White Balance 2 Point  {parts[1]}-{parts[0].title()}"
        elif parts[0] == "p20":
            label = f"White Balance 20 Point  interval {int(parts[2]) // 5} ({parts[2]}%)  {parts[1]}"
        elif parts[0] == "cms":
            label = f"Color Space  {parts[1].title()}  {parts[2]} slider"
        elif parts[0] == "hsl":
            label = f"Color Management  {parts[1].title()}  {dict(hue='Hue', sat='Saturation', lum='Brightness')[parts[2]]}"
        else:
            label = k
        lines.append(f"  - {label}: {changes[k]:+d}")
    return "\n".join(lines) + "\n"


def log_round(name, hdr, rnd, plan, n, discarded=False):
    try:
        rep = plan["rep"]
        setup = rnd.get("setup", {})
        out = [f"\n## {'HDR' if hdr else 'SDR'} round {n}  ({rnd.get('time', '')})"
               + ("  - NOT KEPT" if discarded else "") + "\n",
               f"Patterns: {setup.get('source', '?')}   Meter: {setup.get('meter', '?')}"
               + (f" ({setup.get('phone')})" if setup.get("phone") else "") + "\n"]
        if rep.get("greys"):
            out.append(f"Average greyscale dE {T.grey_avg(rep, hdr):.2f}, colour dE {T.colour_avg(rep):.2f}"
                       + (f", white {rep['white'][1]:.1f} cd/m²" if rep.get("white") else "")
                       + (f", drift {rep['drift']:+.1f}%" if rep.get("drift") is not None else "") + "\n\n")
            out.append("| step | cd/m² | target | R | G | B | dE | x | y |\n|---|---|---|---|---|---|---|---|---|\n")
            for g in rep["greys"]:
                x, y = T.xyz_to_xy(*g["XYZ"])
                out.append(f"| {g['name']} | {g['Y']:.2f} | {g['targetY']:.2f} | {g['bal'][0] * 100:.1f} | "
                           f"{g['bal'][1] * 100:.1f} | {g['bal'][2] * 100:.1f} | {g['de']:.2f} | {x:.4f} | {y:.4f} |\n")
            out.append("\n| colour | dE | saturation | hue | brightness |\n|---|---|---|---|---|\n")
            for c in rep["colours"]:
                out.append(f"| {c['name'].title()} | {c['de']:.2f} | {c['sat']:+.1f}% | {c['hue']:+.1f}° | {c['lum']:+.1f}% |\n")
        for w in rep.get("warnings", []):
            out.append(f"\nWarning: {w}\n")
        if plan.get("message"):
            out.append(f"\n{plan['message']}\n")
        if plan.get("changes"):
            out.append(f"\nAsked for ({plan.get('kind')}): {plan.get('title', '')}\n" + _changes_md(plan["changes"]))
        if plan.get("done"):
            out.append("\nResult: on target / nothing more to change.\n")
        _append(name, "".join(out))
    except Exception as e:      # logging must never break a round
        print("log_round failed:", e)


def log_confirm(name, hdr, n, plan, ok):
    _append(name, f"\n{'SDR' if not hdr else 'HDR'} round {n}: changes "
                  f"{'MADE on the TV' if ok else 'SKIPPED (not recorded)'} at {datetime.now():%Y-%m-%d %H:%M}\n")


def log_bridge(name, pairs, fit, model):
    out = [f"\n## Taught the iPhone camera ({model}) {datetime.now():%Y-%m-%d %H:%M}\n",
           f"Average dE vs the meter {fit['de_avg']:.2f}, worst {fit['de_max']:.2f}, {fit['n']} patches\n\n",
           "| patch | cd/m² | x | y | camera dE |\n|---|---|---|---|---|\n"]
    for p, de in zip(pairs, fit["des"]):
        out.append(f"| {p['name']} | {p['Y']:.2f} | {p['x']:.4f} | {p['y']:.4f} | {de:.2f} |\n")
    _append(name, "".join(out))


def export_tv(name):
    """One file with everything about this TV, to share for troubleshooting."""
    data = {"exported": datetime.now().isoformat(timespec="seconds"), "tv": name,
            "settings": load_settings().get("tvs", {}).get(name),
            "camera_profiles": {m: profile_summary(p, m, name) for m, p in load_profiles().items()},
            "history": {}}
    for hdr in (False, True):
        path, st = state_for(name, hdr)
        if st and st.get("rounds"):
            data["history"]["hdr" if hdr else "sdr"] = {k: v for k, v in st.items() if k != "sim"}
    # the guided Before/After checks: the analysed tables (as the page shows them) and the raw readings
    data["guided"] = {}
    for mode in MODES:
        path, st = guide_state(name, mode)
        if st["guided"] or st.get("checks") or st.get("extremes") or st.get("clip"):
            hdr = MODES[mode]
            data["guided"][mode] = {"target_gamma": tv_gamma(name) if mode == "sdr" else None,
                                    "sessions": guide_view(name, mode)["sessions"], "raw": st["guided"],
                                    "checks": [{"time": c["time"], "report": report_json(
                                        T.analyse(c["meas"], hdr, tv_gamma(name), tint_only(mode)), hdr),
                                        "raw": c["meas"]} for c in st.get("checks", [])],
                                    "peak_and_lowest": [dict(extreme_view(e), file=T.pack_file(mode, e["pid"]), XYZ=e["XYZ"])
                                                        for e in st.get("extremes", [])],
                                    "hgig_clip": [dict(clip_view(c), raw=c["meas"]) for c in st.get("clip", [])]}
    fn =os.path.join(tv_folder(name), f"{name} export {datetime.now():%Y-%m-%d %H%M}.json")
    with open(fn, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1)
    return fn


def reveal(path):
    if sys.platform == "darwin":
        subprocess.Popen(["open", "-R", path] if os.path.isfile(path) else ["open", path])
    elif os.name == "nt":
        subprocess.Popen(["explorer", "/select,", path] if os.path.isfile(path) else ["explorer", path])


# ======================================================================== the iPhone (pattern player + remote)

class Phone:
    """One paired iPhone. It polls for the pattern to show (and confirms when it's on the TV) and for
    camera readings to take. Several can be connected at once (training profiles side by side)."""

    def __init__(self, token=""):
        self.token = token
        self.first_seen = 0.0
        self.seq = 0
        self.pattern = {"kind": "black"}
        self.shown = None          # the patch dict the phone last confirmed
        self.ack = 0
        self.last_seen = 0.0
        self.device = ""
        self.external = False
        self.ext_name = ""
        self.cv = threading.Condition()
        self.bad_codes = 0
        # Camera reading requests. Starts from the clock so it keeps rising across restarts of this app:
        # a phone ignores request numbers it has already answered.
        self.mseq = int(time.time()) - 1_700_000_000
        self.waiting = set()
        self.results = {}
        self.cam_ready = False
        self.model = ""

    def connected(self):
        return time.time() - self.last_seen < 3.0

    def status(self):
        return {"connected": self.connected(), "device": self.device, "external": self.external,
                "ext_name": self.ext_name, "code": PAIR_CODE,
                "camera": self.connected() and self.cam_ready, "model": self.model,
                "paired": bool(load_settings().get("phones")), "host": socket.gethostname(), "ip": lan_ip(),
                "port": PORT}

    def set(self, pattern, patch=None):
        with self.cv:
            self.seq += 1
            self.pattern = pattern
            self._pending_patch = patch
            return self.seq

    def show_patch(self, p, timeout=12.0, mode=None):
        """Put a patch on the TV and wait for the phone to confirm it's showing."""
        mode = mode or ("hdr10" if "nits" in p else "sdr")
        if SIM and not self.connected():          # demo without a phone: pretend it showed it
            self.set(patch_pattern(p, mode), p)
            self.shown = p
            return
        seq = self.set(patch_pattern(p, mode), p)
        with self.cv:
            ok = self.cv.wait_for(lambda: self.ack >= seq, timeout=timeout)
        if not ok:
            raise RuntimeError("The iPhone stopped responding. Keep the TV Calibrator app open on the "
                               "phone, with the screen on.")
        self.shown = p

    def ask(self):
        """Ask the phone's camera for a reading; returns the request number for `collect`. Several
        phones asked one after another measure at the same time."""
        if SIM and not self.connected():
            return None
        with self.cv:
            self.mseq += 1
            self.waiting.add(self.mseq)
            return self.mseq

    def collect(self, seq, timeout=25.0):
        """The reply to `ask` (camera RGB, exposure...)."""
        if seq is None:
            return sim_camera_reading()
        with self.cv:
            ok = self.cv.wait_for(lambda: seq in self.results, timeout=timeout)
            self.waiting.discard(seq)
            if not ok:
                raise RuntimeError("The iPhone camera didn't answer. Keep TV Cal Lab open on the phone "
                                   "with the camera running.")
            return self.results.pop(seq)

    def has(self, seq):
        """Has the reply to `ask` arrived? (The demo answers at once.)"""
        if seq is None:
            return True
        with self.cv:
            return seq in self.results

    def request_reading(self, timeout=25.0):
        """Ask the phone's camera for one reading and wait for it."""
        return self.collect(self.ask(), timeout)

    def deliver(self, seq, data):
        with self.cv:
            if seq in self.waiting:              # a late or unasked-for reading is dropped
                self.results[seq] = data
                self.cv.notify_all()

    def view(self):
        """For the Mac's lists of phones."""
        prof = load_profiles().get(self.model) if self.model else None
        return {"key": self.token, "device": self.device, "model": self.model,
                "label": model_label(self.model, prof), "connected": self.connected(),
                "camera": self.connected() and self.cam_ready, "external": self.external,
                "profile": profile_summary(prof, self.model) if prof and prof.get("M") else None}

    def acknowledge(self, seq):
        with self.cv:
            if seq > self.ack:
                self.ack = seq
            self.cv.notify_all()


MODES = {"sdr": False, "hdr10": True, "hdr10p": True, "dv": True, "hgig": True}   # hgig: HDR10 in game mode

from lg_tv import LGPatterns          # noqa: E402  LG TV built-in patterns (display only)
LG = LGPatterns(lambda: load_settings())

SYNC_PIDS = {"QUICK", "FINDER", "CLIPFIND"}     # these carry their own sync: measuring can start at once
AUTOPLAY_SETTLE = 8.0      # s after the TV starts fetching a file: HDR/DV handshake and the player's info bar (about 7 s)
AUTOPLAY_REUSE = 480       # s: a file launched less than this ago is still playing (files run 10 minutes)
BLACK_GAP = 5.0            # s of black before each pattern (owner 2026-12-06: less heat swing between patterns)
BLACK_FILE = {"dv": "DV/DV-90-Black.mp4", "sdr": "SDR/SDR-90-Black.mp4", "hdr10": "HDR10/HDR10-90-Black.mp4"}
# (HDR10+ has no black file; HGiG plays from the Shield)


class AutoPlay:
    """Optional: the laptop starts each pattern video on an LG TV itself (lg_play.py: the TV's media player
    app only, playback only). Off by default; any failure leaves the app's 'play this file' instructions."""

    def __init__(self):
        self.loop = None
        self.player = None
        self.srv = None
        self.lock = threading.Lock()
        self.state = {"phase": "off"}
        self.gen = 0

    def enabled(self):
        s = load_settings()
        return bool(s.get("autoplay")) and bool(s.get("lg_ip")) and pattern_source() == "video" and not SIM

    def view(self):
        st = dict(self.state)
        st["on"] = self.enabled()
        if st.get("phase") == "settling" and time.time() >= st.get("ready_at", 0):
            st["phase"] = "playing"
        return st

    def hold_until(self, pid):
        """Live readings for pid count only after this time (0: no hold)."""
        st = self.state
        if not self.enabled() or st.get("pid") != pid or st.get("phase") in ("off", "error"):
            return 0
        if st.get("phase") == "starting":
            return float("inf")
        return st.get("ready_at", 0)

    def _ensure(self, tv_ip):
        import asyncio
        import lg_play as LP
        if self.loop is None:
            self.loop = asyncio.new_event_loop()
            threading.Thread(target=self.loop.run_forever, daemon=True).start()
        LP.Handler.allowed_ip = tv_ip
        if self.srv is None or self.srv_ip != tv_ip:
            if self.srv:
                self.srv.shutdown()
            self.srv_ip = tv_ip
            self.me = LP.lan_ip_towards(tv_ip)
            self.srv = LP.start_server(self.me)
        if self.player is None or self.player.tv_ip != tv_ip:
            self.player = LP.Player(tv_ip)
        return LP

    def _run(self, coro, timeout=60):
        import asyncio
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    def play(self, mode, pid, restart=False):
        """Start the file for pid (in the background). restart: always from the start (sync files)."""
        if not self.enabled() or mode == "hgig":       # HGiG: the Shield plays the files, not the TV's player
            return
        fn = T.pack_file(mode, pid)
        if not fn:
            return
        st = self.state
        if (not restart and st.get("file") == fn and st.get("phase") in ("starting", "settling", "playing")
                and time.time() - st.get("t", 0) < AUTOPLAY_REUSE):
            return
        self.gen += 1
        gen = self.gen
        self.state = {"phase": "starting", "pid": pid, "file": fn, "t": time.time()}
        threading.Thread(target=self._play, args=(gen, mode, pid, fn), daemon=True).start()

    def _play(self, gen, mode, pid, fn):
        try:
            with self.lock:
                if gen != self.gen:
                    return
                ip = load_settings().get("lg_ip", "")
                LP = self._ensure(ip)
                folder = {"SDR": "SDR", "HDR10": "HDR10", "Dolby Vision": "DV"}.get(T.PACK_FOLDER[mode])
                rel = fn
                if "/" in fn:                       # e.g. CalMAN-Win20/<name>: a folder next to the format's own
                    sub, rel = fn.split("/", 1)
                    folder = {("SDR", "CalMAN-Win20"): "SDR-CalMAN", ("HDR10", "CalMAN-Win20"): "HDR10-CalMAN"}.get((folder, sub))
                if not folder or not LP.resolve(f"/{folder}/{rel}.mp4"):
                    raise RuntimeError(f"{rel}.mp4 isn't in the laptop's copy of the pattern videos")
                url, title = LP.file_url(self.me, self.srv.server_address[1], f"{folder}/{rel}.mp4")
                url += f"?t={int(time.time() * 1000)}"      # a new address each time: the TV resumes one it has played before
                if self.player.client is None or not self.player.client.connection:
                    self.player.client = None
                    self._run(self.player.connect())
                blk = BLACK_FILE.get(mode)
                if blk and pid not in SYNC_PIDS and LP.resolve("/" + blk):
                    b_url, b_title = LP.file_url(self.me, self.srv.server_address[1], blk)
                    self._run(self.player.launch_media_app(b_url + f"?t={int(time.time() * 1000)}", b_title), 20)
                    time.sleep(BLACK_GAP)
                    if gen != self.gen:
                        return
                n0 = len(LP.Handler.log)
                t0 = time.time()
                self._run(self.player.launch_media_app(url, title), 20)
            while time.time() - t0 < 20 and gen == self.gen:
                hits = [x for x in LP.Handler.log[n0:] if x[1] == "GET"]
                if hits:
                    self.state = {"phase": "settling", "pid": pid, "file": fn, "t": t0,
                                  "get_after": round(hits[0][0] - t0, 1),
                                  "ready_at": (hits[0][0] if pid in SYNC_PIDS else hits[0][0] + AUTOPLAY_SETTLE)}
                    print(f"autoplay: {fn} started, TV fetched it after {hits[0][0] - t0:.1f}s", flush=True)
                    return
                time.sleep(0.2)
            if gen == self.gen:
                raise RuntimeError("the TV didn't start the file within 20 seconds")
        except Exception as e:
            if self.player:
                self.player.client = None
            if gen == self.gen:
                why = str(e) or e.__class__.__name__
                if "pair" in why.lower():
                    why = "the TV didn't allow the connection (accept the prompt on the TV)"
                self.state = {"phase": "error", "pid": pid, "file": fn, "t": time.time(), "error": why}
                print(f"autoplay: {fn} failed: {why}", flush=True)

    def stop(self):
        self.gen += 1
        self.state = {"phase": "off"}
        ip = load_settings().get("lg_ip", "")
        if not ip or SIM:
            return None
        try:
            with self.lock:
                self._ensure(ip)
                if self.player.client is None or not self.player.client.connection:
                    self.player.client = None
                    self._run(self.player.connect(), 30)
                self._run(self.player.close_media_app(), 10)
        except Exception as e:
            if self.player:
                self.player.client = None
            return str(e) or e.__class__.__name__
        return None


AUTO = AutoPlay()
LAST_MEASURE = {}


def start_measure(kind, name, mode, arg):
    """Start a sync-based measurement (quick check, point finder, clip finder) and, with auto-play,
    its file from the beginning. Remembered so 'Restart measuring' can run the same one again."""
    fn, pid = {"quick": (run_quick, "QUICK"), "finder": (run_finder, "FINDER"),
               "clip": (run_clipfinder, "CLIPFIND")}[kind]
    args = (name, mode) if kind == "clip" else (name, mode, arg)
    th = threading.Thread(target=fn, args=args, daemon=True)
    th.start()
    LAST_MEASURE.clear()
    LAST_MEASURE.update(kind=kind, name=name, mode=mode, arg=arg, thread=th)
    AUTO.play(mode, pid, restart=True)


def display(source=None):
    """Whatever puts patterns on the TV for the current source: the LG TV itself, or the iPhone."""
    if SIM:
        return PHONE              # the demo has no TV: the pretend iPhone path stands in
    return LG if (source or pattern_source()) == "lg" else PHONE


def patch_pattern(p, mode="sdr"):
    """What the phone should put on the TV. SDR: drawn directly. HDR10 / Dolby Vision: a short
    looping clip (so the TV gets a real HDR or Dolby Vision signal). Always the same centred window."""
    if mode in ("hdr10p", "hgig"):
        mode = "hdr10"
    if mode in ("hdr10", "dv") and "nits" in p:
        return {"kind": "clip", "url": f"/clips/{mode}/{p['id']}.mp4", "name": p["name"], "hdr": True,
                "mode": mode}
    if "sig" in p:
        return {"kind": "patch", "rgb": list(p["sig"]), "window": 0.1, "name": p["name"]}
    return {"kind": "black"}


# Marketing names for the model identifiers the phones report (a profile's own name wins).
MODEL_NAMES = {
    "iPhone15,2": "iPhone 14 Pro", "iPhone15,3": "iPhone 14 Pro Max", "iPhone15,4": "iPhone 15",
    "iPhone15,5": "iPhone 15 Plus", "iPhone16,1": "iPhone 15 Pro", "iPhone16,2": "iPhone 15 Pro Max",
    "iPhone17,1": "iPhone 16 Pro", "iPhone17,2": "iPhone 16 Pro Max", "iPhone17,3": "iPhone 16",
    "iPhone17,4": "iPhone 16 Plus", "iPhone17,5": "iPhone 16e", "iPhone18,1": "iPhone 17 Pro",
    "iPhone18,2": "iPhone 17 Pro Max", "iPhone18,3": "iPhone 17", "iPhone18,4": "iPhone Air",
    "iPhone19,2": "iPhone 18 Pro",
}


def model_label(model, prof=None):
    return (prof or {}).get("name") or MODEL_NAMES.get(model or "", model or "iPhone")


PHONES = {}                       # pairing token -> Phone
PHONES_LOCK = threading.Lock()


def phone_for(token):
    with PHONES_LOCK:
        p = PHONES.get(token)
        if p is None:
            p = PHONES[token] = Phone(token)
        return p


def connected_phones():
    with PHONES_LOCK:
        ps = list(PHONES.values())
    return sorted([p for p in ps if p.connected()], key=lambda p: p.first_seen)


class PrimaryPhone:
    """The phone the one-phone features use (pattern player on the TV, live camera meter, automatic
    rounds): one with a TV attached, else the first to connect. Reads and writes go to that phone."""
    _idle = Phone()

    def _pick(self):
        ps = connected_phones()
        for p in ps:
            if p.external:
                return p
        if ps:
            return ps[0]
        with PHONES_LOCK:
            seen = list(PHONES.values())
        return max(seen, key=lambda p: p.last_seen) if seen else PrimaryPhone._idle

    def __getattr__(self, k):
        return getattr(self._pick(), k)

    def __setattr__(self, k, v):
        setattr(self._pick(), k, v)


PHONE = PrimaryPhone()


def training_phones():
    """The phones that measure when training: every connected phone with its camera running (in the
    demo without a phone, a pretend one)."""
    ps = [p for p in connected_phones() if p.cam_ready]
    if not ps and SIM:
        ps = [PHONE]
    return ps


def lan_ip():
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))      # no packet is sent; just picks the LAN interface
            return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"


class Bonjour:
    """Advertise the app on the local network so the iPhone can find it (macOS's built-in dns-sd)."""

    def __init__(self):
        self.proc = None

    def start(self, port):
        if not shutil.which("dns-sd"):
            return
        name = f"tvcal on {socket.gethostname().split('.')[0]}"
        try:
            host = socket.gethostname().split(".")[0] + ".local"
            self.proc = subprocess.Popen(["dns-sd", "-R", name, "_tvcal._tcp", "local", str(port),
                                          f"ip={lan_ip()}", f"port={port}", f"host={host}"],
                                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            self.proc = None

    def stop(self):
        if self.proc:
            self.proc.terminate()
            self.proc = None

    def watch(self, port):
        """If the Mac moves to another network, advertise the new address."""
        last = lan_ip()
        while True:
            time.sleep(10)
            now = lan_ip()
            if now != last:
                print(f"Network address changed: {last} -> {now}")
                last = now
                self.stop()
                self.start(port)


BONJOUR = Bonjour()


# ---- the iPhone camera as a meter

SIM_TV = None                     # demo mode: the simulated TV being measured
SIM_CAM = [[0.020, 0.010, 0.002], [0.006, 0.026, 0.004], [0.001, 0.004, 0.030]]   # pretend sensor response


def sim_camera_reading():
    """Demo mode: what a camera with a made-up spectral response would report."""
    p = PHONE.shown
    if SIM_TV is None or p is None:
        return {"ok": False, "error": "nothing on screen"}
    XYZ = SIM_TV.render(p)
    inv = [list(r) for r in zip(*[T.solve3(SIM_CAM, e) for e in ((1, 0, 0), (0, 1, 0), (0, 0, 1))])]
    rgb = T.matvec(SIM_CAM, XYZ)
    # small colour-dependent error a real camera would have (sensor isn't a perfect colorimeter)
    rgb = [rgb[0] * (1 + 0.02 * (XYZ[2] / max(XYZ[1], 1e-6) - 1.08)), rgb[1], rgb[2]]
    rgb = [v * (1 + random.gauss(0, 0.004)) for v in rgb]
    time.sleep(0.4)
    return {"ok": True, "rgb": rgb, "duration": 1 / 250, "uneven": 0.01, "peak": 0.4,
            "iso": 32, "format": "4032x3024 grb4", "lens": "Back Camera"}


class PhoneMeter:
    """Same interface as SpotreadMeter, but the reading comes from the iPhone camera,
    converted to XYZ with the bridge matrix learned against the Display Plus HL."""

    def __init__(self, M, camera=None):
        self.M = M
        self.camera = camera or {}
        self.mode = "iphone"

    def now(self):
        return time.monotonic()

    def sleep(self, s):
        if s > 0:
            time.sleep(s)

    def read(self):
        t0 = self.now()
        try:
            r = PHONE.request_reading()
        except RuntimeError:
            return t0, self.now(), None
        if not r.get("ok"):
            return t0, self.now(), None
        diffs = settings_mismatch(self.camera, cam_settings(r))
        if diffs:
            raise RuntimeError("The iPhone camera is running with different settings than its profile was "
                               f"trained with ({'; '.join(diffs)}). This usually follows an iOS update. Train the "
                               "camera again (Camera profiles page: remove the old sessions first).")
        return t0, self.now(), tuple(T.matvec(self.M, r["rgb"]))


PROFILES = os.path.join(APP_DIR, "camera_profiles.json")
PROFILE_DIR = os.path.join(APP_DIR, "Camera profiles")


def load_profiles():
    os.makedirs(APP_DIR, exist_ok=True)
    if os.path.exists(PROFILES):
        with open(PROFILES) as f:
            return json.load(f)
    return {}


def save_profiles(p):
    with open(PROFILES, "w") as f:
        json.dump(p, f, indent=1)


def _fit(weighted_pairs):
    """Least-squares 3x3 matrix camera RGB -> meter XYZ. Each pair carries a weight; errors are
    relative, so a dim grey counts as much as a bright white."""
    M = []
    for r in range(3):
        A = [[0.0] * 3 for _ in range(3)]
        b = [0.0] * 3
        for c, X, w0 in weighted_pairs:
            w = w0 / max(X[1], 1e-6) ** 2
            for i in range(3):
                b[i] += w * c[i] * X[r]
                for j in range(3):
                    A[i][j] += w * c[i] * c[j]
        M.append(T.solve3(A, b))
    return M


def _des(M, pairs):
    Yw = max(X[1] for c, X in pairs)
    Wn = T.xyY_to_XYZ(*T.D65, Yw)
    return [T.de2000(T.xyz_to_lab(T.matvec(M, c), Wn), T.xyz_to_lab(X, Wn)) for c, X in pairs]


PANELS = {   # the kinds of screen; one camera conversion each (the iPhone app has the same list)
    "woled": "OLED", "qdoled": "QD-OLED", "qdlcd": "Quantum dot LED / mini-LED", "lcd": "LED (LCD)",
    "rgbled": "Micro RGB / RGB mini-LED", "plasma": "Plasma",
}


def tv_panels():
    return {tv: cfg.get("panel") for tv, cfg in load_settings().get("tvs", {}).items()}


NEUTRAL_R = 0.04      # x,y distance from D65 within which the neutral conversion takes over


def _fit_neutral(weighted_pairs):
    """A second conversion from the greys and near-greys only. On a WOLED TV the white subpixel joins in
    for greys, so their light differs from the colours' and one matrix can't fit both (greys were 2.9 dE
    off; this brings them to 0.5). Nil without enough near-greys."""
    near = [(c, X, w) for c, X, w in weighted_pairs if X[1] > 0 and
            math.dist(T.xyz_to_xy(*X), (0.3127, 0.3290)) < NEUTRAL_R]
    return _fit(near) if len(near) >= 8 else None


def _blend(M, Mn, c):
    """The conversion for one reading: the neutral one near grey, the colour one away from it, and a mix
    between (decided by where the colour conversion puts the reading)."""
    if not Mn:
        return M
    X = T.matvec(M, c)
    if X[1] <= 0 or sum(X) <= 0:
        return M
    d = math.dist(T.xyz_to_xy(*X), (0.3127, 0.3290))
    w = min(1.0, max(0.0, (d - NEUTRAL_R / 2) / (NEUTRAL_R / 2)))
    return [[(1 - w) * Mn[i][j] + w * M[i][j] for j in range(3)] for i in range(3)]


def _des2(M, Mn, pairs):
    """Like _des, with the neutral conversion blended in."""
    Yw = max(X[1] for c, X in pairs)
    Wn = T.xyY_to_XYZ(*T.D65, Yw)
    return [T.de2000(T.xyz_to_lab(T.matvec(_blend(M, Mn, c), c), Wn), T.xyz_to_lab(X, Wn)) for c, X in pairs]


def refit_profile(prof):
    """This iPhone model's conversions from every training session: one per kind of screen (a TV's panel
    type, set on the Train page), plus a general one for screens of an unknown kind. Screens make white
    from different mixes of light, so one conversion can't serve them all (an iPhone trained on a quantum
    dot mini-LED read a micro RGB TV about 11 dE off). Each TV counts equally, however many sessions it
    has. With two TVs of the same kind, it also estimates accuracy on a third, by leaving each out."""
    sessions = [x for x in prof.get("sessions", []) if len(x.get("pairs", [])) >= 6]
    if not sessions:
        prof.pop("M", None)
        prof.pop("panels", None)
        prof["stats"] = {}
        return prof
    per_tv = {}
    for sess in sessions:
        per_tv.setdefault(sess["tv"], []).extend(sess["pairs"])
    known = tv_panels()
    panel_of = {}
    for tv in per_tv:
        panel_of[tv] = next((x.get("panel") for x in sessions if x["tv"] == tv and x.get("panel")), None) \
            or known.get(tv)

    def weighted(tvs):
        out = []
        for tv in tvs:
            pairs = per_tv[tv]
            out += [(c, X, 1.0 / len(pairs)) for c, X in pairs]
        return out

    # Drop readings that clearly don't belong (a frame of the player's menu after the video ended, the
    # phone bumped): fit each kind of screen, leave out pairs far worse than the rest of their TV, refit.
    dropped = 0
    for pn in set(panel_of.values()):
        tvs = [tv for tv in per_tv if panel_of[tv] == pn]
        M0 = _fit(weighted(tvs))
        for tv in tvs:
            d = _des(M0, per_tv[tv])
            lim = max(6.0, 4 * sorted(d)[len(d) // 2])
            keep = [pr for pr, e in zip(per_tv[tv], d) if e <= lim]
            if len(keep) >= 6:
                dropped += len(per_tv[tv]) - len(keep)
                per_tv[tv] = keep

    prof["M"] = _fit(weighted(per_tv))                   # general: any screen of an unknown kind
    panels = {}
    for pn in sorted({p for p in panel_of.values() if p}):
        tvs = sorted(tv for tv in per_tv if panel_of[tv] == pn)
        M = _fit(weighted(tvs))
        Mn = _fit_neutral(weighted(tvs))
        per = {tv: _des2(M, Mn, per_tv[tv]) for tv in tvs}
        entry = {"M": M, "Mn": Mn, "tvs": tvs, "de_avg": sum(sum(d) / len(d) for d in per.values()) / len(per),
                 "unseen": None}
        if len(tvs) >= 2:
            loo = []
            for tv in tvs:
                rest = weighted([t for t in tvs if t != tv])
                loo += _des2(_fit(rest), _fit_neutral(rest), per_tv[tv])
            entry["unseen"] = sum(loo) / len(loo)
        panels[pn] = entry
    prof["panels"] = panels

    stats = {"tvs": {}, "unseen": None, "dropped": dropped}
    for tv, pairs in per_tv.items():
        pe = panels.get(panel_of[tv])
        d = _des2(pe["M"], pe["Mn"], pairs) if pe else _des(prof["M"], pairs)
        stats["tvs"][tv] = {"de_avg": sum(d) / len(d), "de_max": max(d), "n": len(pairs), "panel": panel_of[tv]}
    unseen = [p["unseen"] for p in panels.values() if p["unseen"] is not None]
    stats["unseen"] = sum(unseen) / len(unseen) if unseen else None
    # the general conversion across kinds of screen, for reference
    g = [e for tv in per_tv for e in _des(prof["M"], per_tv[tv])]
    stats["general_de"] = sum(g) / len(g)
    allde = [v["de_avg"] for v in stats["tvs"].values()]
    stats["de_avg"] = sum(allde) / len(allde)
    prof["stats"] = stats
    return prof


def panel_matrix(prof, tv):
    """The conversions (colour, neutral) for this TV's kind of screen, or the general one; None untrained."""
    pe = ((prof or {}).get("panels") or {}).get(tv_panels().get(tv))
    if pe and pe.get("M"):
        return (pe["M"], pe.get("Mn"))
    return ((prof or {})["M"], None) if (prof or {}).get("M") else None


CAM_KEYS = ("iso", "format", "lens", "aperture")   # aperture: iPhone 18 Pro variable aperture


def cam_settings(reading):
    return {k: reading.get(k) for k in CAM_KEYS if reading.get(k) is not None}


def settings_mismatch(expected, got):
    """Which locked camera settings differ (ISO, RAW format, lens)? Empty if they match."""
    if not expected or not got:
        return []
    diffs = []
    for k in CAM_KEYS:
        a, b = expected.get(k), got.get(k)
        if k == "aperture" and (a is None) != (b is None):
            # one locked, the other not: an unlocked aperture can let in a different amount of light
            diffs.append(f"aperture: profile {'f/%.1f' % a if a else 'not locked'}, now {'f/%.1f' % b if b else 'not locked'}")
            continue
        if a is None or b is None:
            continue
        tol = {"iso": 0.5, "aperture": 0.05}.get(k)
        if (tol is not None and abs(float(a) - float(b)) > tol) or (tol is None and a != b):
            diffs.append(f"{k}: profile {a}, now {b}")
    return diffs


def profile_and_model(model):
    profs = load_profiles()
    p = profs.get(model)
    if p and p.get("M"):
        return model, p
    if SIM:
        for m, q in profs.items():
            if q.get("M"):
                return m, q
    return model, None


def profile_for(model):
    return profile_and_model(model)[1]


def profile_summary(p, model, tv=None):
    if not p:
        return None
    st = p.get("stats", {})
    out = {"model": model, "name": p.get("name") or model, "tvs": sorted(st.get("tvs", {})),
           "camera": p.get("camera"),
           "de_avg": st.get("de_avg"), "unseen": st.get("unseen"),
           "panels": {pn: {"label": PANELS.get(pn, pn), "de_avg": v.get("de_avg"), "unseen": v.get("unseen"),
                           "tvs": v.get("tvs", [])} for pn, v in (p.get("panels") or {}).items()},
           "sessions": [{"tv": x["tv"], "date": x.get("date"), "n": len(x.get("pairs", []))}
                        for x in p.get("sessions", [])]}
    if tv is not None:
        out["this_tv"] = st.get("tvs", {}).get(tv)
    return out


class SimDirectMeter:
    """Demo mode, iPhone source: reads whatever patch the (real or pretend) phone is showing."""

    def __init__(self, tv):
        self.tv = tv
        self.t = 0.0

    def now(self):
        return time.time()

    def sleep(self, s):
        if s > 0:
            time.sleep(s)

    def read(self):
        t0 = time.time()
        p = PHONE.shown
        XYZ = self.tv.render(p) if p else (0.03, 0.03, 0.035)
        XYZ = tuple(v * (1 + random.gauss(0, 0.002)) for v in XYZ)
        time.sleep(0.25 if XYZ[1] > 5 else 0.8)
        return t0, time.time(), XYZ


# ======================================================================== the meter

def pattern_source():
    """'video' (pattern videos on a USB stick, the default), 'lg' (the LG TV's own patterns) or 'iphone'."""
    return load_settings().get("source", "video")


class SlowSim(T.SimMeter):
    """Simulated meter that runs at ~10x real time so the app's progress is watchable."""
    FACTOR = 0.1

    def sleep(self, s):
        if s > 0:
            self.t += s
            time.sleep(s * self.FACTOR)

    def read(self):
        t0 = self.t
        r = super().read()
        time.sleep((self.t - t0) * self.FACTOR)
        return r


class MeterHub:
    def __init__(self):
        self.meter = None
        self.made = 0

    def get(self):
        if SIM:
            return None
        m = self.meter
        dead = m is not None and m.mode == "persistent" and (m.proc is None or m.proc.poll() is not None)
        # slow mode (spotread started for every reading, about 6 s each) is too slow for the timed videos. It
        # happens when the meter was busy at start (another spotread holding it): retry the fast mode.
        slow = m is not None and m.mode == "one-shot" and time.time() - self.made > 20
        if m is None or dead or slow:
            if m is not None:
                m.close()
            args = load_settings().get("spotread_args", "-y n").split()
            self.meter = T.SpotreadMeter(args)
            self.made = time.time()
            print("meter: " + self.meter.mode + " mode", flush=True)
        return self.meter

    def close(self):
        if self.meter:
            self.meter.close()
        self.meter = None


HUB = MeterHub()


# ======================================================================== round job

class Job:
    def __init__(self):
        self.reset()

    def reset(self):
        self.phase = "idle"
        self.tv = None
        self.hdr = False
        self.readings = []
        self.patches = []
        self.index = -1
        self.error = None
        self.cancel = threading.Event()
        self.started = None
        self.source = "video"
        self.kind = "round"
        self.meter = "hl"
        self.pairs = []
        self.phones = []
        self.skips = []
        self.note = ""
        self.result = None
        self.finish = threading.Event()

    def view(self):
        return {"phase": self.phase, "tv": self.tv, "hdr": self.hdr, "readings": self.readings[-40:],
                "patches": self.patches, "index": self.index, "error": self.error,
                "total": len(self.patches) or len(T.build_sequence(self.hdr)["patches"]), "started": self.started,
                "source": self.source, "kind": self.kind, "meter": self.meter,
                "pairs": self.pairs, "phones": self.phones, "result": self.result,
                "signal": getattr(self, "signal", "sdr"), "skips": self.skips[-30:], "note": getattr(self, "note", ""),
                "check": getattr(self, "check", False)}


JOB = Job()


BRIDGE_IDS = ["W0", "G20", "G35", "G50", "G65", "G80", "G100", "RED", "GREEN", "BLUE", "CYAN", "MAGENTA", "YELLOW"]


TRAINING_DIR = os.path.join(APP_DIR, "Training")


def run_bridge(name, check=False, signal="sdr"):
    """Teach iPhone cameras on one TV: the meter and every connected phone measure the same patches.
    Each phone's readings go into the profile for its model. check=True measures the same way but only
    scores each phone's existing profile against the meter: nothing is added (a true test, e.g. after an
    app or iOS update, or on a new TV)."""
    global SIM_TV
    JOB.reset()
    JOB.phase, JOB.tv, JOB.hdr, JOB.started, JOB.kind = "measuring", name, False, time.time(), "bridge"
    JOB.check = check
    JOB.signal = signal              # which training video: "sdr" or "hdr10" (noted with the readings)
    panel = tv_panels().get(name)    # the TV's kind of screen: which conversion it trains (or checks)
    profs = load_profiles()
    devs = []
    for i, ph in enumerate(training_phones()):
        model = ph.model or ("iPhone (demo)" if SIM else "iPhone")
        prof = profs.get(model)
        devs.append({"key": ph.token or f"demo{i}", "model": model, "label": model_label(model, prof), "phone": ph,
                     "pairs": [], "rows": [], "cam": {}, "M": panel_matrix(prof, name) if check else None})
    JOB.phones = [{"key": d["key"], "model": d["model"], "label": d["label"], "skip": bool(check and not d["M"])}
                  for d in devs]
    if not devs:
        JOB.phase, JOB.error = "error", "No iPhone with its camera running."
        return
    if check and not any(d["M"] for d in devs):
        JOB.phase, JOB.error = "error", "None of the connected iPhones has a trained profile to check."
        return
    seq = {p["id"]: p for p in T.build_sequence(False)["patches"]}
    lg = pattern_source() == "lg"
    direct = SIM or lg or (PHONE.connected() and PHONE.external)
    JOB.source = ("lg" if lg else "iphone") if direct else "video"
    meter_xyz = []                     # per accepted patch: the meter's XYZ
    try:
        with LOCK:
            if SIM:
                path, st = state_for(name, False)
                SIM_TV = T.SimTV(False, (st or {}).get("sim"), seed=sum(map(ord, name)) % 1000)
                hl = SimDirectMeter(SIM_TV)
            else:
                hl = HUB.get()

            def hl_read(n=2):
                vals = []
                for _ in range(n + 2):
                    t0, t1, XYZ = hl.read()
                    if XYZ:
                        vals.append(XYZ)
                    if len(vals) >= n:
                        break
                return [sum(v[k] for v in vals) / len(vals) for k in range(3)] if vals else None

            def same(Xa, Xb):
                """The meter still sees the same patch (looser for dim patches, whose readings are noisier)."""
                if not Xa or not Xb:
                    return False
                Y = max(Xa[1], 1e-6)
                return abs(Xb[1] / Y - 1) <= 0.03 + 0.15 / Y and \
                    math.dist(T.xyz_to_xy(*Xa), T.xyz_to_xy(*Xb)) <= 0.004 + 0.03 / Y

            def take(label, X1):
                """Every phone reads the patch at once. As each phone's reading arrives, the meter reads
                again: that phone's reading counts if the picture hasn't changed. A slow phone can miss a
                patch without the others losing it."""
                asked = [(d, d["phone"].ask()) for d in devs if not (check and not d["M"])]
                got = {}
                deadline = time.time() + 25
                while len(got) < len(asked) and time.time() < deadline:
                    ready = [(d, n) for d, n in asked if d["key"] not in got and d["phone"].has(n)]
                    if not ready:
                        time.sleep(0.05)
                        continue
                    X2 = hl_read(1)
                    for d, n in ready:
                        try:
                            r = d["phone"].collect(n, timeout=1)
                        except RuntimeError as e:
                            r = {"ok": False, "error": str(e)}
                        got[d["key"]] = (d, r, X2)
                for d, n in asked:
                    if d["key"] not in got:
                        try:
                            d["phone"].collect(n, timeout=0.1)      # stop waiting for it
                        except RuntimeError:
                            pass
                        got[d["key"]] = (d, {"ok": False, "error": "The camera didn't answer in time."}, None)
                okX = [X2 for d, r, X2 in got.values() if r.get("ok") and same(X1, X2)]
                if not okX:
                    why = ("the picture changed while the phones measured" if any(r.get("ok") for d, r, X2 in got.values())
                           else "no phone could read it: " + "; ".join(sorted({str(r.get("error", ""))[:80] for d, r, X2 in got.values()})))
                    x_, y_ = T.xyz_to_xy(*X1) if X1 else (0, 0)
                    JOB.skips.append({"t": round(time.time() - JOB.started, 1), "Y": X1[1] if X1 else None,
                                      "x": x_, "y": y_, "why": why})
                    return False
                Xm = [(a + b) / 2 for a, b in zip(X1, okX[0])]
                x, y = T.xyz_to_xy(*Xm)
                row = {"name": label, "Y": Xm[1], "x": x, "y": y, "phones": {}}
                for d, r, X2 in got.values():
                    if r.get("ok") and not d["cam"]:
                        d["cam"].update(cam_settings(r))
                    if not r.get("ok"):
                        row["phones"][d["key"]] = {"ok": False, "error": str(r.get("error", ""))[:120]}
                        continue
                    if not same(X1, X2):
                        row["phones"][d["key"]] = {"ok": False, "error": "The patch changed before this phone's reading arrived."}
                        continue
                    X = [(a + b) / 2 for a, b in zip(X1, X2)]
                    d["pairs"].append((r["rgb"], X))
                    d["rows"].append(len(JOB.pairs))
                    e = {"ok": True, "uneven": r.get("uneven", 0), "rgb": r["rgb"]}
                    if d["M"]:                                   # live score while checking
                        e["de"] = _des2(d["M"][0], d["M"][1], d["pairs"])[-1]
                    row["phones"][d["key"]] = e
                first = row["phones"].get(devs[0]["key"], {})     # the one-phone panel on a TV's page
                row["de"], row["uneven"] = first.get("de"), first.get("uneven", 0)
                meter_xyz.append(Xm)
                JOB.pairs.append(row)
                return True

            if direct:
                for i, pid in enumerate(BRIDGE_IDS):
                    if JOB.cancel.is_set():
                        raise T.Cancelled()
                    JOB.index = i
                    display().show_patch(seq[pid], mode="sdr")
                    time.sleep(1.2)
                    take(seq[pid]["name"], hl_read(2))
                display().set({"kind": "black"})
            else:
                # Follow the training video: whenever the meter sees a new, steady patch, every
                # camera measures it too.
                JOB.phase = "waiting"
                last = None
                quiet_since = time.time()
                prev = None
                os.makedirs(TRAINING_DIR, exist_ok=True)
                dbg = open(os.path.join(TRAINING_DIR, "last run.log"), "w", encoding="utf-8")

                def note(line):
                    JOB.note = line
                    try:
                        dbg.write(f"{time.time() - JOB.started:7.1f}  {line}\n")
                        dbg.flush()
                    except (OSError, ValueError):
                        pass
                note(f"start: {len(devs)} phone(s): " + ", ".join(d["label"] for d in devs))
                while not JOB.cancel.is_set() and not JOB.finish.is_set():
                    t0, t1, X = hl.read()
                    if not X or X[1] <= 0:
                        note(f"meter: no reading ({X})")
                        continue
                    JOB.readings.append({"t": time.time(), "Y": X[1]})
                    xy = T.xyz_to_xy(*X)
                    # Steady: two readings in a row agree (more loosely for dim patches: an HDR red at a
                    # few nits wobbles more than the old fixed limits allowed, so it was never measured).
                    steady = prev is not None and abs(X[1] / prev[1] - 1) < 0.015 + 0.08 / X[1] and \
                        math.dist(T.xyz_to_xy(*prev), xy) < 0.002 + 0.02 / X[1]
                    new = last is None or abs(X[1] / last[1] - 1) > 0.08 or math.dist(T.xyz_to_xy(*last), xy) > 0.006
                    note(f"meter {X[1]:8.3f} cd/m2  x {xy[0]:.4f} y {xy[1]:.4f}  steady={steady} new={new}")
                    if steady and new and X[1] > 0.5:
                        JOB.phase = "measuring"
                        X = [(a + b) / 2 for a, b in zip(prev, X)]
                        ok = take(f"Patch {len(JOB.pairs) + 1}", X)
                        note(f"take: {'kept' if ok else 'not kept: ' + (JOB.skips[-1]['why'] if JOB.skips else '?')}")
                        if ok:
                            last = X
                            quiet_since = time.time()
                            prev = None
                        else:
                            prev = X
                    else:
                        prev = X
                    if len(JOB.pairs) >= 8 and time.time() - quiet_since > 45:
                        break                                 # video has ended
                note("end")
                dbg.close()
                if JOB.cancel.is_set():
                    raise T.Cancelled()
        if len(JOB.pairs) < 6:
            raise RuntimeError(f"Only {len(JOB.pairs)} patches matched up - need at least 6, including colours. "
                               "Check that the meter and the cameras all see the patch.")

        # greys and whites sit near D65; colours are far from it
        is_col = [math.dist((r["x"], r["y"]), (0.3127, 0.3290)) > 0.03 for r in JOB.pairs]
        profs = load_profiles()
        results = []
        for d in devs:
            res = {"key": d["key"], "model": d["model"], "label": d["label"], "n": len(d["pairs"])}
            results.append(res)
            try:
                if check and not d["M"]:
                    raise RuntimeError("No trained profile for this model yet: train it first.")
                if len(d["pairs"]) < 6:
                    raise RuntimeError(f"Only {len(d['pairs'])} readings. Check that its yellow box sits inside "
                                       "the patch and its camera is running.")
                if check:
                    prof = profs[d["model"]]
                    M, Mn = d["M"]
                    res["settings"] = settings_mismatch(prof.get("camera"), d["cam"])
                    note = ", check only: profile unchanged"
                else:
                    prof = profs.setdefault(d["model"], {"name": MODEL_NAMES.get(d["model"], ""), "sessions": []})
                    diffs = settings_mismatch(prof.get("camera"), d["cam"])
                    if diffs and prof.get("sessions"):
                        raise RuntimeError("This phone ran with different camera settings than its existing "
                                           f"profile ({'; '.join(diffs)}), so it wasn't mixed in. If iOS changed "
                                           "the camera, remove the old sessions on the Camera profiles page and "
                                           "train again.")
                    if d["cam"] and not prof.get("camera"):
                        prof["camera"] = d["cam"]
                    prof["sessions"].append({"tv": name, "date": datetime.now().isoformat(timespec="minutes"),
                                             "signal": signal, "panel": panel, "camera": d["cam"],
                                             "pairs": [[list(c), list(X)] for c, X in d["pairs"]],
                                             "names": [JOB.pairs[i]["name"] for i in d["rows"]]})
                    refit_profile(prof)
                    pe = (prof.get("panels") or {}).get(panel) or {}
                    M, Mn = pe.get("M") or prof["M"], pe.get("Mn")
                    note = f" ({PANELS.get(panel, 'general')})"
                des = _des2(M, Mn, d["pairs"])
                for i, (c, X), de in zip(d["rows"], d["pairs"], des):
                    e = JOB.pairs[i]["phones"][d["key"]]
                    e["de"] = de
                    E = T.matvec(_blend(M, Mn, c), c)
                    e["x"], e["y"] = T.xyz_to_xy(*E)
                    e["Y"] = E[1]
                cols = [de for i, de in zip(d["rows"], des) if is_col[i]]
                greys = [de for i, de in zip(d["rows"], des) if not is_col[i]]
                res.update({"de_avg": sum(des) / len(des), "de_max": max(des),
                            "grey_avg": sum(greys) / len(greys) if greys else None,
                            "colour_avg": sum(cols) / len(cols) if cols else None,
                            "profile": profile_summary(prof, d["model"], name)})
                log_bridge(name, [JOB.pairs[i] for i in d["rows"]],
                           {"de_avg": res["de_avg"], "de_max": res["de_max"], "n": len(des), "des": des},
                           (prof.get("name") or d["model"]) + note)
            except RuntimeError as e:
                res["error"] = str(e)
        if not check:
            save_profiles(profs)
        for row in JOB.pairs:                         # the one-phone panel shows the first phone's numbers
            row["de"] = row["phones"].get(devs[0]["key"], {}).get("de")
        first = next((r for r in results if "de_avg" in r), {})
        JOB.result = {"check": check, "phones": results,
                      **{k: first.get(k) for k in ("de_avg", "de_max", "n", "grey_avg", "colour_avg", "profile")},
                      "settings": first.get("settings", [])}
        JOB.result["file"] = save_training(name, check, devs, meter_xyz)
        if not first:
            raise RuntimeError("; ".join(f"{r['label']}: {r.get('error')}" for r in results))
        JOB.phase = "done"
    except T.Cancelled:
        JOB.phase = "cancelled"
    except Exception as e:
        JOB.phase, JOB.error = "error", f"{e}"
    finally:
        if direct and not SIM:
            display().set({"kind": "black"})


def save_training(name, check, devs, meter_xyz):
    """Every reading of a training or check run, raw, in ~/tvcal/Training: the meter's XYZ and each phone's
    camera RGB per patch. For comparing phones and refitting later."""
    try:
        os.makedirs(TRAINING_DIR, exist_ok=True)
        safe = re.sub(r"[^A-Za-z0-9 _-]+", "_", name).strip() or "TV"
        sig = " HDR10" if getattr(JOB, "signal", "sdr") == "hdr10" else ""
        fn = os.path.join(TRAINING_DIR, f"{datetime.now():%Y-%m-%d %H%M} {safe}{sig}{' check' if check else ''}.json")
        data = {"tv": name, "date": datetime.now().isoformat(timespec="seconds"), "check": check,
                "signal": getattr(JOB, "signal", "sdr"), "panel": tv_panels().get(name),
                "phones": {d["key"]: {"model": d["model"], "label": d["label"], "camera": d["cam"]} for d in devs},
                "skipped": JOB.skips,
                "patches": [{"name": r["name"], "XYZ": X,
                             "phones": {k: v.get("rgb") for k, v in r["phones"].items() if v.get("ok")}}
                            for r, X in zip(JOB.pairs, meter_xyz)]}
        with open(fn, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=1)
        return fn
    except OSError:
        return None


def run_job(name, hdr, source="video", meter_kind="hl"):
    global SIM_TV
    JOB.reset()
    JOB.phase, JOB.tv, JOB.hdr, JOB.started = "starting", name, hdr, time.time()
    JOB.source, JOB.meter = source, meter_kind
    seq = T.build_sequence(hdr)
    JOB.patches = [{"id": p["id"], "name": p["name"], "kind": p["kind"], "Y": None, "done": False} for p in seq["patches"]]

    def on_event(kind, **kw):
        if kind == "waiting":
            JOB.phase = "waiting"
        elif kind == "reading":
            JOB.readings.append({"t": time.time(), "Y": kw.get("Y")})
        elif kind == "synced":
            JOB.phase = "measuring"
        elif kind == "patch_start":
            JOB.index = kw["index"]
        elif kind == "patch":
            p = JOB.patches[kw["index"]]
            p["done"] = True
            p["Y"] = kw["XYZ"][1] if kw["XYZ"] else None

    settings = load_settings()
    cfg = settings["tvs"].get(name, {"points": 20, "cms": "samsung"})
    path, st = state_for(name, hdr)
    try:
        with LOCK:
            if SIM:
                tv = T.SimTV(hdr, st.get("sim"), seed=sum(map(ord, name)) % 1000)
                SIM_TV = tv
                meter = SimDirectMeter(tv) if source in ("iphone", "lg") else SlowSim(tv, hdr, play_at=2.0)
            else:
                meter = HUB.get()
                if meter is None:
                    raise RuntimeError("Meter not available.")
            if meter_kind == "iphone":
                prof = profile_for(PHONE.model)
                if not prof:
                    raise RuntimeError("Train the iPhone camera first (on any TV).")
                meter = PhoneMeter(prof["M"], prof.get("camera"))
            if source in ("iphone", "lg"):
                shower = display(source)
                try:
                    meas = T.sweep_direct(meter, hdr, lambda p: shower.show_patch(p, mode="hdr10" if hdr else "sdr"),
                                          on_event=on_event, cancel=JOB.cancel)
                finally:
                    shower.set({"kind": "black"})
            else:
                meas = T.sweep(meter, hdr, verbose=False, on_event=on_event, cancel=JOB.cancel)
        st["rounds"].append({"time": datetime.now().isoformat(timespec="seconds"), "meas": meas,
                             "applied": None, "kind": None,
                             "setup": {"source": source, "meter": meter_kind,
                                       "phone": PHONE.model if meter_kind == "iphone" else None}})
        plan = T.plan_round(st, hdr, cfg["points"], cfg["cms"])
        if plan.get("discard"):
            dropped = st["rounds"].pop()
            log_round(name, hdr, dropped, plan, len(st["rounds"]) + 1, discarded=True)
        else:
            log_round(name, hdr, st["rounds"][-1], plan, len(st["rounds"]))
        st["pending"] = {k: plan[k] for k in ("changes", "kind", "title", "done", "message", "banner", "notes")}
        if plan.get("discard"):
            st["pending"]["done"] = False
        if SIM:
            st["sim"] = tv.s
        T.save_state(path, st)
        JOB.phase = "done"
    except T.Cancelled:
        JOB.phase = "cancelled"
    except T.NoSync as e:
        JOB.phase, JOB.error = "error", str(e)
    except Exception as e:  # show anything else in the app instead of dying silently
        JOB.phase, JOB.error = "error", f"{type(e).__name__}: {e}"



# ======================================================================== guided, live calibration
#
# The phone shows one pattern at a time (same centred window, so the meter never moves); the app
# reads the meter continuously and says, in plain words, which control to move and which way.
# A short "before" and "after" check bracket the session.

GUIDE_PLAN = {
    False: {"gain": "W0", "offset": "G30", "check": ["W0", "G50", "G30"],
            "quick": T.QUICK_IDS[False][:-6],
            "fine": ["G20", "G40", "G60", "G80"], "extremes": ["G100", "G2.5"]},
    True: {"gain": "G65", "offset": "G35", "check": ["G65", "G50", "G35"],
           "quick": T.QUICK_IDS[True][:-6],
           "fine": ["G40", "G50", "G60", "G70"], "extremes": ["G100", "G2.5"]},
}
HGIG_READ = ["G100M4000"]  # read like the extremes (information only), HDR10 game-mode profiles
HGIG_SAME = 0.03          # files 20 and 30 within 3 %: the TV ignored the metadata, so HGiG is on


def info_pids(hdr):
    """Patches saved as information-only readings: peak, lowest and (HDR) the HGiG check."""
    return GUIDE_PLAN[hdr]["extremes"] + (HGIG_READ if hdr else [])


METER_MAX_Y = 1000.0      # the i1Display Pro's rated top end, cd/m2
LOW_CONF_Y = 0.1          # below this the meter reads near its noise floor: such greys are info only
LOW_CONF_NOTE = "near the meter's floor (normal for this file; less precise)"


def extreme_view(e):
    """One saved peak / lowest reading, with what the page and the report show."""
    XYZ = e["XYZ"]
    x, y = T.xyz_to_xy(*XYZ)
    notes = []
    if XYZ[1] > METER_MAX_Y:
        notes.append("above the meter's rated range")
    if XYZ[1] < LOW_CONF_Y:
        notes.append(LOW_CONF_NOTE)
    return {"time": e["time"], "context": e.get("context"), "pid": e["pid"], "Y": XYZ[1], "x": x, "y": y,
            "de": T.white_de(XYZ), "n": e.get("n"), "notes": notes}


def extremes_view(st):
    return [dict(extreme_view(e), meter=meter_label(e.get("meter"))) for e in st.get("extremes", [])]


# Which meter correction a run used. Every saved run records it; runs from before this was recorded
# were all made with the first WOLED file (C3).
METER_DEFAULT = "woled.ccss"
METER_NAMES = {"woled.ccss": "C3", "woled-c4-2024.ccss": "C4",
               "woled-g4-jeti.ccss": "G4", "woled-g4-jeti-pp.ccss": "G4"}     # G4: JETI specbos 1501 spectra


def meter_tag():
    """The current correction: the CCSS/CCMX file name from the meter options, else the options themselves."""
    args = load_settings().get("spotread_args", "-y n") or ""
    m = re.search(r"-X\s*(\S+)", args)
    return os.path.basename(m.group(1)) if m else args.strip()


def colour_set_label(meas, hdr):
    """Which SDR colour patches a run measured (None for HDR, or no run)."""
    if hdr or not meas:
        return None
    return {"CalMAN75-70": "CalMAN 75/70", "ours-75stim": "original 75% (gamut edge)"}.get(
        meas.get("_colours", "ours-75stim"), meas.get("_colours"))


def meter_label(tag):
    tag = tag or METER_DEFAULT
    return METER_NAMES.get(tag, tag)
COLOUR_IDS = ["RED", "GREEN", "BLUE", "CYAN", "MAGENTA", "YELLOW"]

def control_levels(pairs, labels, hdr):
    """Where each multipoint control acts, as a level of the video (%): {label: level}.
    SDR: the labels are the levels (checked with the point finder on this TV). HDR / DV: from the
    point finder's measured (control, level) pairs - straight-line between them inside the measured
    range, and outside it a power law fitted to them, nits = (c/100)^g x Lpeak, back to PQ %."""
    if not hdr:
        return {c: float(c) for c in labels}
    pts = sorted((float(p), float(l)) for p, l in pairs)
    if len(pts) < 2:
        return {c: float(c) for c in labels}            # nothing measured: assume label = PQ % (rough)
    xs = [math.log(p / 100) for p, _ in pts]
    ys = [math.log(T.pq_decode(l / 100)) for _, l in pts]
    mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
    g = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / (sum((x - mx) ** 2 for x in xs) or 1e-9)
    lpeak = math.exp(my - g * mx)
    out = {}
    for c in labels:
        if pts[0][0] <= c <= pts[-1][0]:
            for (p0, l0), (p1, l1) in zip(pts, pts[1:]):
                if p0 <= c <= p1:
                    out[c] = l0 + (l1 - l0) * (c - p0) / ((p1 - p0) or 1)
                    break
        else:
            out[c] = 100 * T.pq_encode(min(10000.0, (c / 100) ** g * lpeak))
    return out


def control_guide(levels, hdr):
    """For each control: the pack grey nearest to where it acts."""
    rows = []
    # HDR: PQ 100% is tone-mapped / clipped, so it's never a file to adjust with
    greys = [v for v in T.PACK_GREYS[hdr] if not hdr or v <= 80]
    for c, L in sorted(levels.items()):
        v = min(greys, key=lambda x: abs(x - L))
        rows.append({"control": c, "level": round(L, 1), "pid": f"G{v:g}", "grey": v})
    return rows

def guide_key(name, mode):
    return tv_key(name) + {"dv": "-dv", "hdr10p": "-hdr10p", "hgig": "-hgig"}.get(mode, "")


def guide_state(name, mode):
    path = T.state_path(guide_key(name, mode), MODES[mode])
    st = None
    if os.path.exists(path):
        with open(path) as f:
            st = json.load(f)
    if not st or st.get("version", 1) < T.STATE_VERSION:
        st = {"version": T.STATE_VERSION, "rounds": [], "sens": {}}
    st.setdefault("guided", [])
    return path, st


def patch_by_id(hdr, pid):
    if hdr and pid == "G100M4000":       # HGiG check: PQ 100 % with 4000-nit metadata, read like the plain one
        return dict(patch_by_id(True, "G100"), id=pid, name="PQ 100% GREY (MaxCLL 4000)")
    for p in (T.build_sequence(hdr, "ours-75stim" if hdr else T.SDR_COLOUR_SET)["patches"] + T.pack_greys(hdr)
              + (T.point_patches() if hdr else T.sdr_colour_variants())):
        if p["id"] == pid:
            return p
    raise KeyError(pid)


def current_meter():
    """The Display Plus HL, or (pro) the iPhone camera with its profile."""
    if SIM:
        return SimDirectMeter(SIM_TV or T.SimTV(False))
    if load_settings().get("meter") == "iphone":
        prof = profile_for(PHONE.model)
        if prof and PHONE.connected() and PHONE.cam_ready:
            return PhoneMeter(prof["M"], prof.get("camera"))
    return HUB.get()


GREY_OK_PCT = 0.015     # a grey is on target when Red and Blue are both within 1.5 % of Green ...
GREY_OK_DE = 1.0        # ... or its dE is under 1 (one rule for the Check tables and the live verdict)


def grey_ok(qR, qB, de):
    return (de is not None and de < GREY_OK_DE) or (abs(qR) <= GREY_OK_PCT and abs(qB) <= GREY_OK_PCT)


def live_reading(p, XYZ, hdr, white_Y, basis, cms, gamma=2.4, tint=False):
    """Plain-language state of one pattern: how far off it is, and what to do about it."""
    x, y = T.xyz_to_xy(*XYZ)
    out = {"id": p["id"], "name": p["name"], "kind": p["kind"], "Y": XYZ[1], "uv": T.upvp(x, y),
           "d65_uv": T.upvp(*T.D65), "x": x, "y": y, "tips": []}
    if p["kind"] in ("white", "grey"):
        rgb = T.xyz_to_rgb709(XYZ)
        g = rgb[1] if rgb[1] > 0 else 1e-9
        q = {"R": rgb[0] / g - 1, "B": rgb[2] / g - 1}
        de = T.white_de(XYZ)
        out.update(q=q, de=de, ok=grey_ok(q["R"], q["B"], de))
        if XYZ[1] < LOW_CONF_Y:      # near the meter's floor: shown for information, never judged
            out.update(ok=None, low_conf=LOW_CONF_NOTE)
    else:
        tg = T.colour_targets(hdr, gamma, "ours-75stim" if hdr else p.get("cset", "ours-75stim"))[p.get("base", p["id"])]
        lvl = 1.0 if hdr else 0.75 ** gamma
        wY = white_Y or (100.0 if hdr else None)
        rm, am = T.polar((x, y))
        rt, at = T.polar(tg["xy"])
        hue = T.wrap(am - at)
        sat = (rm / rt - 1) * 100
        out.update(tuv=T.upvp(*tg["xy"]), hue=hue, sat=sat, lum=None, de=None)
        if wY:
            expY = wY * tg["Yrel"] * lvl
            Wn = T.xyY_to_XYZ(*T.D65, wY)
            out["lum"] = (XYZ[1] / expY - 1) * 100
            out["lum_info"] = tint      # Dolby Vision: brightness is shown, not judged
            out["de"] = T.de2000(T.xyz_to_lab(XYZ, Wn),
                                 T.xyz_to_lab(T.xyY_to_XYZ(*tg["xy"], XYZ[1] if tint else expY), Wn))
        i = T.HUE_ORDER.index(p.get("base", p["id"]))
        toward = None
        for cand in (T.HUE_ORDER[(i + 1) % 6], T.HUE_ORDER[i - 1]):
            if (T.wrap(T.polar(T.colour_targets(hdr)[cand]["xy"])[1] - at) > 0) == (hue > 0):
                toward = cand
        out["toward"] = toward
        out["ok"] = (out["de"] is not None and out["de"] <= 2.0) or \
                    (out["de"] is None and abs(hue) < 2 and abs(sat) < 3)
        if wY and not basis:
            # no measured primaries (the Before check missed one): use the standard ones - the
            # direction of each slider hint is still right, only the size is approximate
            tgs = T.colour_targets(hdr)
            basis = [T.xyY_to_XYZ(*tgs[c]["xy"], wY * tgs[c]["Yrel"] * lvl) for c in ("RED", "GREEN", "BLUE")]
            out["rgb_approx"] = True
        if basis and wY:
            # R/G/B slider menus (Samsung): which slider moves this colour toward its target
            try:
                M = [[basis[c][r] for c in range(3)] for r in range(3)]
                cur = T.solve3(M, XYZ)
                tgt = T.solve3(M, T.xyY_to_XYZ(*tg["xy"], wY * tg["Yrel"] * lvl))
                # each change as a share of the colour's main slider, so a tiny trace of green on red
                # doesn't outrank red being 25% too bright
                diffs = [(tgt[j] - cur[j]) / max(max(tgt), 1e-6) for j in range(3)]
                out["rgb_hint"] = diffs
                # A slider can't go below zero. If the target needs a negative amount of some primary,
                # it lies outside what this TV's current red, green and blue can mix: lowering that
                # slider helps only until it hits zero. Say so, and say how close it can get.
                peak = max(tgt)
                short = [j for j in range(3) if tgt[j] < -0.02 * peak]
                if short:
                    reach = [max(0.0, t) for t in tgt]
                    XYZr = [sum(M[r][c] * reach[c] for c in range(3)) for r in range(3)]
                    Wn = T.xyY_to_XYZ(*T.D65, wY)
                    best = T.de2000(T.xyz_to_lab(XYZr, Wn), T.xyz_to_lab(T.xyY_to_XYZ(*tg["xy"], wY * tg["Yrel"] * lvl), Wn))
                    out["out_of_reach"] = {"channels": ["RGB"[j] for j in short], "best_de": round(best, 1)}
            except Exception:
                pass
    return out


def settled_average(rs):
    """Average the readings since the last real change on the TV.

    Some TVs (Samsung Micro RGB, many mini-LEDs) wobble from reading to reading. Averaging hides
    the wobble, but a long average would also hide the effect of a click on the remote. So: judge
    the normal wobble from reading-to-reading steps, then look for the point where the average
    clearly shifted (a setting change) and average only the readings after it.
    Returns (XYZ, how many readings were averaged, wobble as a fraction)."""
    cs = [(r[0] / max(r[1], 1e-6), r[2] / max(r[1], 1e-6)) for r in rs]
    n = len(cs)
    sig = []
    for k in range(2):
        d = sorted(abs(a[k] - b[k]) for a, b in zip(cs, cs[1:]))
        scale = max(abs(c[k]) for c in cs) or 1.0
        sig.append(max(d[len(d) // 2] / 0.954 if d else 0.0, 0.0015 * scale, 1e-6))
    start = 0
    best = 0.0
    for m in range(2, n - 1):          # last m readings vs the ones before them
        old, new = cs[:n - m], cs[n - m:]
        t = max(abs(sum(c[k] for c in new) / m - sum(c[k] for c in old) / len(old)) /
                (sig[k] * (1 / m + 1 / len(old)) ** 0.5) for k in range(2))
        if t > 4.0 and t > best:
            best, start = t, n - m
    if n - start == 1 or (n >= 2 and start == 0 and max(abs(cs[-1][k] - cs[-2][k]) / (sig[k] * 1.414) for k in range(2)) > 6):
        start = n - 1                  # a big jump on the very newest reading: show it straight away
    tail = list(range(max(start, n - 10), n))
    m = len(tail)
    cx = sum(cs[j][0] for j in tail) / m
    cz = sum(cs[j][1] for j in tail) / m
    Y = sum(rs[j][1] for j in tail) / m
    wobble = max(sig[k] / max(abs(cs[-1][k]), 0.05) for k in range(2))
    return [cx * Y, Y, cz * Y], m, round(wobble, 4)


def guide_log(what, detail=""):
    """The guided loop's errors and exits, in ~/tvcal/guide.log (the console isn't kept)."""
    try:
        with open(os.path.join(APP_DIR, "guide.log"), "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {what}\n{detail.rstrip()}\n")
    except OSError:
        pass
    print(what, detail, file=sys.stderr)

class Guide:
    def __init__(self):
        self.on = False
        self.tv = None
        self.mode = "sdr"
        self.patch = None
        self.readings = collections.deque(maxlen=14)
        self.since = 0
        self.thread = None
        self.white_Y = None
        self.basis = None
        self.error = None

    def hdr(self):
        return MODES[self.mode]

    def start(self, tv, mode):
        global SIM_TV
        if (tv, mode) != (self.tv, self.mode):
            self.white_Y, self.basis = None, None
            path, st = guide_state(tv, mode)
            last = st["guided"][-1] if st["guided"] else None
            src = (last or {}).get("after") or (last or {}).get("before")
            if src:
                self.white_Y = (src.get("W0") or [0, None])[1]
                if all(src.get(c) for c in ("RED", "GREEN", "BLUE")):
                    self.basis = [src["RED"], src["GREEN"], src["BLUE"]]
        self.tv, self.mode = tv, mode
        if SIM and (SIM_TV is None or SIM_TV.hdr != MODES[mode]):
            SIM_TV = T.SimTV(MODES[mode], None, seed=sum(map(ord, tv)) % 1000)
        if not self.on or not (self.thread and self.thread.is_alive()):   # restart a loop that died
            self.on = True
            self.thread = threading.Thread(target=self.loop, daemon=True)
            self.thread.start()

    def show(self, pid):
        p = patch_by_id(self.hdr(), pid)
        self.patch = None
        self.readings.clear()
        if pattern_source() in ("iphone", "lg") and not SIM:
            display().show_patch(p, mode=self.mode)
        elif SIM:
            PHONE.shown = p          # demo: pretend the right file is playing
        self.since = time.time()
        self.patch = p

    def stop(self):
        self.on = False
        self.patch = None
        try:
            display().set({"kind": "black"})
        except Exception:
            pass

    def loop(self):
        why = "stopped"
        try:
            while self.on:
                try:
                    self.step()
                except Exception as e:          # never let one bad reading end the loop silently
                    self.error = f"{type(e).__name__}: {e}"
                    guide_log("step error", traceback.format_exc())
                    time.sleep(1)
        except BaseException:
            why = traceback.format_exc()
            raise
        finally:
            self.on = False                     # state and thread agree, so start() can restart it
            guide_log("guide loop exited", why)

    def step(self):
        p = self.patch
        if p is None or JOB.phase in ("starting", "waiting", "measuring"):
            time.sleep(0.2)
            return
        try:
            with LOCK:
                meter = current_meter()
                started = time.time()            # wall clock: the meter's own clock may differ
                t0, t1, XYZ = meter.read()
            self.error = None
        except Exception as e:
            self.error = str(e)
            time.sleep(1)
            return
        if (XYZ and self.patch is p and started >= self.since + 0.6     # ignore readings from the last pattern
                and started >= AUTO.hold_until(p["id"])):                # auto-play: the file is on and settled
            # A big brightness jump means the screen changed (e.g. a looping video's grey lead-in
            # before its white window): start the average again, and skip the reading that may
            # straddle the change, so the other picture never leaks into it.
            if self.readings and not (1 / 1.5 < XYZ[1] / max(self.readings[-1][1], 1e-6) < 1.5):
                self.readings.clear()
                self.since = started
                return
            self.readings.append(XYZ)

    def view(self):
        p = self.patch
        if not p or not self.readings:
            return {"on": self.on, "waiting": True, "patch": p and p["id"], "error": self.error}
        rs = list(self.readings)      # one snapshot: the meter thread may clear the list meanwhile
        if not rs:
            return {"on": self.on, "waiting": True, "patch": p["id"], "error": self.error}
        XYZ, n_avg, jitter = settled_average(rs)
        cms = load_settings()["tvs"].get(self.tv, {}).get("cms", "samsung")
        out = live_reading(p, XYZ, self.hdr(), self.white_Y, self.basis, cms, tv_gamma(self.tv),
                           tint_only(self.mode))
        # steady: the average is on target, and built from enough readings for how jumpy this TV is
        need = 3 if jitter < 0.004 else 5 if jitter < 0.01 else 8
        out.update(on=self.on, waiting=False, steady=out["ok"] and n_avg >= need, n=len(self.readings),
                   n_avg=n_avg, need=need, jitter=jitter, latest_Y=rs[-1][1],
                   cms=cms, error=self.error, mismatch=self.mismatch(p, XYZ))
        if out["mismatch"]:
            out["ok"] = out["steady"] = False
        return out

    def mismatch(self, p, XYZ):
        """Does the reading look like the pattern we asked for? (Catches the wrong file playing.)"""
        if XYZ[1] <= 0:
            return "The meter sees black."
        if p["id"] in info_pids(self.hdr()) and XYZ[1] < LOW_CONF_Y:
            return None          # the lowest grey near the noise floor: its colour is noise (flagged low confidence)
        r = T.polar(T.xyz_to_xy(*XYZ))[0]
        if p["kind"] in ("white", "grey") and r >(0.05 if XYZ[1] >= 1.0 else 0.12):   # dim greys read noisy
            return "The meter is seeing a colour, not a grey."
        if p["kind"] == "colour" and r < 0.03:
            return "The meter is seeing a grey, not a colour."
        if self.white_Y and p["kind"] in ("white", "grey") and p["id"] not in info_pids(self.hdr()):
            # (peak and lowest: the peak is tone-mapped in HDR and the lowest sits near the meter's noise)
            hdr = self.hdr()
            lv = T.sig_level(p["level"], hdr, "video" if pattern_source() == "video" else "direct")
            exp = (T.pq_decode(lv) * self.white_Y / 100.0) if hdr else self.white_Y * lv ** tv_gamma(self.tv)
            # DV: exp already scales with the measured white (the mapping's overall lift); 0.5-2x still tells
            # most neighbouring files apart, but not DV 16/DV 18 or PQ 40/DV 17 (only ~1.2x apart)
            lo, hi = (0.5, 2.0) if tint_only(self.mode) else (0.4, 2.5)
            if exp > 0 and not (lo < XYZ[1] / exp < hi):
                return "The brightness doesn't match this pattern."
        return None


GUIDE = Guide()


def run_quick(name, mode, which):
    """The short check: white and greys. The closing "after" also measures the six colours (last in the video)."""
    global SIM_TV
    hdr = MODES[mode]
    ids = GUIDE_PLAN[hdr]["quick"] + (COLOUR_IDS if which == "after" else [])
    JOB.reset()
    JOB.phase, JOB.tv, JOB.hdr, JOB.started, JOB.kind = "starting", name, hdr, time.time(), "quick"
    JOB.source, JOB.meter = "iphone", load_settings().get("meter", "hl")
    seq = T.quick_sequence(hdr, ids)              # the video's own patches, in its order
    pats = seq["patches"]
    JOB.patches = [{"id": p["id"], "name": p["name"], "kind": p["kind"], "Y": None, "done": False} for p in pats]

    def on_event(kind, **kw):
        if kind == "patch_start":
            JOB.index = kw["index"]
        elif kind == "patch":
            JOB.patches[kw["index"]].update(done=True, Y=kw["XYZ"][1] if kw["XYZ"] else None)

    def on_event_all(kind, **kw):
        if kind == "waiting":
            JOB.phase = "waiting"
        elif kind == "synced":
            JOB.phase = "measuring"
        elif kind == "reading":
            JOB.readings.append({"t": time.time(), "Y": kw.get("Y")})
        on_event(kind, **kw)

    paused = GUIDE.patch
    GUIDE.patch = None
    video = pattern_source() == "video"
    JOB.source = "video" if video else pattern_source()
    try:
        if SIM and (SIM_TV is None or SIM_TV.hdr != hdr):
            SIM_TV = T.SimTV(hdr, None, seed=sum(map(ord, name)) % 1000)
        with LOCK:
            if video:
                JOB.phase = "waiting"
                meter = SlowSim(SIM_TV, hdr, play_at=2.0, ids=ids) if SIM else current_meter()
                meas = T.sweep(meter, hdr, verbose=False, on_event=on_event_all, cancel=JOB.cancel, ids=ids)
            else:
                JOB.phase = "measuring"
                meter = current_meter()
                shower = display()
                meas = T.sweep_direct(meter, hdr, lambda p: shower.show_patch(p, mode=mode),
                                      on_event=on_event_all, cancel=JOB.cancel, seq=seq)
        if not hdr:
            meas["_colours"] = T.SDR_COLOUR_SET          # which colour patches this run measured
        # The colour patches must read as colours. Neutral "colours" mean another video was playing
        # (e.g. the point finder, which sits next to the quick check in the folder and has the same sync).
        greyish = [c for c in COLOUR_IDS if meas.get(c) and meas[c][1] > 0
                   and T.polar(T.xyz_to_xy(*meas[c]))[0] < 0.03]
        if len(greyish) >= 4:
            raise RuntimeError(f"The colour patches came in as greys, so a different video was probably playing. "
                               f"Wrong video? Play {T.pack_file(mode, 'QUICK')} from the start.")
        bad = sanity_warnings(meas, hdr)
        if bad:
            raise RuntimeError("The patches came in out of order, so the meter and the video got out of step. "
                               "Start the measurement, then play the quick-check video from the very beginning.")
        path, st = guide_state(name, mode)
        now = datetime.now().isoformat(timespec="seconds")
        if which == "check":
            JOB.result = report_json(T.analyse(meas, hdr, tv_gamma(name), tint_only(mode)), hdr)
            # keep every Check on disk too (it's the main white-balance evidence), and in the log
            st.setdefault("checks", []).append({"time": now, "mode": mode, "meas": meas, "meter": meter_tag()})
            T.save_state(path, st)
            log_guided(name, mode, which, meas)
            JOB.phase = "done"
            return
        if which == "before" or not st["guided"] or st["guided"][-1].get("after"):
            st["guided"].append({"started": now, "before": meas, "after": None, "mode": mode, "before_meter": meter_tag()})
        else:
            st["guided"][-1]["after"] = meas
            st["guided"][-1]["after_meter"] = meter_tag()
            st["guided"][-1]["finished"] = now
        T.save_state(path, st)
        if meas.get("W0"):
            GUIDE.white_Y = meas["W0"][1]
        if all(meas.get(c) for c in ("RED", "GREEN", "BLUE")):
            GUIDE.basis = [meas["RED"], meas["GREEN"], meas["BLUE"]]
        log_guided(name, mode, which, meas)
        JOB.phase = "done"
    except T.Cancelled:
        JOB.phase = "cancelled"
    except Exception as e:
        JOB.phase, JOB.error = "error", str(e)
    finally:
        try:
            display().set({"kind": "black"})
        except Exception:
            pass
        if paused is not None:
            GUIDE.patch = None


def log_guided(name, mode, which, meas):
    try:
        hdr = MODES[mode]
        rep = T.analyse(meas, hdr, tv_gamma(name), tint_only(mode))
        label = {"sdr": "SDR", "hdr10": "HDR10", "hdr10p": "HDR10+", "dv": "Dolby Vision", "hgig": "HGiG (HDR10 game mode)"}[mode]
        title = "Check" if which == "check" else f"{which} check"
        out = [f"\n## Guided {label} - {title} ({datetime.now():%Y-%m-%d %H:%M})\n",
               f"Greyscale dE {T.grey_avg(rep, hdr):.2f}" + (f", colour dE {T.colour_avg(rep):.2f}" if rep["colours"] else "") + "\n\n",
               "| step | cd/m² | R | G | B | dE |\n|---|---|---|---|---|---|\n"]
        for g in rep["greys"]:
            out.append(f"| {g['name']} | {g['Y']:.1f} | {g['bal'][0] * 100:.1f} | {g['bal'][1] * 100:.1f} | "
                       f"{g['bal'][2] * 100:.1f} | {g['de']:.2f} |\n")
        out.append("\n| colour | dE | saturation | hue | brightness |\n|---|---|---|---|---|\n")
        for c in rep["colours"]:
            out.append(f"| {c['name'].title()} | {c['de']:.2f} | {c['sat']:+.1f}% | {c['hue']:+.1f}° | {c['lum']:+.1f}% |\n")
        for w in rep["warnings"]:
            out.append(f"\nWarning: {w}\n")
        _append(name, "".join(out))
    except Exception as e:
        print("log_guided failed:", e)


def guide_view(name, mode):
    hdr = MODES[mode]
    path, st = guide_state(name, mode)
    sessions = []
    for sess in st["guided"]:
        b = T.analyse(sess["before"], hdr, tv_gamma(name), tint_only(mode)) if sess.get("before") else None
        a = T.analyse(sess["after"], hdr, tv_gamma(name), tint_only(mode)) if sess.get("after") else None
        sessions.append({"started": sess.get("started"), "finished": sess.get("finished"),
                         "before": report_json(b, hdr) if b else None, "after": report_json(a, hdr) if a else None,
                         "before_meter": meter_label(sess.get("before_meter")),
                         "before_colours": colour_set_label(sess.get("before"), hdr),
                         "after_colours": colour_set_label(sess.get("after"), hdr),
                         "after_meter": meter_label(sess.get("after_meter")) if a else None})
    plan = GUIDE_PLAN[hdr]
    names = {}
    for p in (T.build_sequence(hdr, "ours-75stim" if hdr else T.SDR_COLOUR_SET)["patches"] + T.pack_greys(hdr)
              + (T.point_patches() if hdr else T.sdr_colour_variants())):
        names.setdefault(p["id"], p["name"])
    cfg = load_settings()["tvs"].get(name, {"points": 20, "cms": "samsung"})
    files = {pid: fn for pid, fn, _ in T.pack_manifest(mode)}        # the one manifest of pattern files
    checks = [{"time": c["time"], "report": report_json(T.analyse(c["meas"], hdr, tv_gamma(name), tint_only(mode)), hdr),
               "meter": meter_label(c.get("meter")), "colours": colour_set_label(c.get("meas"), hdr)}
              for c in st.get("checks", [])]
    return {"name": name, "mode": mode, "hdr": hdr, "sessions": sessions, "checks": checks, "plan": plan,
            "extremes": extremes_view(st), "meter_max": METER_MAX_Y, "hgig_same": HGIG_SAME,
            "grey_ok": {"pct": GREY_OK_PCT, "de": GREY_OK_DE}, "low_conf": {"y": LOW_CONF_Y, "note": LOW_CONF_NOTE},
            "meter_now": meter_label(meter_tag()),
            "clip": [clip_view(c) for c in st.get("clip", [])],
            "names": names, "colours": COLOUR_IDS, "settings": cfg, "files": files,
            "folder": T.PACK_FOLDER[mode], "source": pattern_source(), "finder": finder_state(name, mode),
            "clicks": clicks_view(name, mode)}


def sanity_warnings(meas, hdr):
    """Did the meter and the video get out of step? Greys must get brighter, and each colour patch must look
    more like its own colour than like white or another colour (a run shifted by one patch fails that)."""
    pool = {p["id"]: p for p in T.build_sequence(hdr)["patches"] + T.quick_sequence(hdr, T.QUICK_IDS[hdr])["patches"]}
    seq = sorted((p for p in pool.values() if p["kind"] == "grey" and meas.get(p["id"])), key=lambda p: p["level"])
    ys = [meas[p["id"]][1] for p in seq]
    if any(b < a * 0.8 for a, b in zip(ys, ys[1:]) if max(a, b) >= LOW_CONF_Y):
        return True
    # Above 300 nits a late video can't be followed (tone mapping): two points that read the same there mean it was
    # late. Only judged when the TV reaches the lower one's level, so a dimmer TV that really clips isn't rejected.
    a, b = (meas.get(k) for k in ("P685", "P755")) if hdr else (None, None)
    if a and b and a[1] >= 0.9 * T.pq_decode(685 / 1023) and T.same_patch(a, b):
        return True
    tg = {n: t["xy"] for n, t in T.colour_targets(hdr, 2.4, None if hdr else meas.get("_colours", "ours-75stim")).items()}
    tg["WHITE"] = T.D65
    for n in COLOUR_IDS:
        if meas.get(n) and meas[n][1] > 0:
            x, y = T.xyz_to_xy(*meas[n])
            if min(tg, key=lambda k: math.hypot(tg[k][0] - x, tg[k][1] - y)) != n:
                return True
    return False


# ======================================================================== point finder
#
# TVs label their multipoint (10/20-point) controls on their own scale, which often doesn't match
# the video's grey levels (an LG C5 in HDR: the 30% control moves the 40% grey). The finder measures
# a ladder of finely spaced greys, you nudge a few controls by a set amount, it measures again, and
# the bumps in the difference show exactly where each control acts.

FINDER_NUDGE = 10
FINDER_POINTS = [("R", 20), ("B", 40), ("R", 60), ("B", 80)]     # far apart, alternating channels


def finder_grid(cfg):
    return 5 if int(cfg.get("points", 20) or 20) in (20, 22) else 10


LG22_LABELS = [2.5, 5, 7.5, 10] + list(range(15, 101, 5))     # LG's 22-point White Balance menu


def finder_labels(cfg):
    """The TV's multipoint control labels, as the menu shows them."""
    if int(cfg.get("points", 20) or 20) == 22:
        return LG22_LABELS
    g = finder_grid(cfg)
    return list(range(g, 101, g))


def snap_label(P, labels):
    v = min(labels, key=lambda x: abs(x - P))
    return int(v) if v == int(v) else v


assert [snap_label(x, LG22_LABELS) for x in (6.0, 6.5, 12, 13, 1)] == [5, 7.5, 10, 15, 2.5]


def finder_q(meas, hdr):
    out = []
    for p in T.finder_sequence(hdr)["patches"]:
        XYZ = meas.get(p["id"])
        if p["kind"] != "grey" or not XYZ or XYZ[1] <= 0:
            continue
        rgb = T.xyz_to_rgb709(XYZ)
        if rgb[1] <= 0:
            continue
        out.append((p["level"] * 100, rgb[0] / rgb[1], rgb[2] / rgb[1], XYZ[1]))
    return out


def finder_map(base, nudged, hdr, grid):
    """Where each nudged control acts, as a grey level of the video (its own % scale).

    The two passes are minutes apart, and some TVs drift in that time (the Samsung Micro RGB's red
    LEDs lose a few % as they warm up), which shifts every grey the same way. So each channel's
    change is measured against its own typical (median) change, and only bumps that stand out from
    the reading-to-reading noise count. The nudges are all upward, and a higher control always acts
    on a brighter grey, which settles which bump belongs to which control."""
    a, b = finder_q(base, hdr), finder_q(nudged, hdr)
    bl = {round(r[0], 2): r for r in a}
    rows = [(l, R / bl[round(l, 2)][1] - 1, B_ / bl[round(l, 2)][2] - 1, Y, bl[round(l, 2)][3])
            for l, R, B_, Y in b if round(l, 2) in bl]
    # the TV can't get brighter than its peak: greys above it all look the same, so drop them
    top = max((r[4] for r in rows), default=0)
    rows = [r for r in rows if r[4] < 0.97 * top or r is max(rows, key=lambda q: q[4])]
    rows = [r for r in rows if r[4] < 0.97 * top]
    if len(rows) < 6:
        return []
    lv = [r[0] for r in rows]
    # each channel against its own typical change (drift), then the two added: a nudge shows up as a
    # bump at its grey whichever channel moved (some TVs move both)
    dd = []
    for ci in (1, 2):
        d = [r[ci] for r in rows]
        med = sorted(d)[len(d) // 2]
        dd.append([x - med for x in d])
    d = [max(0.0, x) + max(0.0, y) for x, y in zip(*dd)]
    # typical noise: the smaller of the two channel changes at each grey, typically (a bump moves one
    # channel, or both at only a few greys), x2 for the two channels added together
    mad = 2 * 1.48 * sorted(min(abs(x), abs(y)) for x, y in zip(*dd))[len(d) // 2] or 1e-4
    need = [max(0.012, 4 * mad * (1 + 4.0 / max(r[4], 0.5)) ** 0.5) for r in rows]   # dark greys: noisier
    peaks = []
    for i in range(len(d)):
        # a bump on the first or last measured grey may really sit beyond it: can't place it, skip it
        if 0 < i < len(d) - 1 and d[i] >= need[i] and d[i] >= d[i - 1] and d[i] >= d[i + 1]:
            L = lv[i]
            if 0 < i < len(d) - 1:
                den = d[i - 1] - 2 * d[i] + d[i + 1]
                if den < 0:
                    L += max(-0.5, min(0.5, 0.5 * (d[i - 1] - d[i + 1]) / den)) * (lv[i + 1] - lv[i])
            r_, b_ = max(0.0, dd[0][i]), max(0.0, dd[1][i])
            peaks.append({"level": round(L, 1), "size": round(d[i] * 100, 1), "score": min(d[i] / need[i], 4.0),
                          "ch": "R" if r_ >= b_ else "B", "lean": (r_ - b_) / (r_ + b_ or 1)})   # +1 red only, -1 blue only
    # bumps go to controls in order (a brighter control acts on a brighter grey); among the orderings,
    # prefer more bumps explained, then the smaller shift from the labels
    ctrls = sorted(FINDER_POINTS, key=lambda cp: cp[1])
    best = {"score": -1e9, "pairs": []}

    def walk(k, pi, acc, score):
        if k == len(ctrls):
            if score > best["score"]:
                best.update(score=score, pairs=list(acc))
            return
        C, P = ctrls[k]
        walk(k + 1, pi, acc, score)                                  # no bump for this control
        for q in range(pi, len(peaks)):
            pk = peaks[q]
            acc.append({"point": P, "channel": pk["ch"], "level": pk["level"], "size": pk["size"]})
            # which channel moved: a clear red-only bump belongs to a red nudge (ignored when both moved)
            match = pk["lean"] * (1 if C == "R" else -1)
            walk(k + 1, q + 1, acc, score + 10 + pk["score"] - abs(pk["level"] - P) / 10 + 3 * match)
            acc.pop()
    walk(0, 0, [], 0)
    return best["pairs"]


def point_for_level(pairs, L, labels):
    """Which TV control to use for a grey at level L (the video's %), from the measured pairs."""
    pts = sorted((p["level"], p["point"]) for p in pairs)
    if not pts:
        return None
    if len(pts) == 1:
        P = pts[0][1] + (L - pts[0][0])
    else:
        P = None
        for (l0, p0), (l1, p1) in zip(pts, pts[1:]):
            if L <= l1 or (l1, p1) == pts[-1]:
                P = p0 + (p1 - p0) * (L - l0) / ((l1 - l0) or 1)
                break
        if L < pts[0][0]:
            (l0, p0), (l1, p1) = pts[0], pts[1]
            P = p0 + (p1 - p0) * (L - l0) / ((l1 - l0) or 1)
    return snap_label(P, labels)


def finder_state(name, mode):
    path, st = guide_state(name, mode)
    f = st.get("finder") or {}
    hdr = MODES[mode]
    cfg = load_settings()["tvs"].get(name, {})
    grid = finder_grid(cfg)
    if f.get("base") and f.get("nudged"):
        f["map"] = finder_map(f["base"], f["nudged"], hdr, grid)       # re-read saved passes with the current method
    out = {"base": bool(f.get("base")), "nudged": bool(f.get("nudged")), "map": f.get("map"),
           "overrides": f.get("overrides", {}),
           "nudges": [{"channel": c, "point": P, "clicks": FINDER_NUDGE} for c, P in FINDER_POINTS],
           "grid": grid, "labels": finder_labels(cfg), "file": T.pack_file(mode, "FINDER")}
    if f.get("map"):
        levels = {p["id"]: (p["level"] * 100) for p in T.build_sequence(hdr)["patches"] + T.pack_greys(hdr)
                  if p["kind"] in ("grey", "white")}
        pairs = list(f["map"])
        # controls the user found by hand count as measured points too, and override that grey outright
        mine = [{"point": P, "level": levels[pid], "channel": "?", "size": 0}
                for pid, P in (f.get("overrides") or {}).items() if pid in levels]
        # the user's findings win: drop measured points that disagree with them (same control, nearly
        # the same grey, or out of order with them)
        def agrees(q):
            return all(q["point"] != m["point"] and abs(q["level"] - m["level"]) > 4 and
                       (q["point"] - m["point"]) * (q["level"] - m["level"]) > 0 for m in mine)
        pairs = sorted([q for q in pairs if agrees(q)] + mine, key=lambda q: q["level"])
        out["suggest"] = {pid: point_for_level(pairs, L, finder_labels(cfg)) for pid, L in levels.items()}
        out["suggest"].update({k: v for k, v in (f.get("overrides") or {}).items() if k in levels})
    if f.get("overrides") and not f.get("map"):
        out["map"] = []
        out["suggest"] = dict(f["overrides"])
    # the multipoint guide: for every control, which pack grey to play
    src, gpairs = None, [(q["point"], q["level"]) for q in (pairs if f.get("map") else [])]
    if hdr and len(gpairs) < 2:          # no finder run here yet: borrow another profile's DV finder map
        for other in sorted(load_settings()["tvs"]):
            om = (guide_state(other, "dv")[1].get("finder") or {}).get("map") or []
            if other != name and len(om) >= 2:
                src, gpairs = other, [(q["point"], q["level"]) for q in om]
                break
    out["guide"] = control_guide(control_levels(gpairs, finder_labels(cfg), hdr), hdr)
    out["guide_estimated"] = bool(hdr and (src or len(gpairs) < 2))
    out["guide_source"] = src
    if lg_hdr_points(name, mode):
        # The G4's HDR menu names each point by its PQ code, and there's a file at exactly that code:
        # no estimate and no point finder needed. Above PQ 80 % the TV tone-maps: those points stay put.
        out.update(exact=True, guide_estimated=False, guide_source=None, labels=list(T.LG_HDR_POINTS),
                   guide=[{"control": n, "level": round(100 * n / 1023, 1), "pid": f"P{n}", "grey": round(100 * n / 1023, 1)}
                          for n in T.LG_HDR_POINTS if n / 1023 <= HDR_ADJUST_MAX],
                   leave=[n for n in T.LG_HDR_POINTS if n / 1023 > HDR_ADJUST_MAX])
    elif lg_dv_points(name, mode):
        # The DV menu keeps percentage labels (2.5 ... 100). Assumed: the same 22 points as the HDR10 menu, in
        # order (the point finder put the DV 20 / 40 / 60 controls within ~1 % of HDR10's 435 / 588 / 685).
        pairs = list(zip(LG22_LABELS, T.LG_HDR_POINTS))
        out.update(exact=True, dv_assumed=True, guide_estimated=False, guide_source=None, labels=list(LG22_LABELS),
                   guide=[{"control": lab, "level": round(100 * n / 1023, 1), "pid": f"P{n}", "grey": round(100 * n / 1023, 1)}
                          for lab, n in pairs if n / 1023 <= HDR_ADJUST_MAX],
                   leave=[lab for lab, n in pairs if n / 1023 > HDR_ADJUST_MAX])
        if "cinema" in name.lower():
            # each control plays the file nearest the grey it measurably acts on (a same-signal pairing was tried
            # 2026-12-05 and dropped: a 7.5 Send didn't move Grey 7.5 %)
            out.update(dv_cinema=True, leave=[100], guide=[
                {"control": lab, "level": round(100 * n / 1023, 1), "pid": pid, "grey": round(100 * c / 1023, 1)}
                for lab, n in LG_DV_CINEMA_CODES.items() for pid, c in [nearest_dv_grey(n)]])
    return out


# DV Cinema (menu "Cinema User", TV name dolbyHdrCinemaBright): PQ code (0-1023) each 22-point control acts on. The
# controls sit at a fixed light output (1445 nits x label ^ 2.2, which also gives the HDR10 menu codes), and this
# mode is brighter, so they act on darker greys. From the output curve measured 2026-12-04. Confirmed at 60 (Blue +10
# moved 642 by 3.6 %, 617 / 664 / 685 by under 0.5 %). 2.5 is an extrapolation.
LG_DV_CINEMA_CODES = {2.5: 82, 5: 157, 7.5: 211, 10: 258, 15: 334, 20: 392, 25: 436, 30: 479, 35: 514, 40: 546, 45: 573,
                      50: 598, 55: 622, 60: 644, 65: 665, 70: 683, 75: 700, 80: 716, 85: 731, 90: 745, 95: 758}


def nearest_dv_grey(code):
    """(patch id, its PQ code) of the Dolby Vision grey file closest to a PQ code."""
    greys = [(p, int(p[1:]) if p[0] == "P" else 10.23 * float(p[1:])) for p, _, lv in T.pack_manifest("dv")
             if lv and re.fullmatch(r"P\d+|G[\d.]+", p)]
    return min(greys, key=lambda g: abs(g[1] - code))


def lg_dv_points(name, mode):
    """Dolby Vision on an LG TV with the 22-point menu: one point file per menu point (DV-31 .. DV-52)."""
    cfg = load_settings()["tvs"].get(name, {})
    if not (mode == "dv" and int(cfg.get("points", 20) or 20) == 22 and cfg.get("brand", "lg") == "lg"):
        return False
    # the pairing is assumed: a profile with its own point-finder result keeps that (DV Cinema Home measured 3-4
    # PQ points below the HDR10 codes)
    return len((guide_state(name, mode)[1].get("finder") or {}).get("map") or []) < 2


HDR_ADJUST_MAX = 0.80     # PQ: above this the TV tone-maps / clips, so it's not adjusted


def lg_hdr_points(name, mode):
    """HDR10 (and HGiG) on an LG TV with the 22-point menu: the menu shows PQ codes, one file per point."""
    cfg = load_settings()["tvs"].get(name, {})
    return mode in ("hdr10", "hgig") and int(cfg.get("points", 20) or 20) == 22 and cfg.get("brand", "lg") == "lg"


# ---------------------------------------------------------------- full sweep -> clicks to enter, every menu point
# Works without any TV API: a full grey sweep (the point-finder video), a per-point model, and the owner enters
# the suggested clicks by remote, then sweeps again. Round 1 uses the prior; each later round learns, per point
# and channel, how far one click actually moved things (secant update from the previous round).
CLICK_PRIOR = 0.008        # one click moves R/G, B/G (or Y, with equal R/G/B clicks) by about 0.8 % (as wbTip)
CLICK_MAX = 3              # clicks per channel per point per round
SENS_BOUNDS = (0.3, 3.0)   # learned sensitivity kept within these multiples of the prior
SECANT_NOISE = 0.002       # changes smaller than this are noise: no learning from them
WB_RANGE = 50              # the LG white balance values stop at -50 / +50
LUMA_OK = 0.03             # Y within 3 % of target counts as on target for the luma part


def menu_points(name, mode):
    """[(label, level as a fraction of the signal)] of the TV's multipoint menu."""
    if lg_hdr_points(name, mode):
        return [(n, n / 1023) for n in T.LG_HDR_POINTS]
    labels = finder_labels(load_settings()["tvs"].get(name, {}))
    if not MODES[mode]:
        return [(c, c / 100) for c in labels]
    lv = {r["control"]: r["level"] for r in finder_state(name, mode).get("guide", [])}
    return [(c, lv.get(c, c) / 100) for c in labels]


def sweep_at(greys, meas, L):
    """(XYZ, level) at signal level L from a sweep. greys: [(level the file really shows, id)], sorted.
    A point at a sweep grey (within 0.3 %, more than the files' rounding) takes that reading and its real
    level; otherwise straight-line between the two greys around it, at L. (None, None) outside the sweep."""
    for lv, pid in greys:
        if abs(lv - L) < 0.003:
            return meas[pid], lv
    for (l0, p0), (l1, p1) in zip(greys, greys[1:]):
        if l0 < L < l1:
            w = (L - l0) / (l1 - l0)
            return [a + (b - a) * w for a, b in zip(meas[p0], meas[p1])], L
    return None, None


LUMA_HDR_MAX = 300.0      # HDR: brightness clicks only up to 300 nits (above it the TV starts its roll-off)
LUMA_CURVE = 0.06         # SDR: measured gamma this far from the target = fix the Gamma setting, not 22 points
LUMA_SHIFT = 0.10         # HDR: every point off the same way by more than this = a mode setting, not the points


def clicks_view(name, mode):
    """The clicks-to-enter table for the latest full sweep of this mode (None if there is none)."""
    path, st = guide_state(name, mode)
    sweeps = st.get("sweeps") or []
    if not sweeps:
        return None
    sw = sweeps[-1]
    meas, hdr, tint = sw["meas"], MODES[mode], tint_only(mode)
    rounds = st.get("wb_rounds") or []
    prev = rounds[-1] if rounds else None
    entered = bool(prev and prev["sweep_time"] == sw["time"])      # clicks entered, not re-measured yet
    base = prev if (prev and not entered) else (rounds[-2] if entered and len(rounds) > 1 else None)
    W = meas.get("FW")
    Yw = W[1] if W else None
    gamma = tv_gamma(name)
    src = T.meas_source(meas)
    greys = sorted((T.sig_level(p["level"], hdr, src), p["id"]) for p in T.finder_sequence(hdr)["patches"]
                   if p["kind"] == "grey" and meas.get(p["id"]))
    if not hdr and Yw and not any(abs(lv - 1) < 1e-3 for lv, _ in greys):
        greys.append((1.0, "FW"))
    files = {pid: fn for pid, fn, _ in T.pack_manifest(mode)}
    rows = []
    for idx, (label, L) in enumerate(menu_points(name, mode)):
        row = {"label": label, "level": round(L * 100, 2), "idx": idx}
        if hdr and L > HDR_ADJUST_MAX:
            rows.append(dict(row, status="leave"))      # tone-mapped / clipped: not adjusted
            continue
        XYZ, Ls = sweep_at(greys, meas, L)
        if not XYZ:
            rows.append(dict(row, status="not_in_sweep"))
            continue
        Y = XYZ[1]
        rgb = T.xyz_to_rgb709(XYZ)
        g = rgb[1] if rgb[1] > 0 else 1e-9
        tgt = None if tint else (T.pq_decode(Ls) if hdr else (Yw * Ls ** gamma if Yw else None))
        row.update(Y=Y, targetY=tgt, sig=round(Ls * 100, 3), qR=rgb[0] / g - 1, qB=rgb[2] / g - 1, de=T.white_de(XYZ),
                   t=(Y / tgt - 1) if tgt else None)
        if hdr and lg_hdr_points(name, mode):
            row["file"] = files.get(f"P{label}")
        rows.append(dict(row, status="low_conf") if Y < LOW_CONF_Y else row)
    # Brightness (Luma, equal R/G/B clicks) only for what the points can fix: not DV, in HDR only up to the
    # roll-off, and not when the whole curve is off - that's the Gamma setting / picture mode, not 22 points.
    luma_note, luma_on = None, not tint
    judged = [r for r in rows if "status" not in r and r.get("t") is not None]
    if luma_on and not hdr:
        gs = [math.log(r["Y"] / Yw) / math.log(r["sig"] / 100) for r in judged if 20 <= r["level"] <= 90 and r["Y"] > 0]
        if gs:
            gm = sum(gs) / len(gs)
            if abs(gm - gamma) > LUMA_CURVE:
                luma_on = False
                luma_note = (f"The whole brightness curve is off: measured gamma {gm:.2f} against the target {gamma:.2f}. "
                             "That's the TV's Gamma setting (or the app's target for this mode), not something to fix "
                             "point by point, so no brightness clicks until it matches.")
    if luma_on and hdr:
        ts = sorted(r["t"] for r in judged if r["targetY"] <= LUMA_HDR_MAX)
        if ts and (all(t > LUMA_SHIFT for t in ts) or all(t < -LUMA_SHIFT for t in ts)):
            luma_on = False
            luma_note = (f"Every point up to {LUMA_HDR_MAX:.0f} nits is {'brighter' if ts[0] > 0 else 'darker'} than the HDR "
                         f"target (by {100 * min(abs(t) for t in ts):.0f}% or more): check the picture mode first "
                         "(Dynamic Tone Mapping off, peak brightness), so no brightness clicks for now.")
    learned = 0
    for row in rows:
        if "status" in row:
            continue
        key, L, qR, qB, t = str(row["label"]), row["level"] / 100, row["qR"], row["qB"], row["t"]
        use_t = (luma_on and t is not None and abs(t) > LUMA_OK and not (hdr and row["targetY"] > LUMA_HDR_MAX)
                 and not (L >= 0.999 and not hdr))
        # sensitivity: the previous round's, updated from what its clicks actually did (secant)
        s = dict((base or {}).get("sens", {}).get(key) or {"R": CLICK_PRIOR, "B": CLICK_PRIOR, "Y": CLICK_PRIOR})
        pr = (base or {}).get("rows", {}).get(key)
        if pr:
            for ch, dq, dc in (("R", qR - pr["qR"], pr["R"] - pr["G"]), ("B", qB - pr["qB"], pr["B"] - pr["G"]),
                               ("Y", (t - pr["t"]) if (t is not None and pr.get("t") is not None) else 0.0, pr["G"])):
                if abs(dc) >= 1 and abs(dq) >= SECANT_NOISE and dq / dc > 0:
                    s[ch] = min(max(dq / dc, CLICK_PRIOR * SENS_BOUNDS[0]), CLICK_PRIOR * SENS_BOUNDS[1])
                    learned += 1
        cL = -t / s["Y"] if use_t else 0.0
        R, G, B = -qR / s["R"] + cL, cL, -qB / s["B"] + cL
        if L >= 0.999 and R > 0:          # 100 %: lower green and blue rather than raise red
            G, B, R = G - R, B - R, 0.0
        raw = [R, G, B]
        cl = [max(-CLICK_MAX, min(CLICK_MAX, round(v))) for v in raw]
        ok = grey_ok(qR, qB, row["de"]) and not use_t
        if ok or not any(cl):
            cl, ok = [0, 0, 0], True
        row.update(R=cl[0], G=cl[1], B=cl[2], raw=[round(v, 2) for v in raw], luma=use_t,
                   clamped=not ok and any(abs(round(v)) > CLICK_MAX for v in raw), sens=s,
                   status="ok" if ok else "adjust")
    # what the menu shows now, and what to set it to (the owner types values, not differences)
    menu = st.get("wb_menu")
    if menu and all(len(menu.get(C) or []) == len(rows) for C in "RGB"):
        for row in rows:
            now = {C: menu[C][row["idx"]] for C in "RGB"}
            row["now"] = now
            if row.get("status") in ("adjust", "ok"):
                row["set"] = {C: max(-WB_RANGE, min(WB_RANGE, now[C] + row[C])) for C in "RGB"}
                row["at_limit"] = any(abs(now[C] + row[C]) > WB_RANGE for C in "RGB")
    rows.sort(key=lambda r: (r["level"] < 99.9, r["level"]))      # 100 % first
    return {"sweep_time": sw["time"], "meter": meter_label(sw.get("meter")), "round": len(rounds) + (0 if entered else 1),
            "entered": entered, "learned": learned, "tint_only": tint, "exact": lg_hdr_points(name, mode),
            "luma_note": luma_note, "menu": ({k: menu.get(k) for k in ("source", "time", "method", "gain", "offset")}
                                             if menu else None), "prior": CLICK_PRIOR, "max": CLICK_MAX, "rows": rows, "sweeps": len(sweeps)}


def record_clicks_entered(name, mode):
    """The owner entered the table's clicks: keep them (and the sensitivities used) for the next round's learning."""
    v = clicks_view(name, mode)
    if not v or v["entered"]:
        return v
    path, st = guide_state(name, mode)
    st.setdefault("wb_rounds", []).append({
        "time": datetime.now().isoformat(timespec="seconds"), "sweep_time": v["sweep_time"],
        "rows": {str(r["label"]): {k: r.get(k) for k in ("qR", "qB", "t", "R", "G", "B", "level")}
                 for r in v["rows"] if r["status"] in ("adjust", "ok")},
        "sens": {str(r["label"]): r["sens"] for r in v["rows"] if r.get("sens")}})
    st["wb_rounds"] = st["wb_rounds"][-20:]
    menu = st.get("wb_menu")
    if menu:
        for r in v["rows"]:
            if r.get("set"):
                for C in "RGB":
                    menu[C][r["idx"]] = r["set"][C]
        menu["time"] = datetime.now().isoformat(timespec="seconds")
        menu["source"] = "updated with the entered clicks"
    T.save_state(path, st)
    return clicks_view(name, mode)


def sim_wb_round(name, mode):
    """Demo TV: the clicks the owner was last told to enter (if not measured since)."""
    st = guide_state(name, mode)[1]
    rounds, sweeps = st.get("wb_rounds") or [], st.get("sweeps") or []
    if not rounds or not sweeps or rounds[-1]["sweep_time"] != sweeps[-1]["time"]:
        return {}
    return {f"p20:{C}:{int(round(r['level']))}": r[C] for r in rounds[-1]["rows"].values() for C in "RGB" if r.get(C)}


def run_finder(name, mode, phase):
    global SIM_TV
    hdr = MODES[mode]
    seq = T.finder_sequence(hdr)
    JOB.reset()
    JOB.phase, JOB.tv, JOB.hdr, JOB.started, JOB.kind = "starting", name, hdr, time.time(), "finder"
    JOB.patches = [{"id": p["id"], "name": p["name"], "kind": p["kind"], "Y": None, "done": False} for p in seq["patches"]]

    def on_event(kind, **kw):
        if kind == "waiting":
            JOB.phase = "waiting"
        elif kind == "synced":
            JOB.phase = "measuring"
        elif kind == "reading":
            JOB.readings.append({"t": time.time(), "Y": kw.get("Y")})
        elif kind == "patch_start":
            JOB.index = kw["index"]
        elif kind == "patch":
            JOB.patches[kw["index"]].update(done=True, Y=kw["XYZ"][1] if kw["XYZ"] else None)

    GUIDE.patch = None
    video = pattern_source() == "video"
    try:
        if SIM:
            if SIM_TV is None or SIM_TV.hdr != hdr:
                SIM_TV = T.SimTV(hdr, None, seed=sum(map(ord, name)) % 1000)
            SIM_TV.s["p20_shift"] = 0.10          # demo TV: each control acts 10% above its label
            if phase == "sweep":
                SIM_TV.s["p20_shift"] = 0.0               # demo: controls act at their labels for the clicks table
                SIM_TV.apply(sim_wb_round(name, mode))    # demo: the owner entered the last suggested clicks
            if phase == "nudged":
                SIM_TV.apply({f"p20:{c}:{P}": FINDER_NUDGE for c, P in FINDER_POINTS})
        with LOCK:
            if video or SIM:
                meter = SlowSim(SIM_TV, hdr, play_at=2.0, ids=seq) if SIM else current_meter()
                meas = T.sweep(meter, hdr, verbose=False, on_event=on_event, cancel=JOB.cancel, seq=seq)
            else:
                if hdr and pattern_source() != "lg":
                    raise RuntimeError("The point finder needs the pattern video in HDR. Switch to Pattern videos in step 1.")
                meter = current_meter()
                JOB.phase = "measuring"
                shower = display()
                meas = T.sweep_direct(meter, hdr, lambda p: shower.show_patch(p, mode=mode), on_event=on_event,
                                      cancel=JOB.cancel, seq=seq)
        if SIM and phase == "nudged":
            SIM_TV.apply({f"p20:{c}:{P}": -FINDER_NUDGE for c, P in FINDER_POINTS})   # demo: put them back
        meas.pop("_missed", None)
        path, st = guide_state(name, mode)
        if phase == "sweep":
            # a full grey sweep for the clicks table: its own list, the point finder's passes are left alone
            st.setdefault("sweeps", []).append({"time": datetime.now().isoformat(timespec="seconds"),
                                                "meas": meas, "meter": meter_tag()})
            st["sweeps"] = st["sweeps"][-10:]
            T.save_state(path, st)
            JOB.phase = "done"
            return
        f = st.setdefault("finder", {})
        if phase == "base":
            st["finder"] = {"base": meas, "base_meter": meter_tag()}
        else:
            cfg = load_settings()["tvs"].get(name, {})
            fmap = finder_map(f["base"], meas, hdr, finder_grid(cfg))
            if len(fmap) < 2:
                # keep the failed pass for analysis, without marking the finder as done
                f.setdefault("failed", []).append({"time": datetime.now().isoformat(timespec="seconds"), "nudged": meas})
                T.save_state(path, st)
                raise RuntimeError("The nudges didn't show up clearly enough to find the controls. Check the four "
                                   "changes were made (+10 each), then measure the nudged pass again.")
            f["nudged"], f["map"] = meas, fmap
            _append(name, f"\n## Point finder ({mode}) {datetime.now():%Y-%m-%d %H:%M}\n" +
                    "".join(f"- TV {p['point']}% control ({p['channel']}) acts on the {p['level']:.1f}% grey "
                            f"(change {p['size']:+.1f}%)\n" for p in f["map"]))
        T.save_state(path, st)
        JOB.phase = "done"
    except T.Cancelled:
        JOB.phase = "cancelled"
    except Exception as e:
        JOB.phase, JOB.error = "error", str(e)


def clip_view(c):
    """One saved clip-finder pass, with what the page and the report show."""
    r = c["result"]
    notes = []
    if r["peak"] > METER_MAX_Y:
        notes.append("peak above the meter's rated range")
    return dict(r, time=c["time"], notes=notes, meter=meter_label(c.get("meter")))


def run_clipfinder(name, mode):
    """HGiG: play the clip-finder video; find the step where the TV stops getting brighter. Measure only."""
    global SIM_TV
    seq = T.clip_sequence()
    JOB.reset()
    JOB.phase, JOB.tv, JOB.hdr, JOB.started, JOB.kind = "starting", name, True, time.time(), "clip"
    JOB.patches = [{"id": p["id"], "name": p["name"], "kind": p["kind"], "Y": None, "done": False} for p in seq["patches"]]

    def on_event(kind, **kw):
        if kind == "waiting":
            JOB.phase = "waiting"
        elif kind == "synced":
            JOB.phase = "measuring"
        elif kind == "reading":
            JOB.readings.append({"t": time.time(), "Y": kw.get("Y")})
        elif kind == "patch_start":
            JOB.index = kw["index"]
        elif kind == "patch":
            JOB.patches[kw["index"]].update(done=True, Y=kw["XYZ"][1] if kw["XYZ"] else None)

    GUIDE.patch = None
    try:
        if not SIM and pattern_source() != "video":
            raise RuntimeError("The clip finder is a video: switch to Pattern videos in step 1.")
        if SIM and (SIM_TV is None or SIM_TV.hdr is not True):
            SIM_TV = T.SimTV(True, None, seed=sum(map(ord, name)) % 1000)
        with LOCK:
            meter = SlowSim(SIM_TV, True, play_at=2.0, ids=seq) if SIM else current_meter()
            meas = T.sweep(meter, True, verbose=False, on_event=on_event, cancel=JOB.cancel, seq=seq)
        meas.pop("_missed", None)
        res = T.clip_point(meas)
        now = datetime.now().isoformat(timespec="seconds")
        path, st = guide_state(name, mode)
        st.setdefault("clip", []).append({"time": now, "meas": meas, "result": res, "meter": meter_tag()})
        T.save_state(path, st)
        v = clip_view(st["clip"][-1])
        _append(name, f"\n## HGiG clip finder ({mode}) {now}\n"
                      f"Clip about {v['peak']:.0f} nits (measured peak, reached by the {v['clip'] or '400 or lower'} nit step); "
                      f"set the console's max brightness to the nearest setting at or above {v['peak']:.0f}"
                      f"{' (' + ', '.join(v['notes']) + ')' if v['notes'] else ''}\n" +
                      "".join(f"- {s['nits']} nits: {s['Y']:.1f} cd/m2\n" for s in res["steps"]))
        JOB.result = v
        JOB.phase = "done"
    except T.Cancelled:
        JOB.phase = "cancelled"
    except Exception as e:
        JOB.phase, JOB.error = "error", str(e)


# ======================================================================== live meter

class Live:
    def __init__(self):
        self.on = False
        self.data = None
        self.hdr = False
        self.thread = None

    def start(self, hdr):
        self.hdr = hdr
        if self.on:
            return
        self.on = True
        self.thread = threading.Thread(target=self.loop, daemon=True)
        self.thread.start()

    def stop(self):
        self.on = False

    def loop(self):
        sim_tv = T.SimTV(False) if SIM else None
        pats = T.build_sequence(False)["patches"]
        i = 0
        while self.on:
            if JOB.phase in ("starting", "waiting", "measuring"):
                time.sleep(0.5)
                continue
            with LOCK:
                if SIM:
                    p = pats[(i // 6) % len(pats)]
                    i += 1
                    XYZ = sim_tv.render(p)
                    XYZ = tuple(v * (1 + random.gauss(0, 0.002)) for v in XYZ)
                    time.sleep(0.5)
                else:
                    meter = HUB.get()
                    t0, t1, XYZ = meter.read()
            if XYZ:
                self.data = live_analysis(XYZ, self.hdr)
                self.data["t"] = time.time()


def live_analysis(XYZ, hdr):
    x, y = T.xyz_to_xy(*XYZ)
    r, ang = T.polar((x, y))
    out = {"Y": XYZ[1], "x": x, "y": y, "uv": T.upvp(x, y), "d65_uv": T.upvp(*T.D65)}
    if r < 0.03:
        rgb = T.xyz_to_rgb709(XYZ)
        out.update(kind="white", bal=[c / XYZ[1] for c in rgb] if XYZ[1] > 0 else [1, 1, 1],
                   de=T.white_de(XYZ))
        mx, mn = max(range(3), key=lambda k: out["bal"][k]), min(range(3), key=lambda k: out["bal"][k])
        names = ("Red", "Green", "Blue")
        out["advice"] = ("White is on target." if out["bal"][mx] - out["bal"][mn] <= 0.01 else
                         f"{names[mx]} is high and {names[mn]} is low: lower {names[mx]} or raise {names[mn]}.")
    else:
        tg = T.colour_targets(hdr)
        um, vm = out["uv"]
        name = min(tg, key=lambda n: math.hypot(um - T.upvp(*tg[n]["xy"])[0], vm - T.upvp(*tg[n]["xy"])[1]))
        rt, at = T.polar(tg[name]["xy"])
        out.update(kind="colour", name=name, sat=(r / rt - 1) * 100, hue=T.wrap(ang - at),
                   tuv=T.upvp(*tg[name]["xy"]))
    return out


LIVE = Live()


# ======================================================================== meter check

def meter_check():
    steps = []
    if SIM:
        return {"steps": [{"ok": True, "text": "Demo mode - a simulated meter is used."}]}
    path = shutil.which("spotread")
    if not path:
        return {"steps": [{"ok": False, "text": "ArgyllCMS isn't installed (spotread not found). "
                                                 "Install it with: brew install argyll-cms"}]}
    steps.append({"ok": True, "text": f"ArgyllCMS found ({path})."})
    env = dict(os.environ)
    env.setdefault("ARGYLL_EXCLUDE_SERIAL_SCAN",
                   "/dev/cu.Bluetooth-Incoming-Port;/dev/tty.Bluetooth-Incoming-Port;/dev/cu.debug-console")
    try:
        out = subprocess.run(["spotread", "-?"], capture_output=True, text=True, timeout=30, env=env)
        ports = re.findall(r"^\s*(\d+)\s*=\s*'([^']+)'", out.stdout + out.stderr, re.M)
    except subprocess.TimeoutExpired:
        ports = []
    meters = [d for n, d in ports if not d.startswith("/dev/")]
    if not meters:
        steps.append({"ok": False, "text": "No meter found. Unplug and replug it straight into the Mac, "
                                           "and quit Calibrite PROFILER."})
        return {"steps": steps}
    steps.append({"ok": True, "text": f"Meter found: {meters[0]}."})
    with LOCK:
        meter = HUB.get()
        times, ys = [], []
        for _ in range(3):
            t0, t1, XYZ = meter.read()
            if XYZ is None:
                steps.append({"ok": False, "text": "The meter didn't return a reading."})
                return {"steps": steps}
            times.append(t1 - t0)
            ys.append(XYZ[1])
    avg = sum(times) / len(times)
    steps.append({"ok": True, "text": f"Readings: {', '.join(f'{y:.1f}' for y in ys)} cd/m², "
                                      f"{avg:.1f}s each ({'fast mode' if meter.mode == 'persistent' else 'slower mode'})."})
    if avg > 4:
        steps.append({"ok": False, "text": "Readings are slow - dark patches will be skipped."})
    return {"steps": steps}


# ======================================================================== HTTP

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else (json.dumps(body) if ctype == "application/json" else body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype + ("; charset=utf-8" if "text" in ctype or "json" in ctype else ""))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _send_clip(self, path):
        m = re.match(r"^/clips/(hdr10|dv)/([A-Z0-9]+)\.mp4$", path)
        fn = os.path.join(HERE, "clips", m.group(1), m.group(2) + ".mp4") if m else None
        if not fn or not os.path.exists(fn):
            return self._send(404, {"error": "no such clip"})
        size = os.path.getsize(fn)
        start, end = 0, size - 1
        rng = self.headers.get("Range")
        if rng:
            mm = re.match(r"bytes=(\d*)-(\d*)", rng)
            if mm:
                if mm.group(1):
                    start = int(mm.group(1))
                    end = int(mm.group(2)) if mm.group(2) else size - 1
                else:
                    start = max(0, size - int(mm.group(2)))
                end = min(end, size - 1)
        with open(fn, "rb") as f:
            f.seek(start)
            data = f.read(end - start + 1)
        self.send_response(206 if rng else 200)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(len(data)))
        if rng:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        self.wfile.write(data)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}") if n else {}

    def _local(self):
        return self.client_address[0] in ("127.0.0.1", "::1", "::ffff:127.0.0.1")

    def _token(self, qs):
        return self.headers.get("X-TVCal-Token") or qs.get("t") or ""

    def _authed(self, qs):
        if self._local():
            return True
        tok = self.headers.get("X-TVCal-Token") or qs.get("t")
        return bool(tok) and tok in load_settings().get("phones", {})

    def do_GET(self):
        global LAST_ACTIVITY
        LAST_ACTIVITY = time.time()
        u = urlparse(self.path)
        qs = {k: v[0] for k, v in parse_qs(u.query).items()}
        if u.path == "/api/version":
            return self._send(200, {"app": "tvcal", "version": APP_VERSION, "pid": os.getpid(),
                                    "healthy": os.path.isdir(HERE)})
        if u.path != "/" and not self._authed(qs):
            return self._send(403, {"error": "Pair this device first."})
        if u.path == "/api/phone/pattern":
            ph = phone_for(self._token(qs))
            if not ph.connected():
                ph.first_seen = time.time()
            ph.last_seen = time.time()
            ph.device = qs.get("device", ph.device)
            ph.external = qs.get("ext") == "1"
            ph.ext_name = qs.get("extname", "")
            ph.cam_ready = qs.get("cam") == "1"
            ph.model = qs.get("model", ph.model)
            return self._send(200, {"seq": ph.seq, "pattern": ph.pattern, "measure": ph.mseq})
        if u.path == "/api/profiles":
            return self._send(200, {"profiles": [profile_summary(p, m) for m, p in load_profiles().items()],
                                    "current": PHONE.model})
        if u.path == "/api/phone/status":
            with PHONES_LOCK:
                every = list(PHONES.values())
            return self._send(200, {**PHONE.status(),
                                    "phones": [p.view() for p in sorted(every, key=lambda p: p.first_seen)
                                               if p.connected()]})
        if u.path == "/":
            return self._send(200, page_html(), "text/html")
        if u.path.startswith("/clips/"):
            return self._send_clip(u.path)
        if u.path == "/api/guide":
            return self._send(200, guide_view(qs["name"], qs.get("mode", "sdr")))
        if u.path == "/api/guide/live":
            return self._send(200, {**GUIDE.view(), "autoplay": AUTO.view()})
        if u.path == "/api/tvs":
            s = load_settings()
            names = discover_tvs(s)
            save_settings(s)
            return self._send(200, {"tvs": [{"name": n, **s["tvs"][n]} for n in names], "sim": SIM,
                                    "pro": bool(s.get("pro")), "meter": s.get("meter", "hl"),
                                    "lg_ip": s.get("lg_ip", ""), "lg_range": s.get("lg_range", "limited"),
                                    "spotread_args": s.get("spotread_args", "-y n"),
                                    "source": s.get("source", "video"), "autoplay": bool(s.get("autoplay"))})
        if u.path == "/api/tv":
            return self._send(200, tv_view(qs["name"], qs.get("hdr") == "1"))
        if u.path == "/api/job":
            v = {**JOB.view(), "autoplay": AUTO.view()}
            if LAST_MEASURE.get("restarting"):
                v["phase"] = "starting"        # between the old run stopping and the new one starting
            return self._send(200, v)
        if u.path == "/api/live":
            return self._send(200, {"on": LIVE.on, "data": LIVE.data})
        return self._send(404, {"error": "not found"})

    def do_POST(self):
        global LAST_ACTIVITY
        LAST_ACTIVITY = time.time()
        u = urlparse(self.path)
        b = self._body()
        qs = {k: v[0] for k, v in parse_qs(u.query).items()}
        if u.path == "/api/phone/pair":
            global PAIR_CODE
            if str(b.get("code", "")).strip() != PAIR_CODE:
                PHONE.bad_codes += 1
                if PHONE.bad_codes >= 8:                      # too many guesses: new code
                    PAIR_CODE, PHONE.bad_codes = f"{secrets.randbelow(10000):04d}", 0
                return self._send(403, {"error": "That code doesn't match. Check the code shown in tvcal on the laptop."})
            tok = secrets.token_hex(16)
            s = load_settings()
            s.setdefault("phones", {})[tok] = {"device": b.get("device", "iPhone"),
                                               "paired": datetime.now().isoformat(timespec="seconds")}
            save_settings(s)
            return self._send(200, {"token": tok, "mac": socket.gethostname().split(".")[0]})
        if not self._authed(qs):
            return self._send(403, {"error": "Pair this device first."})
        if u.path == "/api/phone/log":
            with open(os.path.join(APP_DIR, "phone.log"), "a", encoding="utf-8") as f:
                f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S}  {b.get('model', '')}  {str(b.get('line', ''))[:500]}\n")
            return self._send(200, {"ok": True})
        if u.path == "/api/phone/reading":
            phone_for(self._token(qs)).deliver(int(b.get("seq", 0)), b)
            return self._send(200, {"ok": True})
        if u.path == "/api/bridge/start":
            if JOB.phase in ("starting", "waiting", "measuring"):
                return self._send(409, {"error": "Something is already measuring."})
            if not tv_panels().get(b.get("name")):
                return self._send(409, {"error": "Choose what kind of screen this TV is first."})
            if not training_phones():
                return self._send(409, {"error": "Start the camera in TV Cal Lab on at least one iPhone first "
                                                 "(Lab mode: Start the camera, then measure the darkness)."})
            sig = "hdr10" if b.get("signal") == "hdr10" else "sdr"
            threading.Thread(target=run_bridge, args=(b["name"], bool(b.get("check")), sig), daemon=True).start()
            return self._send(200, {"ok": True})
        if u.path == "/api/profiles/rename":
            profs = load_profiles()
            if b.get("model") in profs:
                profs[b["model"]]["name"] = str(b.get("name", ""))[:60]
                save_profiles(profs)
            return self._send(200, {"ok": True})
        if u.path == "/api/profiles/delete_session":
            profs = load_profiles()
            p = profs.get(b.get("model"))
            if p and 0 <= int(b.get("index", -1)) < len(p["sessions"]):
                p["sessions"].pop(int(b["index"]))
                if p["sessions"]:
                    refit_profile(p)
                    p["camera"] = p["sessions"][0].get("camera") or p.get("camera")
                else:
                    profs.pop(b["model"])
                save_profiles(profs)
            return self._send(200, {"ok": True})
        if u.path == "/api/profiles/export":
            p = load_profiles().get(b.get("model"))
            if not p:
                return self._send(404, {"error": "No such profile."})
            os.makedirs(PROFILE_DIR, exist_ok=True)
            label = re.sub(r"[^A-Za-z0-9 _,()-]+", "_", p.get("name") or b["model"])
            fn = os.path.join(PROFILE_DIR, f"{label} camera profile.json")
            with open(fn, "w") as f:
                json.dump({"tvcal_camera_profile": 1, "model": b["model"], **p}, f, indent=1)
            if self._local():
                reveal(fn)
            return self._send(200, {"ok": True, "file": fn})
        if u.path == "/api/profiles/import":
            d = b.get("profile") or {}
            if not d.get("tvcal_camera_profile") or not d.get("model"):
                return self._send(400, {"error": "That isn't a TV Calibrator camera profile."})
            profs = load_profiles()
            p = profs.setdefault(d["model"], {"name": d.get("name", ""), "sessions": []})
            if not p.get("name"):
                p["name"] = d.get("name", "")
            have = {(x["tv"], x.get("date")) for x in p["sessions"]}
            added = 0
            for sess in d.get("sessions", []):
                if (sess.get("tv"), sess.get("date")) not in have:
                    p["sessions"].append(sess)
                    added += 1
            refit_profile(p)
            save_profiles(profs)
            return self._send(200, {"ok": True, "added": added})
        if u.path == "/api/tv/panel":
            s_ = load_settings()
            t_ = s_.get("tvs", {}).get(b.get("name"))
            if t_ is None:
                return self._send(404, {"error": "No such TV."})
            pn = b.get("panel") if b.get("panel") in PANELS else None
            t_["panel"] = pn
            save_settings(s_)
            profs = load_profiles()                    # its sessions now count for that kind of screen
            for p_ in profs.values():
                refit_profile(p_)
            save_profiles(profs)
            return self._send(200, {"ok": True})
        if u.path == "/api/bridge/finish":
            JOB.finish.set()
            return self._send(200, {"ok": True})
        if u.path == "/api/guide/extreme":
            # Save the live average of the peak or lowest grey (information only, drives no control)
            mode = b.get("mode", "sdr")
            pid = b.get("pid")
            if pid not in info_pids(MODES[mode]):
                return self._send(400, {"error": "Not a peak or lowest pattern."})
            p = GUIDE.patch
            rs = list(GUIDE.readings)
            if not p or p["id"] != pid or not rs:
                return self._send(409, {"error": "No reading of that pattern yet."})
            XYZ, n_avg, _ = settled_average(rs)
            e = {"time": datetime.now().isoformat(timespec="seconds"), "mode": mode,
                 "context": b.get("context"), "pid": pid, "XYZ": list(XYZ), "n": n_avg, "meter": meter_tag()}
            path, st = guide_state(b["name"], mode)
            st.setdefault("extremes", []).append(e)
            T.save_state(path, st)
            v = extreme_view(e)
            _append(b["name"], f"\n{mode.upper()} {e['context'] or ''} {T.pack_file(mode, pid)}: {v['Y']:.3f} cd/m2, "
                                  f"x {v['x']:.4f} y {v['y']:.4f}, dE {v['de']:.2f}"
                                  f"{' (' + ', '.join(v['notes']) + ')' if v['notes'] else ''} ({e['time']})\n")
            return self._send(200, v)
        if u.path == "/api/guide/restart":
            GUIDE.readings.clear()
            GUIDE.since = time.time()
            return self._send(200, {"ok": True})
        if u.path == "/api/guide/startover":
            # Cancel any measurement, hide the patterns, and drop the unfinished session for this TV and
            # mode so the next "Before" check starts clean. Meter options and TV settings are kept.
            JOB.cancel.set()
            for _ in range(50):                  # the sweep checks the cancel flag between readings
                if JOB.phase not in ("starting", "waiting", "measuring"):
                    break
                time.sleep(0.1)
            GUIDE.stop()
            if pattern_source() == "lg" and not SIM:
                try:
                    LG.off()
                except Exception:
                    pass
            path, st = guide_state(b["name"], b.get("mode", "sdr"))
            if st["guided"] and not st["guided"][-1].get("after"):
                st["guided"].pop()
            ov = (st.get("finder") or {}).get("overrides")
            st.pop("finder", None)
            if ov:
                st["finder"] = {"overrides": ov}
            T.save_state(path, st)
            GUIDE.tv, GUIDE.white_Y, GUIDE.basis = None, None, None
            GUIDE.readings.clear()
            if JOB.phase not in ("starting", "waiting", "measuring"):
                JOB.reset()
            return self._send(200, {"ok": True})
        if u.path == "/api/guide/show":
            if not SIM and pattern_source() == "lg" and not LG.connected():
                why = LG.check()
                if why:
                    return self._send(409, {"error": why})
            if not SIM and pattern_source() == "iphone" and not PHONE.connected():
                return self._send(409, {"error": "Open TV Calibrator on the iPhone and connect it to the TV first."})
            try:
                GUIDE.start(b["name"], b.get("mode", "sdr"))
                GUIDE.show(b["patch"])
            except Exception as e:
                return self._send(409, {"error": str(e)})
            AUTO.play(b.get("mode", "sdr"), b["patch"], restart=True)      # a selected pattern starts from the beginning
            return self._send(200, {"ok": True})
        if u.path == "/api/play":
            # auto-play one file (the by-eye charts); the live steps and measurements start theirs themselves
            if not AUTO.enabled():
                return self._send(409, {"error": "Auto-play is off (step 1, Pattern videos)."})
            AUTO.play(b.get("mode", "sdr"), b["pid"], restart=True)
            return self._send(200, {"ok": True})
        if u.path == "/api/play/stop":
            err = AUTO.stop()
            return self._send(200, {"ok": not err, "error": err})
        if u.path == "/api/finder/measure":
            if JOB.phase in ("starting", "waiting", "measuring"):
                return self._send(409, {"error": "Already measuring."})
            if b.get("phase", "base") not in ("base", "nudged", "sweep"):
                return self._send(400, {"error": "Unknown phase."})
            GUIDE.start(b["name"], b.get("mode", "sdr"))
            start_measure("finder", b["name"], b.get("mode", "sdr"), b.get("phase", "base"))
            return self._send(200, {"ok": True})
        if u.path == "/api/clicks/entered":
            return self._send(200, {"clicks": record_clicks_entered(b["name"], b.get("mode", "sdr"))})
        if u.path == "/api/clip/measure":
            if JOB.phase in ("starting", "waiting", "measuring"):
                return self._send(409, {"error": "Already measuring."})
            GUIDE.start(b["name"], b.get("mode", "hgig"))
            start_measure("clip", b["name"], b.get("mode", "hgig"), None)
            return self._send(200, {"ok": True})
        if u.path == "/api/finder/override":
            path, st = guide_state(b["name"], b.get("mode", "sdr"))
            ov = st.setdefault("finder", {}).setdefault("overrides", {})
            if b.get("point"):
                pt = float(b["point"])
                ov[b["pid"]] = int(pt) if pt == int(pt) else pt      # LG 22-point has 2.5 and 7.5
            else:
                ov.pop(b["pid"], None)
            T.save_state(path, st)
            return self._send(200, {"ok": True})
        if u.path == "/api/finder/reset":
            path, st = guide_state(b["name"], b.get("mode", "sdr"))
            ov = (st.get("finder") or {}).get("overrides")
            st.pop("finder", None)
            if ov:
                st["finder"] = {"overrides": ov}
            T.save_state(path, st)
            return self._send(200, {"ok": True})
        if u.path == "/api/guide/stop":
            GUIDE.stop()
            return self._send(200, {"ok": True})
        if u.path == "/api/guide/measure":
            if JOB.phase in ("starting", "waiting", "measuring"):
                return self._send(409, {"error": "Already measuring."})
            if not SIM and pattern_source() == "iphone" and not PHONE.connected():
                return self._send(409, {"error": "Open TV Calibrator on the iPhone and connect it to the TV first."})
            if not SIM and pattern_source() == "lg" and not LG.connected():
                why = LG.check()
                if why:
                    return self._send(409, {"error": why})
            GUIDE.start(b["name"], b.get("mode", "sdr"))
            start_measure("quick", b["name"], b.get("mode", "sdr"), b.get("which", "before"))
            return self._send(200, {"ok": True})
        if u.path == "/api/measure/restart":
            # Cancel the running measurement and start the same one again, waiting for the video's sync
            # from the top. With auto-play the file is launched again from the beginning.
            if not LAST_MEASURE:
                return self._send(409, {"error": "Nothing to restart."})
            LAST_MEASURE["restarting"] = True
            try:
                JOB.cancel.set()
                th = LAST_MEASURE.get("thread")
                if th:
                    th.join(15)
                if th and th.is_alive():
                    return self._send(409, {"error": "The measurement is still stopping; try again in a moment."})
                m = dict(LAST_MEASURE)
                start_measure(m["kind"], m["name"], m["mode"], m["arg"])
                for _ in range(40):            # until the new run has taken over the job
                    if JOB.phase in ("starting", "waiting", "measuring") and not JOB.cancel.is_set():
                        break
                    time.sleep(0.05)
            finally:
                LAST_MEASURE["restarting"] = False
            return self._send(200, {"ok": True, "autoplay": AUTO.view()})
        if u.path == "/api/lg/test":
            why = LG.check()
            if why:
                return self._send(409, {"error": why})
            try:
                LG.show_white() if b.get("what", "white") == "white" else LG.set({"kind": "black"})
            except Exception as e:
                return self._send(409, {"error": f"{e}"})
            return self._send(200, {"ok": True})
        if u.path == "/api/lg/off":
            LG.off()
            return self._send(200, {"ok": True})
        if u.path == "/api/settings":
            st_ = load_settings()
            for k in ("meter", "pro", "source", "lg_ip", "lg_range", "spotread_args", "autoplay"):
                if k in b:
                    st_[k] = b[k]
            save_settings(st_)
            if "spotread_args" in b:
                HUB.close()                      # the meter restarts with the new options
            if "lg_ip" in b:
                LG.client = None
            return self._send(200, {"ok": True})
        if u.path == "/api/phone/ack":
            phone_for(self._token(qs)).acknowledge(int(b.get("seq", 0)))
            return self._send(200, {"ok": True})
        if u.path == "/api/phone/show":
            if b.get("what") == "white":
                PHONE.set({"kind": "patch", "rgb": [1, 1, 1], "window": 0.1, "name": "100% white"})
            else:
                PHONE.set({"kind": "black"})
            return self._send(200, {"ok": True})
        if u.path == "/api/phone/forget":
            s = load_settings()
            s["phones"] = {}
            save_settings(s)
            return self._send(200, {"ok": True})
        if u.path == "/api/tvs":
            name = re.sub(r"[^A-Za-z0-9 _-]+", "", b.get("name", "")).strip()
            if not name:
                return self._send(400, {"error": "Give the TV a name."})
            s = load_settings()
            old_ = s["tvs"].get(name, {})
            s["tvs"][name] = {"points": int(b.get("points", 20)), "cms": b.get("cms", "samsung"),
                              "brand": b.get("brand", "other"), "panel": b.get("panel", old_.get("panel")),
                              "gamma": old_.get("gamma", 2.4)}
            save_settings(s)
            return self._send(200, {"ok": True, "name": name})
        if u.path == "/api/round/start":
            if JOB.phase in ("starting", "waiting", "measuring"):
                return self._send(409, {"error": "A round is already running."})
            path, st = state_for(b["name"], bool(b.get("hdr")))
            if st is None:
                return self._send(409, {"error": "old"})
            source = b.get("source", "video")
            if source == "lg" and not SIM:
                why = LG.check()
                if why:
                    return self._send(409, {"error": why})
            if source == "iphone":
                if not SIM and not (PHONE.connected() and PHONE.external):
                    return self._send(409, {"error": "The iPhone isn't connected to the TV. Open TV Calibrator on the "
                                                     "phone and connect it to the TV (HDMI adapter or AirPlay)."})
            meter_kind = b.get("meter", "hl")
            if meter_kind == "iphone":
                if not profile_for(PHONE.model):
                    return self._send(409, {"error": "Train the iPhone camera first (on any TV)."})
                if not SIM and not (PHONE.connected() and PHONE.cam_ready):
                    return self._send(409, {"error": "Start the camera in TV Calibrator on the iPhone first."})
            threading.Thread(target=run_job, args=(b["name"], bool(b.get("hdr")), source, meter_kind),
                             daemon=True).start()
            return self._send(200, {"ok": True})
        if u.path == "/api/round/cancel":
            JOB.cancel.set()
            return self._send(200, {"ok": True})
        if u.path == "/api/round/confirm":
            hdr = bool(b.get("hdr"))
            path, st = state_for(b["name"], hdr)
            if not st or not st.get("pending"):
                return self._send(409, {"error": "Nothing to confirm."})
            plan = st.pop("pending")
            sim_tv = T.SimTV(hdr, st.get("sim")) if SIM else None
            T.record_round(st, plan, bool(b.get("ok")), sim_tv)
            log_confirm(b["name"], hdr, len(st["rounds"]), plan, bool(b.get("ok")))
            if sim_tv:
                st["sim"] = sim_tv.s
            T.save_state(path, st)
            JOB.reset()
            return self._send(200, {"ok": True})
        if u.path == "/api/tv/reset":
            path = T.state_path(tv_key(b["name"]), bool(b.get("hdr")))
            if os.path.exists(path):
                os.remove(path)
            return self._send(200, {"ok": True})
        if u.path == "/api/tv/export":
            fn = export_tv(b["name"])
            if self._local():
                reveal(fn)
            return self._send(200, {"ok": True, "file": fn})
        if u.path == "/api/tv/rename":
            new = re.sub(r"[^A-Za-z0-9 _-]+", "", b.get("new", "")).strip()
            if not new:
                return self._send(400, {"error": "Give the TV a name."})
            why = rename_tv(b["name"], new)
            return self._send(409, {"error": why}) if why else self._send(200, {"ok": True, "name": new})
        if u.path == "/api/tv/delete":
            why = delete_tv(b["name"])
            return self._send(409, {"error": why}) if why else self._send(200, {"ok": True})
        if u.path == "/api/tv/folder":
            d = tv_folder(b["name"])
            if self._local():
                reveal(d)
            return self._send(200, {"ok": True, "folder": d})
        if u.path == "/api/tv/settings":
            s = load_settings()
            s["tvs"].setdefault(b["name"], {})
            s["tvs"][b["name"]].update({k: b[k] for k in ("points", "cms", "brand") if k in b})
            if b.get("gamma") in (2.2, 2.4, "2.2", "2.4"):
                s["tvs"][b["name"]]["gamma"] = float(b["gamma"])
            save_settings(s)
            return self._send(200, {"ok": True})
        if u.path == "/api/live/start":
            LIVE.start(bool(b.get("hdr")))
            return self._send(200, {"ok": True})
        if u.path == "/api/live/stop":
            LIVE.stop()
            return self._send(200, {"ok": True})
        if u.path == "/api/check":
            return self._send(200, meter_check())
        if u.path == "/api/quit" and self._local():
            self._send(200, {"ok": True})
            threading.Thread(target=shutdown, daemon=True).start()
            return
        return self._send(404, {"error": "not found"})


SERVER = None


def shutdown():
    time.sleep(0.3)
    GUIDE.stop()
    LIVE.stop()
    HUB.close()
    BONJOUR.stop()
    SERVER.shutdown()


def port_in_use(port):
    """True if something holds the port - including a stuck program that never accepts."""
    # Windows takes about 2 s to refuse a connection to a closed local port, longer than the
    # connect timeout below, so first try to claim the port: if that works, it is free.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind(("0.0.0.0", port))
            return False
        except OSError:
            pass
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(1.0)
        try:
            s.connect(("127.0.0.1", port))
            return True
        except ConnectionRefusedError:
            return False
        except OSError:          # timed out: something is there but stuck
            return True


_PAGE = None


def page_html():
    """The page, read once and kept: macOS can run the app from a temporary copy that vanishes
    (App Translocation), which used to leave a running copy that couldn't load its own page."""
    global _PAGE
    if _PAGE is None:
        with open(os.path.join(HERE, "tvcal_app.html"), encoding="utf-8") as f:
            _PAGE = f.read()
    return _PAGE


def running_instance(port):
    """Ask whatever is on the port who it is. Returns its /api/version reply, or None if it
    doesn't answer properly (stuck, crashed half-way, or not tvcal)."""
    import urllib.request
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/version", timeout=3) as r:
            d = json.load(r)
            return d if d.get("app") == "tvcal" else None
    except Exception:
        return None


def _is_tvcal(pid):
    try:
        if os.name == "nt":
            cmd = subprocess.run(["powershell", "-NoProfile", "-Command",
                                  f"(Get-CimInstance Win32_Process -Filter 'ProcessId={int(pid)}').CommandLine"],
                                 capture_output=True, text=True).stdout
            return "tvcal_app.py" in cmd
        cmd = subprocess.run(["ps", "-p", str(pid), "-o", "command="], capture_output=True, text=True).stdout
        return "tvcal_app.py" in cmd
    except OSError:
        return False


def stop_old_instance(port, info):
    """Stop an older or stuck copy of tvcal so this one can start."""
    import signal
    pids = set()
    if info and info.get("pid"):
        pids.add(int(info["pid"]))
    try:
        with open(PID_FILE.format(port=port)) as f:
            pids.add(int(f.read().strip()))
    except (OSError, ValueError):
        pass
    try:   # whatever is listening on the port, if it's one of ours
        out = subprocess.run(["lsof", "-ti", f"tcp:{port}", "-sTCP:LISTEN"], capture_output=True, text=True).stdout
        pids.update(int(x) for x in out.split())
    except (OSError, ValueError):
        pass
    pids = {p for p in pids if p != os.getpid() and _is_tvcal(p)}
    for sig in (signal.SIGTERM, getattr(signal, "SIGKILL", signal.SIGTERM)):
        for p in pids:
            try:
                os.kill(p, sig)
            except OSError:
                pass
        for _ in range(30):
            if not port_in_use(port):
                return True
            time.sleep(0.1)
    return not port_in_use(port)


def idle_watchdog():
    """Nobody has had the page open (and no iPhone has talked to it) for a while: quit, so old
    copies don't pile up in the background."""
    while True:
        time.sleep(30)
        busy = JOB.phase in ("starting", "waiting", "measuring") or GUIDE.patch is not None
        if not busy and not LIVE.on and time.time() - LAST_ACTIVITY > IDLE_QUIT:
            print("No one has used tvcal for a while - stopping.")
            shutdown()
            return


def main():
    global SIM, SERVER, PORT
    ap = argparse.ArgumentParser()
    ap.add_argument("--sim", action="store_true", help="demo with a simulated TV and meter")
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--port", type=int, default=PORT)
    a = ap.parse_args()
    SIM = a.sim
    url = f"http://127.0.0.1:{a.port}/"
    if port_in_use(a.port):
        info = running_instance(a.port)
        if info and info.get("version") == APP_VERSION and info.get("healthy", True):
            print("tvcal is already running - opening it.")
            if not a.no_browser:
                webbrowser.open(url)
            return
        why = ("an older version" if info.get("version") != APP_VERSION else "a copy whose files have moved") \
            if info else "a copy that isn't responding"
        print(f"Stopping {why} of tvcal...")
        if not stop_old_instance(a.port, info):
            print(f"Port {a.port} is used by another program. Close it, or start with --port 8766.")
            return
    PORT = a.port
    page_html()                      # load the page now, while the app's files are certainly there
    SERVER = ThreadingHTTPServer(("0.0.0.0", a.port), Handler)
    SERVER.daemon_threads = True
    try:
        os.makedirs(os.path.dirname(PID_FILE), exist_ok=True)
        with open(PID_FILE.format(port=a.port), "w") as f:
            f.write(str(os.getpid()))
    except OSError:
        pass
    import signal
    signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=shutdown, daemon=True).start())
    threading.Thread(target=idle_watchdog, daemon=True).start()
    BONJOUR.start(a.port)
    threading.Thread(target=BONJOUR.watch, args=(a.port,), daemon=True).start()
    print(f"tvcal running at {url}" + ("  (demo mode)" if SIM else ""))
    print("Quit from the app's sidebar, or press Control-C here.")
    if not a.no_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        SERVER.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        LIVE.stop()
        HUB.close()
        BONJOUR.stop()
        try:
            with open(PID_FILE.format(port=PORT)) as f:
                if f.read().strip() == str(os.getpid()):
                    os.remove(PID_FILE.format(port=PORT))
        except OSError:
            pass
        print("tvcal stopped.")


if __name__ == "__main__":
    main()
