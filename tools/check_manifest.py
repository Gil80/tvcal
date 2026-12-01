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
        if not os.path.exists(os.path.join(root, top, sub, fn + ".mp4")):
            missing.append(f"{top}\\{sub}\\{fn}.mp4")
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
for hdr, (hi, lo) in ((False, ("G100", "G2.5")), (True, ("G100", "G2.5"))):
    assert app.GUIDE_PLAN[hdr]["extremes"] == [hi, lo]
print("mapping ok:", {c: round(L[c], 1) for c in (2.5, 20, 40, 100)})
print("all pattern files present")
