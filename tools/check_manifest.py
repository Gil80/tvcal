"""Self-check: every pattern file the app names exists, and the multipoint mapping still matches the
point finder. Usage: py -3 tools\\check_manifest.py [patterns root, default C:\\tvcal]
Looks for <root>\\patterns-SDR\\SDR, <root>\\patterns-HDR10\\HDR10 and <root>\\patterns-DV\\Dolby Vision."""
import importlib.util
import os
import sys

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
spec = importlib.util.spec_from_file_location("app", os.path.join(HERE, "tvcal_app.py"))
app = importlib.util.module_from_spec(spec)
spec.loader.exec_module(app)
T = app.T

root = sys.argv[1] if len(sys.argv) > 1 else r"C:\tvcal"
folders = {"sdr": ("patterns-SDR", "SDR"), "hdr10": ("patterns-HDR10", "HDR10"), "dv": ("patterns-DV", "Dolby Vision")}
missing = []
for mode, (top, sub) in folders.items():
    names = sorted({fn for _, fn, _ in T.pack_manifest(mode)})
    for fn in names:
        p = os.path.join(root, top, fn + ".mp4") if "/" in fn else os.path.join(root, top, sub, fn + ".mp4")
        if not os.path.exists(p):
            missing.append(p)
    print(f"{mode}: {len(names)} files named by the app")
assert not missing, "missing pattern files:\n  " + "\n  ".join(missing)

# the DV point finder on this G4: control 20 acts at PQ 41.9, 40 at 57.0, 60 at 66.5, 80 at 72.5
L = app.control_levels([(20, 41.9), (40, 57.0), (60, 66.5), (80, 72.5)], app.LG22_LABELS, True)
for c, want in ((20, 42), (40, 57), (2.5, 11), (100, 77)):
    assert abs(L[c] - want) < 1.5, (c, L[c], want)
assert app.control_levels([], app.LG22_LABELS, False)[7.5] == 7.5          # SDR: label = level
# HDR PQ 100% is for reading the peak only: never suggested for adjusting a control
assert all(r["grey"] <= 80 for r in app.control_guide(L, True)), "PQ 100% offered as an adjust file"
for mode in ("hdr10", "dv"):
    assert T.pack_file(mode, "G2.5").endswith("-02-Grey 2.5%") and T.pack_file(mode, "G10").endswith("-05-Grey 10%")
    assert T.pack_file(mode, "G100").endswith("-20-Grey 100%") and T.pack_file(mode, "RED").endswith("-21-Red P3")
# HGiG files: HDR10 only, after the colours
assert [T.pack_file("hdr10", p) for p in ("CLIPFIND", "CLIPCHART", "NEARBLACK", "G100M4000")] == [
    "HDR10-27-Clip finder", "HDR10-28-Clipping chart", "HDR10-29-Near black chart", "HDR10-30-Grey 100% MaxCLL 4000"]
# LG G4 HDR menu points: one file per menu number, after the HGiG files
assert T.pack_file("hdr10", "P116") == "HDR10-31-Point 116" and T.pack_file("hdr10", "P1023") == "HDR10-52-Point 1023"
assert len(T.LG_HDR_POINTS) == 22 and T.pack_file("dv", "P116") is None
assert T.pack_manifest("hgig") == T.pack_manifest("hdr10") and T.PACK_FOLDER["hgig"] == "HDR10"   # HGiG plays the HDR10 files
assert T.pack_file("dv", "CLIPFIND") is None and T.pack_file("sdr", "CLIPFIND") is None
# clip point: a TV that saturates at 750 nits: 800 still adds 7 % over 700, 900 adds nothing -> clip at the 800 step
# (the first step at or above the real clip, which is the value the console's HGiG setting wants)
fake = {f"C{n}": (0, min(n, 750) * (1 + 0.001 * (n > 750)), 0) for n in T.CLIP_STEPS}
r = T.clip_point(fake)
assert r["clip"] == 800 and not r["still_rising"] and abs(r["peak"] - 750.75) < 1, r
assert T.clip_point({f"C{n}": (0, n * 0.9, 0) for n in T.CLIP_STEPS})["still_rising"]
assert T.clip_point({f"C{n}": (0, 380.0, 0) for n in T.CLIP_STEPS})["clip"] is None
for hdr, (hi, lo) in ((False, ("G100", "G2.5")), (True, ("G100", "G2.5"))):
    assert app.GUIDE_PLAN[hdr]["extremes"] == [hi, lo]
# SDR colours: the CalMAN 75/70 files (next to the SDR folder), with pale and edge info rows
assert T.pack_file("sdr", "RED") == "CalMAN-Win20/Saturation75_CalMAN-Red20-U4K-70"
assert T.pack_file("sdr", "RED_EDGE").endswith("-XX") and T.pack_file("sdr", "YELLOW_PALE").endswith("Yellow20-U4K-40")
# the targets come from the files' own codes: the XX codes equal the original 75 % colours
assert all(abs(a - b) < 0.006 for n, _ in T.COLOURS for a, b in zip(T.ycc8_to_sig(*{
    "RED": (51, 109, 212), "GREEN": (133, 63, 52), "BLUE": (28, 212, 120), "CYAN": (145, 147, 44),
    "MAGENTA": (63, 193, 204), "YELLOW": (168, 44, 136)}[n]), T.sdr_colour_sig("ours-75stim", n)))
# old runs (no _colours) are judged against the original colours, new ones against CalMAN 75/70
assert T.colour_targets(False, 2.4)["RED"]["xy"] == (0.64, 0.33)
# banding check files: SDR and HDR10 (and HGiG, which plays the HDR10 folder), none for DV
assert T.pack_file("sdr", "BAND_CB").endswith("Y128Cb-Gray") and T.pack_file("hdr10", "BAND_CR").endswith("Y512Cr-NearWhite")
assert T.pack_file("dv", "BAND_CB") is None
print("mapping ok:", {c: round(L[c], 1) for c in (2.5, 20, 40, 100)})
print("all pattern files present")
