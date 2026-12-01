"""Write N identical 8-bit 4:2:0 frames (1920x1080) to stdout: black (code 16) with the pattern pack's
centred window (x 656-1261, y 368-708) at the given luma code, neutral chroma (128)."""
import sys
code, n = int(sys.argv[1]), int(sys.argv[2])
W, H = 1920, 1080
black = bytes([16]) * W
row = bytes([16]) * 656 + bytes([code]) * 606 + bytes([16]) * (W - 1262)
Y = b"".join(row if 368 <= y <= 708 else black for y in range(H))
C = bytes([128]) * ((W // 2) * (H // 2))
frame = Y + C + C
out = sys.stdout.buffer
for _ in range(n):
    out.write(frame)
out.flush()
