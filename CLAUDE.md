# tvcal (laptop): notes for Claude Code

You are helping the owner calibrate an **LG OLED G4** (WOLED panel) with an **X-Rite i1 Display**
colorimeter from about 2014 (probably an i1Display Pro EODIS3 or a ColorMunki Display; confirm from
`spotread -?`), on this **Windows** laptop. The owner is not a calibration expert: explain each step
in plain words, one step at a time, and wait for them to do it on the TV before moving on.

This folder is the Mac lab tool from github.com/slidebean/tv-calibrator (CC BY-NC 4.0), adapted for
Windows, for any ArgyllCMS meter, and with the LG TV's own test patterns as a pattern source.

## Safety rules (do not break these)

- Never call bscpylgtv calibration commands: no `start_calibration`, `upload_*`, `set_1d_*`,
  `set_3by3_*`, `reset_factory_data_*`, `set_tonemap_params`, Dolby Vision config, service menu
  white balance, or anything that writes to the TV. Its author warns writing calibration data
  could brick a TV. `lg_tv.py` only sends `set_itpg_patch_window` and `toggle_itpg` (show / hide
  patterns); keep it that way.
- `lg_play.py` (optional auto-play of the pattern videos, off by default) is playback only. Its
  allow-list is exactly: `system.launcher/launch` and `system.launcher/close`, both only for the
  app id `com.webos.app.mediadiscovery` (the TV's media player), and the read-only
  `com.webos.applicationManager/getForegroundAppInfo`. Anything else raises before it reaches the
  TV. Its file server answers only the configured TV's IP, serves only `.mp4` files inside the
  `C:\tvcal\patterns-*` folders (read-only, no directory listings), and never touches settings or
  picture mode. Keep it that way. HGiG (Shield) playback stays manual.
- Known issue: newer webOS firmware refuses bscpylgtv's shared signed manifest on a fresh pairing
  ("403 Pairing rejected: blacklisted certificate detected"). `lg_play.py` registers with the
  signature removed, which brings up the normal "allow this device" prompt. `lg_tv.py` still sends
  the signed manifest and will hit the 403 on a fresh pairing; the same fix applies, not done yet.
- Never suggest service-menu remote codes.
- All TV changes are made by the owner with the remote, in the normal picture menus.
- Before changing any TV setting, the owner should photograph the current values (easy undo).

## One-time setup (check each, fix what's missing)

1. **Python 3.11+**: `py -3 --version`. If missing: `winget install -e --id Python.Python.3.12`.
2. **Python packages**: `py -3 -m pip install -r requirements.txt` (bscpylgtv with numpy).
3. **ArgyllCMS**: download the Windows 64-bit zip from https://www.argyllcms.com (Downloads), unzip
   to `C:\tvcal\` (a folder with no spaces), so `C:\tvcal\Argyll_V*\bin\spotread.exe` exists.
   The launcher finds it there. Test with `C:\tvcal\Argyll_V*\bin\spotread.exe -?` with the meter
   plugged in: the usage text lists connected instruments and the `-y` display types for that meter.
   The i1 Display family is a USB HID device and needs no extra driver per ArgyllCMS's docs; if it
   isn't found, close X-Rite / Calibrite software (it can hold the device) and replug.
4. **WOLED spectral correction** (important on OLED: without it the i1 misreads, especially red).
   Get a CCSS for WRGB OLED (LG) displays. Good sources, in order:
   - the DisplayCAL colorimeter corrections database (colorimetercorrections.displaycal.net),
     searching for LG OLED / WRGB entries made with a spectrometer;
   - X-Rite's own EDR files via ArgyllCMS `oeminst`, if the owner has the i1Profiler installer.
   Check the file starts with `CCSS` and describes an OLED/WRGB display. Save it as
   `C:\tvcal\woled.ccss`. Tell the owner which file you chose and why. In the app: step 1 ›
   Meter options › `-X C:\tvcal\woled.ccss` › Save. If no trustworthy CCSS can be found, use `-y n`
   and tell the owner that colour readings (red especially) are less trustworthy.
5. **TV network control**: TV and laptop on the same network. Find the TV's IP: TV Settings ›
   General › Network (or the router's device list). The first connection shows an "allow this
   device" prompt on the TV: the owner accepts it with the remote. If the connection is refused,
   look in the TV's General › External Devices settings for "TV On With Mobile" / LG Connect Apps
   and switch it on.
6. **USB stick** with the pattern videos (`SDR`, `HDR10` folders from the patterns download).

Start the app: double-click `Start tvcal.bat` (or run it from a terminal). It serves
http://127.0.0.1:8765 and opens the browser. Data and logs: `%USERPROFILE%\tvcal\`.
Demo without TV or meter: `py -3 tvcal_app.py --sim`.

## First session: check the LG built-in patterns before trusting them

LG's built-in patterns have had firmware bugs (wrong colours on 2022 firmware, partly fixed in 2023),
and the code-value range isn't documented for SDR on 2024 models. Compare them with the USB videos:

1. Meter resting flat on the centre of the screen, room dark, TV in SDR Filmmaker Mode.
2. Step 1 › "LG TV patterns" › enter the IP › "Connect and show white". Sidebar › Live meter:
   note Y (cd/m²) and x, y.
3. "Hide the patterns". Play `SDR 01 - White (bright end)` from the USB stick. Note Y, x, y.
4. Repeat with red: LG patterns can't show a single colour from step 1, so use the Colours step
   with the LG source, then `SDR 08 - Red` from USB.
5. Verdict: white Y within ~3% and x, y within ~0.003, red x, y within ~0.005 → the LG patterns are
   fine. White clearly brighter/darker or black looking grey → switch Code values to Full and
   recheck. Still off → use the USB videos for everything (Pattern videos source).

## The calibration session (SDR first, then HDR10)

Follow the app's seven steps; it says which control to move and how many clicks:
Set up › Before › Bright end (2-point Gain) › Dark end (2-point Offset/"Cut") › Check
(optional 20-point fine-tune with the point finder) › Colours (Colour Management System:
Tint / Saturation / Luminance per colour) › After.

LG menus, as the app gives them: Picture › Advanced Settings › Colour › White Balance (2 Point, or
20 Point for fine-tuning) and › Colour Management System. On the G4's webOS the same items may sit
under Picture › Picture Mode Settings › Advanced Controls; if the owner can't find one, ask what
they see rather than guessing. Start from Filmmaker Mode, Colour Temperature Warm 50, Gamma BT.1886,
Energy Saving and AI Brightness off. TV on for 30 minutes first.

HDR10: picture mode "Filmmaker Mode" in HDR (the TV keeps separate HDR settings), Dynamic Tone
Mapping off. The TV only enters HDR when it receives HDR: play any HDR10 file from the USB stick
(the TV shows an HDR badge), pause it, then use the LG patterns on top, or use the HDR10 videos
throughout. The i1 Display is rated to about 1000 nits, enough for these patterns.

Dolby Vision is out of scope (no free way to generate its patterns).

## Reading values yourself (local API, JSON)

- `GET /api/guide?name=<TV>&mode=sdr` – the TV's guided sessions and results.
- `GET /api/guide/live` – the live step's current reading and tips.
- `POST /api/live/start {"hdr": false}`, `GET /api/live`, `POST /api/live/stop` – free live meter.
- `POST /api/lg/test {"what": "white"|"black"}`, `POST /api/lg/off` – LG patterns.
- `GET /api/job` – progress of a running measurement.
- `POST /api/settings {...}` – keys: source (video|lg|iphone), lg_ip, lg_range (limited|full),
  spotread_args.

Always relay the app's own tip text; don't invent click counts.
