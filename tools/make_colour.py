"""Write N identical 10-bit 4:2:0 frames (1920x1080, BT.2020 PQ, limited range) to stdout: black with the
pack's centred window (x 656-1261, y 368-708) in one colour, given as LINEAR P3 light in nits per channel.
  py -3 make_colour.py R G B N        e.g. 100 25 25 240  (Red at 75% saturation, 100-nit white basis)
  py -3 make_colour.py --codes R G B  print the Y'CbCr codes only"""
import os
import sys
# options (env): MC_PRIMS=2020 to give the linear light in BT.2020 primaries instead of P3;
# MC_WIN=20 for a 20 % window (x 636-1283, y 220-859) instead of the pack's 10 % one
PRIMS = os.environ.get("MC_PRIMS", "p3")
WIN20 = os.environ.get("MC_WIN") == "20"

P3_TO_2020 = [[0.753833, 0.198597, 0.047570], [0.045744, 0.941777, 0.012479], [-0.001210, 0.017601, 0.983609]]


def pq(nits):
    m1, m2, c1, c2, c3 = 0.1593017578125, 78.84375, 0.8359375, 18.8515625, 18.6875
    y = max(nits, 0.0) / 10000.0
    return ((c1 + c2 * y ** m1) / (1 + c3 * y ** m1)) ** m2


def codes(r, g, b):
    rgb = [r, g, b] if PRIMS == "2020" else [sum(P3_TO_2020[i][j] * v for j, v in enumerate((r, g, b))) for i in range(3)]
    R, G, B = (pq(v) for v in rgb)
    Y = 0.2627 * R + 0.6780 * G + 0.0593 * B
    Cb, Cr = (B - Y) / 1.8814, (R - Y) / 1.4746
    return round(64 + 876 * Y), round(512 + 896 * Cb), round(512 + 896 * Cr)


if __name__ == "__main__":
    if sys.argv[1] == "--codes":
        print(*codes(*map(float, sys.argv[2:5])))
        sys.exit()
    r, g, b, n = float(sys.argv[1]), float(sys.argv[2]), float(sys.argv[3]), int(sys.argv[4])
    yc, cb, cr = codes(r, g, b)
    W, H = 1920, 1080
    le = lambda v, k: v.to_bytes(2, "little") * k
    x0, x1, y0, y1 = (636, 1283, 220, 859) if WIN20 else (656, 1261, 368, 708)
    black, row = le(64, W), le(64, x0) + le(yc, x1 - x0 + 1) + le(64, W - x1 - 1)
    Yp = b"".join(row if y0 <= y <= y1 else black for y in range(H))
    cx0, cx1 = x0 // 2, x1 // 2
    cb_row = le(512, cx0) + le(cb, cx1 - cx0 + 1) + le(512, W // 2 - cx1 - 1)
    cr_row = le(512, cx0) + le(cr, cx1 - cx0 + 1) + le(512, W // 2 - cx1 - 1)
    cblank = le(512, W // 2)
    Cb = b"".join(cb_row if y0 // 2 <= y <= y1 // 2 else cblank for y in range(H // 2))
    Cr = b"".join(cr_row if y0 // 2 <= y <= y1 // 2 else cblank for y in range(H // 2))
    frame = Yp + Cb + Cr
    out = sys.stdout.buffer
    for _ in range(n):
        out.write(frame)
    out.flush()
