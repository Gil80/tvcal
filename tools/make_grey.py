"""Write N identical 10-bit 4:2:0 frames (1920x1080) to stdout: black (code 64) with the same centred
window as the pattern pack (x 656-1261, y 368-708) at the given luma code, neutral chroma (512)."""
import sys
code, n = int(sys.argv[1]), int(sys.argv[2])
W, H = 1920, 1080
black = (64).to_bytes(2, "little") * W
row = (64).to_bytes(2, "little") * 656 + code.to_bytes(2, "little") * 606 + (64).to_bytes(2, "little") * (W - 1262)
Y = b"".join(row if 368 <= y <= 708 else black for y in range(H))
C = (512).to_bytes(2, "little") * (W // 2) * (H // 2)
frame = Y + C + C
out = sys.stdout.buffer
for _ in range(n):
    out.write(frame)
out.flush()
