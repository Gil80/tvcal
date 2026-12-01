# tvcal - LG OLED calibration helper (laptop)

Calibrate your LG OLED with your i1 Display colorimeter and this laptop. The app tells you, in plain
words, which TV setting to change and by how many clicks. You make every change yourself with the
TV remote: nothing is written to the TV.

See *Licence and attribution* below.

## What you need

- The laptop (Windows), on the same Wi-Fi/network as the TV
- The i1 Display, plugged into the laptop
- A USB stick with the pattern videos (the `SDR` and `HDR10` folders)
- The TV remote, a dark room, and the TV switched on 30 minutes before you start

## Easiest way: let Claude Code set it up and guide you

1. Install Claude Code on the laptop (claude.com/claude-code).
2. Unzip this folder to `C:\tvcal\tvcal-laptop`.
3. Open a terminal in that folder and type `claude`. Then say:
   "Set everything up and walk me through calibrating my TV."
   Claude reads `CLAUDE.md` here, installs Python, ArgyllCMS and the LG library, sets up your
   meter's OLED correction, checks the TV's built-in patterns, and then guides you step by step.

## Doing it yourself

1. Install Python 3.12 (python.org, tick "Add to PATH").
2. In this folder: `py -3 -m pip install -r requirements.txt`
3. Download ArgyllCMS for Windows (argyllcms.com) and unzip it to `C:\tvcal\`.
4. Double-click **Start tvcal.bat**. Your browser opens the app.
5. Add your TV (name it, brand LG), then follow the seven steps:
   1. **Set up**: TV settings checklist, the pattern source (USB videos, or the TV's own patterns
      by IP address), and the meter options (OLED correction).
   2. **Before**: measures the TV as it is (about a minute).
   3. **Bright end**: Red and Blue Gain in the 2-point White Balance menu.
   4. **Dark end**: Red and Blue Offset.
   5. **Check**: the greys. Optional: 20-point fine-tune, with the point finder.
   6. **Colours**: the Colour Management System, one colour at a time.
   7. **After**: your before and after.
6. Then switch the app to **HDR10** and repeat in the TV's HDR Filmmaker Mode.

Your measurements and notes are kept in `%USERPROFILE%\tvcal\`.

## Rebuilding the Dolby Vision pattern pack

1. Needs dovi_tool 2.3.4 in `C:\tvcal\tools\dovi_tool-2.3.4\` and GPAC (MP4Box) 26.07 installed.
2. `tools\build_pack.ps1` reads the HDR10 pattern videos (the path is at its top) and adds a static
   Dolby Vision profile 8.1 RPU to each, without re-encoding. The settings are in `tools\dv_rpu_config.json`.
3. Run `pwsh -File tools\build_pack.ps1`. Results land in `C:\tvcal\dvwork\pack` as `DV xx - ....mp4`.
4. Copy them into a `Dolby Vision` folder the TV can play (the copy used here: `C:\tvcal\patterns-DV\Dolby Vision`).
5. DV mode in the app judges tint only; brightness depends on the TV's Dolby Vision mapping.

## Licence and attribution

Based on **TV Calibrator** by Slidebean (https://github.com/slidebean/tv-calibrator), licensed
CC BY-NC 4.0 (see `LICENSE`): personal, non-commercial use, with attribution. This version is
modified. The Slidebean name, logo and app icon are not part of the licence and are not used here.

**Changes in this version:** runs on Windows with any ArgyllCMS meter (spotread, with CCSS spectral
correction); LG webOS built-in patterns as a pattern source (display only, no calibration writes);
pattern videos from a USB stick or a network media server, with a manifest of plain file names
(`<FMT>-<NN>-Grey <level>%`); target gamma 2.2 or 2.4 for SDR; a Dolby Vision mode that judges
tint only, with a profile 8.1 pattern pack built from the HDR10 pack (static RPU, `tools/`);
LG 22-point white balance support with a point finder and a per-control "which file to play"
guide; peak and lowest readings; an HGiG (game mode) clip finder and check; a step-by-step list of which file to play; saved Check runs, export, and a before/after PDF report; renaming and deleting TV profiles;
assorted robustness fixes.

## Pattern videos

`patterns/` holds the pattern videos the app names, ready to copy to a USB stick or a media server:
`SDR` (30 files), `HDR10` (31, including 4 for HGiG) and `Dolby Vision` (27, profile 8.1). All three run from Grey 2.5% (file 02) upwards. Names follow
`<FMT>-<NN>-Grey <level>%`. The original SDR and HDR10 videos come from TV Calibrator by Slidebean
(CC BY-NC 4.0, renamed here); the extra greys and the Dolby Vision files were built for this version
with `tools/`. Play each file from the start; keep the folder names as they are.

Peak and lowest: the Before, Check and After steps can also read the brightest file (SDR-23, HDR10-20 and
DV-20, Grey 100%) and the darkest (SDR-02, HDR10-02 and DV-02, Grey 2.5%), for information only.
In HDR the TV tone-maps the 100% file (in Dolby Vision through the same static RPU as the rest of the
pack), so that reading is the TV's peak, not a target. The i1Display Pro is rated to about 1000 cd/m2,
and readings under 0.1 cd/m2 are marked as near the meter's floor (normal for the 2.5% file). `tools/build_peak.ps1` builds the two 100% files and `tools/build_low.ps1` the HDR10 and DV
PQ 2.5 / 5 / 7.5% greys (about 0.01, 0.06 and 0.16 nits: below what the meter reads well, mostly for checking by eye).

## HGiG (game mode)

For an HDR10 game-mode profile (TV: Game Optimizer, Tone Mapping HGiG; source: e.g. an NVIDIA Shield in Kodi
with match dynamic range and frame rate on, 4K YUV 4:2:0 10-bit Rec.2020), pick the **HGiG** button
next to SDR, HDR10 and Dolby Vision. It plays the HDR10 files and keeps its own results, separate from HDR10.
Its Set up step lists the TV and Shield settings, and its Check step adds, for information only:

- `HDR10-27-Clip finder`: the same sync as the other videos, then 400 to 10000 nits, 5 s each, in the 10 % window.
  The app reports the clip as the measured peak, with the steps it falls between ("Clip about 685 nits
  (between the 600 and 700 steps). Set the console's maximum brightness to the nearest setting at or above 685.").
- `HDR10-30-Grey 100% MaxCLL 4000`: the same picture as `HDR10-20-Grey 100%` with 4000-nit metadata. With
  HGiG on, the TV ignores the metadata and both measure the same (within 3 %).
- `HDR10-28-Clipping chart` (labelled bars, 500 to 10000 nits) and `HDR10-29-Near black chart` (PQ 0 to 10 %),
  to check by eye.

The pack's window is 606 x 341 pixels of 1920 x 1080, 9.97 % of the screen, the size HGiG peaks are usually
quoted at. `tools/make_hgig.py` and `tools/build_hgig.ps1` build these four files.