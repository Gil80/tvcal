"""Route A spike: the laptop plays the pattern videos on the LG TV by itself.

Two parts:
1. A small read-only web server for the pattern folders (C:\\tvcal\\patterns-*), with Range support
   (the TV seeks in the file) and no directory listings. Only .mp4 files inside the pattern folders
   are served; any path that leads outside them is refused.
2. TV commands, PLAYBACK ONLY: open the TV's media player app on a video URL, close that app, and
   ask which app is showing. A fixed allow-list below blocks every other command (and every other
   app id), so this module can never change a picture setting or write calibration data.

Spike usage (prints what happens; nothing in the app uses this yet):
  py -3 lg_play.py --tv 192.168.1.20 --file "SDR/SDR-00-Quick check.mp4" --hold 60
"""
import argparse
import asyncio
import json
import os
import re
import socket
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOTS = {"SDR": r"C:\tvcal\patterns-SDR\SDR", "HDR10": r"C:\tvcal\patterns-HDR10\HDR10",
         "DV": r"C:\tvcal\patterns-DV\Dolby Vision", "SDR-CalMAN": r"C:\tvcal\patterns-SDR\CalMAN-Win20",
         "HDR10-CalMAN": r"C:\tvcal\patterns-HDR10\CalMAN-Win20"}
KEY_FILE = os.path.expanduser("~/tvcal/lg-play-key.sqlite")

# Every TV command this module may send. Anything else raises before it reaches the TV.
# (media.viewer/open is gone on the G4's webOS: "Invalid appId ... com.webos.app.photovideo".)
ALLOWED = {
    "com.webos.applicationManager/getForegroundAppInfo",   # read only: which app is showing
    "system.launcher/launch",                              # only the media player app (checked in _req)
    "system.launcher/close",                               # only the media player app (checked in _req)
}
MEDIA_APP = "com.webos.app.mediadiscovery"
# Permissions asked for at pairing. None = bscpylgtv's full default list.
PERMS_MIN = ["LAUNCH", "READ_RUNNING_APPS", "APP_TO_APP", "CONTROL_INPUT_MEDIA_PLAYBACK"]


# ---------------------------------------------------------------- read-only file server

