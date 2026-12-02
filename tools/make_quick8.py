"""Raw 8-bit 4:2:0 1920x1080 frames (BT.709, limited range) of the SDR Quick check, written to stdout.

Same layout and timing as the original pack's SDR-00-Quick check, from the app's own sequence rules:
black for LEAD s, sync low/high/low (SYNC_HOLD s each), then each Quick check patch (patch_hold s) in the
pack's 10 % window (x 656-1261, y 368-708), then 5 s of black. Greys/white: Y = round(16 + 219 v).
Colours: the exact Y'CbCr codes of the current SDR colour set (tvcal.SDR_COLOUR_CODES), so the video, the
CalMAN files and the app's targets all agree.
  py -3 make_quick8.py            frames to stdout
  py -3 make_quick8.py --plan     print the timeline only"""
import importlib.util
import sys

sys.path.insert(0, r"C:\tvcal\tvcal-laptop")
import tvcal as T  # noqa: E402

spec = importlib.util.spec_from_file_location("app", r"C:\tvcal\tvcal-laptop\tvcal_app.py")
app = importlib.util.module_from_spec(spec)
spec.loader.exec_module(app)

W, H, FPS, TAIL = 1920, 1080, 24, 5
X0, X1, Y0, Y1 = 656, 1262, 368, 709


def frame(y, cb=128, cr=128):
    row = bytes([16]) * X0 + bytes([y]) * (X1 - X0) + bytes([16]) * (W - X1)
    black = bytes([16]) * W
    Yp = b"".join(row if Y0 <= r < Y1 else black for r in range(H))

    def plane(v):
        crow = bytes([128]) * (X0 // 2) + bytes([v]) * ((X1 - X0) // 2) + bytes([128]) * (W // 2 - X1 // 2)
        cblank = bytes([128]) * (W // 2)
        return b"".join(crow if Y0 // 2 <= r < Y1 // 2 else cblank for r in range(H // 2))
    return Yp + plane(cb) + plane(cr)


def timeline():
    ids = app.GUIDE_PLAN[False]["quick"] + app.COLOUR_IDS
    seq = T.quick_sequence(False, ids)
    codes = T.SDR_COLOUR_CODES[T.SDR_COLOUR_SET]
    lvl = lambda v: round(16 + 219 * v)
    out = [("black", (16,), T.LEAD)]
    for which in ("low", "high", "low"):
        out.append((f"sync {which}", (lvl(seq["sync"][which]["sig"][0]),), T.SYNC_HOLD))
    for p in seq["patches"]:
        c = codes[p["id"]] if p["kind"] == "colour" else (lvl(p["sig"][0]),)
        out.append((p["id"], c, T.patch_hold(p)))
    out.append(("black", (16,), TAIL))
    return out


if __name__ == "__main__":
    tl = timeline()
    if "--plan" in sys.argv:
        t = 0
        for name, c, s in tl:
            print(f"{t:6.1f}s  {name:<10} {c}  {s}s")
            t += s
        print(f"total {t}s = {int(t * FPS)} frames")
        sys.exit()
    out = sys.stdout.buffer
    cache = {}
    for name, c, s in tl:
        f = cache.setdefault(c, frame(*c))
        for _ in range(int(round(s * FPS))):
            out.write(f)
    out.flush()
