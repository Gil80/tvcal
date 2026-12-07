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
      by IP address), the meter options (OLED correction) and, optionally, auto-play (below).
   2. **Before**: measures the TV as it is (about a minute).
   3. **Bright end**: Red and Blue Gain in the 2-point White Balance menu.
   4. **Dark end**: Red and Blue Offset.
   5. **Check**: the greys. Optional: 20-point fine-tune, with the point finder (in HDR10 on an LG
      G4, with one file per menu point instead: see below). Also optional: **Full sweep**, which plays the
      point-finder video and lists the clicks (R, G, B) for every point of the multipoint menu, 100% first,
      at most 3 per colour per round. You enter them by remote and re-measure; from the second round the app
      uses how far your clicks actually moved each point. Brightness is included (equal R/G/B clicks), except
      in Dolby Vision, in HDR above 300 nits, and when the whole curve is off (then it points you to the
      Gamma setting instead). Greys under 0.1 cd/m2 are left alone.
   6. **Colours**: the Colour Management System, one colour at a time. In HDR10, HGiG and Dolby Vision
      the colours are measured and reported only: on LG OLEDs the HDR colour controls barely respond
      (here Saturation and Luminance didn't move at all), so colours there need a 3D LUT, not the remote.
   7. **After**: your before and after.
6. Then switch the app to **HDR10** and repeat in the TV's HDR Filmmaker Mode.

Your measurements and notes are kept in `%USERPROFILE%\tvcal\`.

## Auto-play (LG TVs, optional)

Step 1 › Pattern videos › **Play the files automatically**, with the TV's IP address. The laptop then
starts each step's file on the TV itself, in the TV's own media player, served from the laptop's copy
of the pattern videos (`C:\tvcal\patterns-*`). Live readings wait until the TV has fetched the file plus
5 seconds to settle; the quick check, point finder and clip finder start at once (their sync handles
timing). **Restart measuring** restarts a measurement and its file from the beginning. If a file
doesn't start, the app says why and you play it yourself as usual. `lg_play.py` only opens and closes
the TV's media player app and asks which app is showing: it never changes a setting. The first time,
accept the "allow this device" prompt on the TV. HGiG stays manual (the Shield plays those files).
Newer webOS firmware refuses the signed app manifest most LG libraries send ("403 Pairing rejected:
blacklisted certificate detected"); `lg_play.py` pairs without it.

## LG G4: the HDR 22-point menu

In HDR10 the G4's 20 Point White Balance menu (22 points) doesn't label its points 2.5 ... 100 % as in
SDR: it shows each point's full-range 10-bit PQ signal code. On the G4 used here they read
116, 191, 253, 298, 375, 435, 481, 523, 557, 588, 617, 642, 664, 685, 706, 724, 739, 755, 770, 784,
799, 1023. `HDR10-31-Point 116` to `HDR10-52-Point 1023` are one grey per point, at exactly that signal
(limited-range code round(64 + 876 x N / 1023), `tools/build_points.ps1`). With an LG profile set to
22 points, the HDR10 fine-tune step lists the menu's numbers and plays the matching file; no point
finder is needed. 1023 (the tone-mapped top) is left alone.

In Dolby Vision the same menu keeps percentage labels (2.5, 5, 7.5, 10, then 15 ... 100). The app pairs them, in
order, with the HDR10 codes above and plays one file per point (`DV-31-Point 116` to `DV-52-Point 1023`). That
pairing is an assumption. The point finder measures only the 20, 40, 60 and 80 controls: one Dolby Vision Filmmaker
run put 20 / 40 / 60 at PQ 41.9 / 57.0 / 66.5 % (codes 435 / 588 / 685 are 42.5 / 57.5 / 67.0 %), but a Cinema Home
run put 20 / 40 / 60 / 80 at 39.4 / 54.4 / 62.6 / 70.0 %, 3 to 4 points lower. Levels for the points below 20 are
extrapolated, not measured. Other models and years may show different numbers: check your own menu.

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
guide, and one file per point of the G4's HDR menu; optional auto-play on LG TVs (playback only);
peak and lowest readings; an HGiG (game mode) clip finder and check; a step-by-step list of which file to play; saved Check runs, export, and a before/after PDF report; renaming and deleting TV profiles;
assorted robustness fixes.

## Pattern videos

`patterns/` holds the pattern videos the app names, ready to copy to a USB stick or a media server:
`SDR` (30 files, plus the CalMAN colours below), `HDR10` (53, including 4 for HGiG and 22 for the G4's HDR menu points) and `Dolby Vision` (27, profile 8.1). All three run from Grey 2.5% (file 02) upwards. Names follow
`<FMT>-<NN>-Grey <level>%`. The original SDR and HDR10 videos come from TV Calibrator by Slidebean
(CC BY-NC 4.0, renamed here); the extra greys and the Dolby Vision files were built for this version
with `tools/`. Play each file from the start; keep the folder names as they are.
Targets use the level each file really carries: SDR files are 8-bit, so a grey sits at the nearest code
round(16 + 219 x level) (2.5 % is code 21, 7.5 % is code 32); HDR10 and Dolby Vision files are 10-bit,
round(64 + 876 x level). Labels keep the nominal levels.

### SDR colours: the CalMAN 75 % saturation files (not included)

SDR colour calibration uses the CalMAN saturation sweep from the **testing-video** project (GPL v3, so
not redistributed here): `H.265-HEVC/UHD4K/BT709/Calibrate/Win20/Saturation75_CalMAN-<Colour>/`, files
`Saturation75_CalMAN-<Colour>20-U4K-70.mp4` (adjust on these), `-40` (a pale version) and `-XX` (100 %
saturation, the gamut edge), for information. Copy those 18 files, names unchanged, into a `CalMAN-Win20`
folder next to the `SDR` folder (`patterns-SDR/CalMAN-Win20/`). The TV's Saturation and Luminance controls
barely act on 100 %-saturation colours, which is why the colour to adjust is the level-70 one (75 % stimulus).
The app's targets come from the files' own decoded codes (`tvcal.SDR_COLOUR_CODES`), and every run records
which colour patterns it measured, so older results (the original 100 %-saturation colours) are still scored
against their own targets. `SDR-00-Quick check` now carries the same 75/70 colours (built with
`tools/make_quick8.py`, same timing and greys as before); the original SDR-24 ... 29 colour files are no
longer named by the app.

Banding check after colour changes (manual CMS changes on LG can cause banding): the Colours step names two
smooth colour ramps from the same project, `BT709/Quants2D/Quants2D-U4K-Y128Cb-Gray` and `...-Y128Cr-Gray`
for SDR, `HDR10/Quants2D/Quants2D-U4K_HDR10-Y512Cb-NearWhite` and `...-Y512Cr-NearWhite` for HDR10. Copy them
into the same `CalMAN-Win20` folders (`patterns-SDR/` and `patterns-HDR10/`). Play only, and look for steps.

Peak and lowest: the Before, Check and After steps can also read the brightest file (SDR-23, HDR10-20 and
DV-20, Grey 100%) and the darkest (SDR-02, HDR10-02 and DV-02, Grey 2.5%), for information only.
In HDR the TV tone-maps the 100% file (in Dolby Vision through the same static RPU as the rest of the
pack), so that reading is the TV's peak, not a target. The i1Display Pro is rated to about 1000 cd/m2,
and readings under 0.1 cd/m2 are marked as near the meter's floor (normal for the 2.5% file). The same
rule applies to every grey: one that reads under 0.1 cd/m2 (e.g. HDR 5 % at about 0.06 nits) is shown for
information in the Check, the live reading and the report, with no on-target / off verdict, no fine-tune
link, and it is left out of the greyscale score. `tools/build_peak.ps1` builds the two 100% files and `tools/build_low.ps1` the HDR10 and DV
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