"""LG TV built-in test patterns (the "internal pattern generator", iTPG) as a pattern source.

The laptop tells the TV, over the home network, to draw a patch in the centre of the screen. No HDMI
cable, USB stick or video needed. Works on LG TVs from 2019 on (the G4 included), through the
open-source bscpylgtv library.

SAFETY: this module only ever sends two commands: "draw these windows" (set_itpg_patch_window) and
"show / hide them" (toggle_itpg). It never starts a calibration session and never writes calibration
data, LUTs or settings to the TV. bscpylgtv's author warns that writing calibration data could damage
a TV, which is why none of that is used here. Hiding the patterns returns the TV to normal.

The 10% window matches every pattern video: 1214x684 on the TV's native 3840x2160 grid, centred.

Code values: LG's 2020 and later TVs expect limited-range 10-bit values (64-940), per the bscpylgtv
docs. "lg_range": "full" in settings switches to 0-1023 if a check shows that's what this TV wants.
"""
import asyncio
import os
import threading
import time

W, H = 3840, 2160
WIN_W, WIN_H = 1214, 684
WIN_X, WIN_Y = (W - WIN_W) // 2, (H - WIN_H) // 2
KEY_FILE = os.path.expanduser("~/tvcal/lg-tv-key.sqlite")

# PQ (SMPTE ST 2084)
_M1, _M2 = 2610 / 16384, 2523 / 4096 * 128
_C1, _C2, _C3 = 3424 / 4096, 2413 / 4096 * 32, 2392 / 4096 * 32


def pq(nits):
    y = max(0.0, min(nits / 10000, 1.0)) ** _M1
    return ((_C1 + _C2 * y) / (1 + _C3 * y)) ** _M2


def _rgb2xyz(prim, white=(0.3127, 0.3290)):
    cols = [(x / y, 1.0, (1 - x - y) / y) for x, y in prim]
    P = [[cols[c][r] for c in range(3)] for r in range(3)]
    S = _solve(P, (white[0] / white[1], 1.0, (1 - white[0] - white[1]) / white[1]))
    return [[P[r][c] * S[c] for c in range(3)] for r in range(3)]


def _solve(m, v):
    (a, b, c), (d, e, f), (g, h, i) = m
    det = a * (e * i - f * h) - b * (d * i - f * g) + c * (d * h - e * g)
    inv = [[e * i - f * h, c * h - b * i, b * f - c * e], [f * g - d * i, a * i - c * g, c * d - a * f],
           [d * h - e * g, b * g - a * h, a * e - b * d]]
    return [sum(inv[r][k] * v[k] for k in range(3)) / det for r in range(3)]


def _inv(m):
    cols = [_solve(m, e) for e in ([1, 0, 0], [0, 1, 0], [0, 0, 1])]
    return [[cols[c][r] for c in range(3)] for r in range(3)]


def _mul(a, b):
    return [[sum(a[r][k] * b[k][c] for k in range(3)) for c in range(3)] for r in range(3)]


P3 = [(0.680, 0.320), (0.265, 0.690), (0.150, 0.060)]
BT2020 = [(0.708, 0.292), (0.170, 0.797), (0.131, 0.046)]
P3_TO_2020 = _mul(_inv(_rgb2xyz(BT2020)), _rgb2xyz(P3))


def signal_rgb(p):
    """The patch as R'G'B' signal values 0-1: SDR as given; HDR linear nits (in P3 for colours) as PQ in a
    BT.2020 container, the way an HDR10 video carries it."""
    if p.get("sig") is not None:
        return [max(0.0, min(1.0, v)) for v in p["sig"]]
    if p.get("nits") is not None:
        lin = p["nits"]
        if not (lin[0] == lin[1] == lin[2]):
            lin = [sum(P3_TO_2020[r][k] * lin[k] for k in range(3)) for r in range(3)]
        return [pq(max(0.0, v)) for v in lin]
    return [0.0, 0.0, 0.0]


def codes(rgb, full_range=False):
    """10-bit code values for the TV."""
    if full_range:
        return [round(1023 * v) for v in rgb]
    return [round(64 + 876 * v) for v in rgb]


