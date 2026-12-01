"""Raw 10-bit 4:2:0 1920x1080 frames (PQ, limited range) for the HGiG files, written to stdout.

  clipfinder          the sequenced clip finder: black 10 s, sync 25/200/25 nits (6 s each), white 100 nits
                      5 s, then each clip step 5 s, black 5 s; window = the pack's 10% window
  clipchart N         N frames of the clipping chart (labelled touching bars, 500 to 10000 nits)
  nearblack N         N frames of the near-black chart (labelled touching bars, PQ 0 to 10%)
  steps               print the clip finder's steps and codes (no frames)
"""
import sys

sys.path.insert(0, r"C:\tvcal\tvcal-laptop")
import tvcal as T  # noqa: E402  (the app's own PQ and the clip steps, so the video and the app agree)

W, H, FPS = 1920, 1080, 24
BLACK = 64
X0, X1, Y0, Y1 = 656, 1262, 368, 709        # the pack window (x 656-1261, y 368-708)


def code(nits):
    return round(64 + 876 * T.pq_encode(nits))


def pack(rows):
    """rows: list of H lists of W luma codes -> one frame (neutral chroma)."""
    Y = b"".join(b"".join(v.to_bytes(2, "little") for v in r) for r in rows)
    C = (512).to_bytes(2, "little") * (W // 2) * (H // 2)
    return Y + C + C


def window_frame(c):
    row_in = (BLACK.to_bytes(2, "little") * X0 + c.to_bytes(2, "little") * (X1 - X0)
              + BLACK.to_bytes(2, "little") * (W - X1))
    black = BLACK.to_bytes(2, "little") * W
    Y = b"".join(row_in if Y0 <= y < Y1 else black for y in range(H))
    C = (512).to_bytes(2, "little") * (W // 2) * (H // 2)
    return Y + C + C


# 5x7 pixel font for the labels
FONT = {
    "0": ["01110", "10001", "10011", "10101", "11001", "10001", "01110"],
    "1": ["00100", "01100", "00100", "00100", "00100", "00100", "01110"],
    "2": ["01110", "10001", "00001", "00010", "00100", "01000", "11111"],
    "3": ["11110", "00001", "00001", "01110", "00001", "00001", "11110"],
    "4": ["00010", "00110", "01010", "10010", "11111", "00010", "00010"],
    "5": ["11111", "10000", "11110", "00001", "00001", "10001", "01110"],
    "6": ["00110", "01000", "10000", "11110", "10001", "10001", "01110"],
    "7": ["11111", "00001", "00010", "00100", "01000", "01000", "01000"],
    "8": ["01110", "10001", "10001", "01110", "10001", "10001", "01110"],
    "9": ["01110", "10001", "10001", "01111", "00001", "00010", "01100"],
    "%": ["11001", "11010", "00010", "00100", "01000", "01011", "10011"],
}


def draw_text(img, text, cx, top, scale, val):
    w = len(text) * 6 * scale - scale
    x = cx - w // 2
    for ch in text:
        for r, bits in enumerate(FONT[ch]):
            for c, b in enumerate(bits):
                if b == "1":
                    for dy in range(scale):
                        for dx in range(scale):
                            img[top + r * scale + dy][x + c * scale + dx] = val
        x += 6 * scale


def bars_frame(levels, labels, bar_w, bar_h, label_val, scale):
    img = [[BLACK] * W for _ in range(H)]
    total = bar_w * len(levels)
    left = (W - total) // 2
    top = (H - bar_h) // 2 - 20
    for i, (c, lab) in enumerate(zip(levels, labels)):
        for y in range(top, top + bar_h):
            row = img[y]
            for x in range(left + i * bar_w, left + (i + 1) * bar_w):
                row[x] = c
        draw_text(img, lab, left + i * bar_w + bar_w // 2, top + bar_h + 16, scale, label_val)
    return pack(img)


CLIP_CHART = [500, 600, 700, 800, 900, 1000, 1100, 1200, 1300, 1400, 1500, 1600, 1800, 2000, 2500, 3000, 4000, 10000]
NEAR_BLACK = list(range(0, 11))          # PQ %


def main():
    what = sys.argv[1]
    out = sys.stdout.buffer
    if what == "steps":
        print([(n, code(n)) for n in T.CLIP_STEPS])
        return
    if what == "clipfinder":
        seq = T.clip_sequence()
        segs = [(BLACK, T.LEAD)]
        for k in ("low", "high", "low"):
            segs.append((code(seq["sync"][k]["nits"][0]), T.SYNC_HOLD))
        for p in seq["patches"]:
            segs.append((code(p["nits"][0]), T.patch_hold(p)))
        segs.append((BLACK, 5))
        for c, s in segs:
            f = window_frame(c)
            for _ in range(int(s * FPS)):
                out.write(f)
        return
    n = int(sys.argv[2])
    if what == "clipchart":
        # 18 touching bars, 96 x 120 px: about 10% of the screen lit, like the pack window
        f = bars_frame([code(v) for v in CLIP_CHART], [str(v) for v in CLIP_CHART], 96, 120, code(40), 3)
    elif what == "nearblack":
        f = bars_frame([round(64 + 876 * v / 100) for v in NEAR_BLACK], [f"{v}%" for v in NEAR_BLACK], 150, 300,
                       code(2), 4)    # dim labels: bright ones would spoil the eye's dark adaptation
    else:
        raise SystemExit("unknown: " + what)
    for _ in range(n):
        out.write(f)
    out.flush()


if __name__ == "__main__":
    main()