def resolve(url_path):
    """URL path '/SDR/<name>.mp4' -> real file path, or None. Blocks traversal and non-mp4 files."""
    parts = urllib.parse.unquote(url_path).lstrip("/").split("/")
    if len(parts) != 2 or parts[0] not in ROOTS:
        return None
    name = parts[1]
    if not name.lower().endswith(".mp4") or name != os.path.basename(name) or name in ("", ".", ".."):
        return None
    root = os.path.realpath(ROOTS[parts[0]])
    p = os.path.realpath(os.path.join(root, name))
    if os.path.dirname(p) != root or not os.path.isfile(p):
        return None
    return p


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    log = []
    allowed_ip = None          # only the configured TV may fetch files; everyone else gets 403

    def log_message(self, fmt, *args):
        Handler.log.append((time.time(), self.command, self.path, self.headers.get("Range"),
                            self.headers.get("User-Agent")))

    def _deny(self, code):
        self.send_response(code)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_HEAD(self):
        self._serve(body=False)

    def do_GET(self):
        self._serve(body=True)

    def _serve(self, body):
        if Handler.allowed_ip and self.client_address[0] != Handler.allowed_ip:
            return self._deny(403)
        p = resolve(urllib.parse.urlsplit(self.path).path)
        if not p:
            return self._deny(404)
        size = os.path.getsize(p)
        start, end = 0, size - 1
        rng = self.headers.get("Range")
        if rng:
            m = re.fullmatch(r"bytes=(\d*)-(\d*)", rng.strip())
            if not m or (m.group(1) == "" and m.group(2) == ""):
                return self._deny(416)
            if m.group(1) == "":
                start = max(0, size - int(m.group(2)))
            else:
                start = int(m.group(1))
                if m.group(2):
                    end = min(int(m.group(2)), size - 1)
            if start > end or start >= size:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        else:
            self.send_response(200)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        self.end_headers()
        if not body:
            return
        try:
            with open(p, "rb") as f:
                f.seek(start)
                left = end - start + 1
                while left > 0:
                    chunk = f.read(min(256 * 1024, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
        except (ConnectionResetError, BrokenPipeError, ConnectionAbortedError):
            pass


def lan_ip_towards(tv_ip):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((tv_ip, 9))
        return s.getsockname()[0]
    finally:
        s.close()


def start_server(bind_ip, port=8766):
    srv = ThreadingHTTPServer((bind_ip, port), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


# ---------------------------------------------------------------- TV commands (playback only)

class Player:
    def __init__(self, tv_ip, key_file=None, perms=None):
        self.tv_ip = tv_ip
        self.key_file = key_file or KEY_FILE
        self.perms = perms
        self.client = None

    async def connect(self):
        from bscpylgtv import WebOsClient
        os.makedirs(os.path.dirname(self.key_file), exist_ok=True)
        # The first time, the TV asks "allow this device?": accept it with the remote.
        self.client = await WebOsClient.create(self.tv_ip, states=[], key_file_path=self.key_file, ping_interval=None)
        # Newer webOS firmware rejects the shared signed manifest ("403 blacklisted certificate").
        # Register with the same permission list, unsigned: the TV then asks the owner to allow it.
        reg = self.client.registration_msg

        def unsigned():
            m = reg()
            m["payload"].get("manifest", {}).pop("signed", None)
            m["payload"].get("manifest", {}).pop("signatures", None)
            if self.perms is not None:
                m["payload"]["manifest"] = dict(m["payload"]["manifest"], permissions=list(self.perms))
            return m
        self.client.registration_msg = unsigned
        await self.client.connect()

    async def _req(self, uri, payload=None):
        if uri not in ALLOWED:
            raise PermissionError(f"blocked TV command: {uri}")
        if uri.startswith("system.launcher/") and (payload or {}).get("id") != MEDIA_APP:
            raise PermissionError(f"blocked app id for {uri}: {(payload or {}).get('id')}")
        return await self.client.request(uri, payload)

    async def close_media_app(self):
        return await self._req("system.launcher/close", {"id": MEDIA_APP})

    async def foreground(self):
        return await self._req("com.webos.applicationManager/getForegroundAppInfo")

    async def launch_media_app(self, url, title):
        return await self._req("system.launcher/launch", {"id": MEDIA_APP, "params": {"payload": [
            {"fullPath": url, "fileName": title, "mediaType": "VIDEO", "deviceType": "DMR",
             "thumbnail": "", "artist": "", "album": "", "dlnaInfo": {"flagVal": 4096, "cleartextSize": "-1",
             "contentLength": "-1", "opVal": 1, "protocolInfo": "http-get:*:video/mp4:DLNA.ORG_OP=01;"
             "DLNA.ORG_CI=0;DLNA.ORG_FLAGS=01700000000000000000000000000000", "duration": 0}}]}})

    async def disconnect(self):
        if self.client:
            try:
                await self.client.disconnect()
            except Exception:
                pass


def file_url(me, port, rel):
    fmt, name = rel.split("/", 1)
    if not resolve(f"/{fmt}/{name}"):
        raise SystemExit(f"not a pattern file: {rel}")
    return f"http://{me}:{port}/{fmt}/{urllib.parse.quote(name, safe='')}", os.path.splitext(name)[0]


async def spike(tv_ip, rel, hold, keep):
    me = lan_ip_towards(tv_ip)
    Handler.allowed_ip = tv_ip
    srv = start_server(me)
    url, title = file_url(me, srv.server_address[1], rel)
    print("serving", url)
    pl = Player(tv_ip)
    t0 = time.time()
    await pl.connect()
    print(f"connected to the TV in {time.time() - t0:.1f}s")
    print("before:", json.dumps(await pl.foreground()))
    t_open = time.time()
    res = await pl.launch_media_app(url, title)
    print(f"media app launch answered in {time.time() - t_open:.1f}s:", json.dumps(res))
    seen = 0
    end = time.time() + hold
    while time.time() < end:
        await asyncio.sleep(1)
        while seen < len(Handler.log):
            t, cmd, path, rng, ua = Handler.log[seen]
            print(f"  +{t - t_open:5.1f}s TV asked {cmd} Range={rng}")
            seen += 1
    print("after:", json.dumps(await pl.foreground()))
    if not keep:
        print("close:", json.dumps(await pl.close_media_app()))
    await pl.disconnect()
    srv.shutdown()


if __name__ == "__main__":
    # self-check of the file guard (no TV needed)
    assert resolve("/SDR/SDR-00-Quick%20check.mp4")
    for bad in ("/SDR/../SDR/SDR-00-Quick check.mp4", "/SDR/..%2F..%2Fwindows%2Fwin.ini", "/X/a.mp4",
                "/SDR/", "/SDR/rename-log.csv", "/DV/retired/x.mp4", "/SDR/C:%5Cwindows%5Cwin.ini"):
        assert resolve(bad) is None, bad
    ap = argparse.ArgumentParser()
    ap.add_argument("--tv", required=True)
    ap.add_argument("--file", required=True, help='e.g. "SDR/SDR-00-Quick check.mp4" (SDR, HDR10 or DV)')
    ap.add_argument("--hold", type=float, default=60, help="seconds to keep it playing")
    ap.add_argument("--keep", action="store_true", help="leave it playing at the end")
    a = ap.parse_args()
    asyncio.run(spike(a.tv, a.file, a.hold, a.keep))