class LGPatterns:
    """Shows patches with the TV's own pattern generator. Same interface the app uses for the iPhone:
    show_patch(p, mode) and set(pattern)."""

    def __init__(self, settings):
        self.settings = settings          # callable returning the app settings dict
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, daemon=True).start()
        self.client = None
        self.ip = None
        self.shown = None
        self.external = True
        self.lock = threading.Lock()

    # --- plumbing

    def _run(self, coro, timeout=20):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    async def _connect(self):
        ip = (self.settings().get("lg_ip") or "").strip()
        if not ip:
            raise RuntimeError("Enter the TV's IP address first (TV: Settings › General › Network, or your router's list).")
        if self.client is not None and self.ip == ip and self.client.is_connected():
            return self.client
        try:
            from bscpylgtv import WebOsClient
        except ImportError:
            raise RuntimeError('bscpylgtv isn\'t installed. Run: pip install "bscpylgtv[with_calibration]"')
        if self.client is not None:
            try:
                await self.client.disconnect()
            except Exception:
                pass
        os.makedirs(os.path.dirname(KEY_FILE), exist_ok=True)
        # The first time, the TV asks "allow this device?": accept it with the remote.
        c = await WebOsClient.create(ip, states=[], key_file_path=KEY_FILE, ping_interval=None)
        await c.connect()
        if not hasattr(c, "set_itpg_patch_window"):
            raise RuntimeError('The pattern commands need numpy: run  pip install "bscpylgtv[with_calibration]"')
        self.client, self.ip = c, ip
        return c

    async def _show(self, rgb10, with_patch=True):
        c = await self._connect()
        black = 0 if self.settings().get("lg_range") == "full" else 64
        await c.set_itpg_patch_window(black, black, black, 0, W, H, 0, 0)          # full-screen black background
        if with_patch:
            r, g, b = rgb10
            await c.set_itpg_patch_window(r, g, b, 1, WIN_W, WIN_H, WIN_X, WIN_Y)
        await c.toggle_itpg(True, 2 if with_patch else 1)

    async def _hide(self):
        c = await self._connect()
        await c.toggle_itpg(False, 0)

    # --- what the app calls

    def connected(self):
        return self.client is not None and self.client.is_connected()

    def check(self):
        """Connect (pairing if needed) and show black. Returns an error message, or None when it works."""
        try:
            with self.lock:
                self._run(self._show(None, with_patch=False), timeout=90)   # pairing can take a while
            return None
        except Exception as e:
            self.client = None
            return f"Couldn't reach the LG TV: {e}"

    def show_patch(self, p, timeout=12.0, mode=None):
        rgb = codes(signal_rgb(p), self.settings().get("lg_range") == "full")
        with self.lock:
            self._run(self._show(rgb), timeout=max(timeout, 20))
        time.sleep(0.5)                  # let the panel settle before the first reading
        self.shown = p

    def show_white(self):
        self.show_patch({"sig": (1.0, 1.0, 1.0), "name": "100% white"})

    def set(self, pattern, patch=None):
        """pattern {"kind": "black"}: a black screen (the patterns stay on, so the TV doesn't jump back
        to whatever is playing)."""
        with self.lock:
            try:
                self._run(self._show(None, with_patch=False))
            except Exception:
                pass
        self.shown = None

    def off(self):
        """Hide the patterns: the TV goes back to normal."""
        with self.lock:
            try:
                self._run(self._hide())
            except Exception:
                pass
        self.shown = None


if __name__ == "__main__":
    # self-check of the code values (no TV needed)
    assert codes([1, 1, 1]) == [940, 940, 940] and codes([0, 0, 0]) == [64, 64, 64]
    assert codes([1, 1, 1], True) == [1023, 1023, 1023]
    assert abs(pq(100) - 0.5081) < 1e-4
    red = signal_rgb({"nits": (100, 0, 0)})
    assert red[0] > red[1] > 0 and red[2] > 0      # P3 red sits inside BT.2020: some G and B in the container
    print("lg_tv self-check OK; 75% red SDR ->", codes(signal_rgb({"sig": (0.75, 0, 0)})), "; P3 red HDR ->", codes(red))
