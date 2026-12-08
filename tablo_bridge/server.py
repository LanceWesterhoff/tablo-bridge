"""HTTP server that emulates a Tablo to Plex as an HDHomeRun network tuner.

Plex Live TV/DVR talks to "HDHomeRun" devices with a few JSON endpoints
(discover.json, lineup.json, lineup_status.json) and pulls MPEG-TS from a
per-channel stream URL. This server answers those, and also serves an XMLTV
guide built from the Tablo's own guide data.
"""

import hashlib
import json
import logging
import shutil
import socket
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import uuid
from urllib.parse import parse_qs, urlparse

from . import discovery, guide
from .tablo import Tablo, TabloError

log = logging.getLogger(__name__)

CHUNK = 188 * 1024  # multiple of the MPEG-TS packet size


def local_ip_towards(host):
    """The address of this machine on the interface that reaches `host`."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((host, 9))
        return s.getsockname()[0]
    finally:
        s.close()


class Bridge:
    def __init__(self, tablo: Tablo, advertise_url, guide_refresh_hours=6,
                 lineup_refresh_minutes=30, ffmpeg="ffmpeg", device_id=None,
                 xmltv_file=None, logos=None):
        self.tablo = tablo
        self.advertise_url = advertise_url.rstrip("/")
        self.guide_refresh = guide_refresh_hours * 3600
        self.lineup_refresh = lineup_refresh_minutes * 60
        self.ffmpeg = ffmpeg
        self.xmltv_file = xmltv_file
        self.logos = logos  # LogoResolver, or None for no logos

        info = tablo.server_info()
        self.info = info
        self.tuner_count = int((info.get("model") or {}).get("tuners") or 2)
        sid = info.get("server_id", tablo.host)
        if device_id:
            self.device_id_int = int(device_id, 16)
            if not discovery.valid_device_id(self.device_id_int):
                log.warning("DEVICE_ID %s fails the HDHomeRun checksum; discovery may ignore it. "
                            "A valid one: %08X", device_id,
                            discovery.make_valid_device_id(self.device_id_int))
        else:
            raw = int(hashlib.sha1(sid.encode()).hexdigest()[:8], 16)
            self.device_id_int = discovery.make_valid_device_id(raw)
        self.device_id = f"{self.device_id_int:08X}"
        self.uuid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"tablo-bridge:{self.device_id}"))
        self.friendly_name = f"Tablo {info.get('name') or sid}".strip()

        self._lock = threading.Lock()
        self._channels = []
        self._channels_at = 0
        self._xmltv = None
        self._xmltv_ready = threading.Event()
        self._guide_wake = threading.Event()
        self.scan = {"in_progress": False, "progress": 0, "found": 0}
        self.active_streams = 0
        self.recordings = None  # RecordingSync, when enabled

    # -- lineup ------------------------------------------------------------
    def channels(self, force=False):
        with self._lock:
            stale = time.time() - self._channels_at > self.lineup_refresh
        if force or stale or not self._channels:
            try:
                chans = self.tablo.channels()
                with self._lock:
                    self._channels, self._channels_at = chans, time.time()
            except TabloError as e:
                log.warning("Could not refresh channel list: %s", e)
        return self._channels

    def channel_by_number(self, number):
        for ch in self.channels():
            if guide.guide_number(ch) == number:
                return ch
        return None

    def lineup(self):
        out = []
        for ch in self.channels():
            c = ch["channel"]
            num = guide.guide_number(ch)
            entry = {
                "GuideNumber": num,
                "GuideName": c["call_sign"],
                "URL": f"{self.advertise_url}/auto/v{num}",
            }
            if (c.get("resolution") or "").startswith("hd"):
                entry["HD"] = 1
            out.append(entry)
        return out

    def discover(self):
        return {
            "FriendlyName": self.friendly_name,
            "Manufacturer": "Silicondust",
            "ModelNumber": "HDTC-2US",
            "FirmwareName": "hdhomeruntc_atsc",
            "FirmwareVersion": "20200101",
            "TunerCount": self.tuner_count,
            "DeviceID": self.device_id,
            "DeviceAuth": "tablo",
            "BaseURL": self.advertise_url,
            "LineupURL": f"{self.advertise_url}/lineup.json",
        }

    def device_xml(self):
        d = self.discover()
        return f"""<?xml version="1.0" encoding="UTF-8"?>
<root xmlns="urn:schemas-upnp-org:device-1-0">
  <specVersion><major>1</major><minor>0</minor></specVersion>
  <URLBase>{d['BaseURL']}</URLBase>
  <device>
    <deviceType>urn:schemas-upnp-org:device:MediaServer:1</deviceType>
    <friendlyName>{d['FriendlyName']}</friendlyName>
    <manufacturer>{d['Manufacturer']}</manufacturer>
    <modelName>{d['ModelNumber']}</modelName>
    <modelNumber>{d['ModelNumber']}</modelNumber>
    <serialNumber></serialNumber>
    <UDN>uuid:{self.uuid}</UDN>
  </device>
</root>
""".encode()

    # -- channel scan ------------------------------------------------------
    def start_scan(self):
        """Plex's "scan channels": re-read the Tablo's channel list, then rebuild the guide.

        This doesn't rescan the antenna (that would change the Tablo's own lineup);
        run a channel scan in the Tablo app for that, then scan in Plex.
        """
        with self._lock:
            if self.scan["in_progress"]:
                return
            self.scan = {"in_progress": True, "progress": 0, "found": 0}
        threading.Thread(target=self._scan, daemon=True, name="scan").start()

    def _scan(self):
        before = {guide.guide_number(c) for c in self._channels}
        try:
            chans = self.channels(force=True)
            now = {guide.guide_number(c) for c in chans}
            if before:
                log.info("Channel scan: %d channels (%d new, %d gone)",
                         len(now), len(now - before), len(before - now))
            else:
                log.info("Channel scan: %d channels", len(now))
            self._guide_wake.set()  # rebuild the guide so new channels get listings
        finally:
            with self._lock:
                self.scan = {"in_progress": False, "progress": 100, "found": len(self._channels)}

    def lineup_status(self):
        st = {"ScanInProgress": 0, "ScanPossible": 1, "Source": "Antenna", "SourceList": ["Antenna"]}
        if self.scan["in_progress"]:
            st = {"ScanInProgress": 1, "Progress": self.scan["progress"], "Found": self.scan["found"]}
        return st

    # -- guide -------------------------------------------------------------
    def refresh_guide(self):
        t0 = time.time()
        chans, airings, shows = guide.fetch_guide(self.tablo)
        xml = guide.build_xmltv(self.tablo, chans, airings, shows, logos=self.logos)
        with self._lock:
            self._xmltv = xml
            self._channels, self._channels_at = chans, time.time()
        self._xmltv_ready.set()
        if self.xmltv_file:
            tmp = self.xmltv_file + ".tmp"
            with open(tmp, "wb") as f:
                f.write(xml)
            shutil.move(tmp, self.xmltv_file)
        log.info("Guide built: %d bytes in %.1fs", len(xml), time.time() - t0)

    def guide_loop(self):
        while True:
            try:
                self.refresh_guide()
                delay = self.guide_refresh
            except Exception:  # keep the thread alive, retry sooner
                log.exception("Guide refresh failed")
                delay = 300
            self._guide_wake.wait(delay)
            self._guide_wake.clear()

    def xmltv(self, wait=300):
        self._xmltv_ready.wait(wait)
        return self._xmltv


class Handler(BaseHTTPRequestHandler):
    bridge: Bridge = None
    protocol_version = "HTTP/1.1"
    server_version = "TabloPlexBridge/1.0"

    def log_message(self, fmt, *args):
        log.debug("%s - %s", self.address_string(), fmt % args)

    def _send(self, code, body, ctype="application/json"):
        if not isinstance(body, (bytes, bytearray)):
            body = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_HEAD(self):
        self.do_GET()

    def do_POST(self):
        url = urlparse(self.path)
        log.info("POST %s from %s", self.path, self.client_address[0])
        if url.path == "/lineup.post":
            self.lineup_post(parse_qs(url.query))
        else:
            self._send(404, {"error": "not found"})

    def lineup_post(self, query):
        action = (query.get("scan") or [""])[0]
        if action == "start":
            self.bridge.start_scan()
        elif action not in ("abort", ""):  # abort: the re-read is too quick to stop
            self._send(400, {"error": f"unknown scan action {action!r}"})
            return
        self._send(200, b"", "text/plain")

    def do_GET(self):
        b = self.bridge
        path = urlparse(self.path).path.rstrip("/") or "/"
        log.info("%s %s from %s", self.command, path, self.client_address[0])
        if path in ("/discover.json", "/"):
            self._send(200, b.discover())
        elif path == "/lineup_status.json":
            self._send(200, b.lineup_status())
        elif path == "/lineup.json":
            self._send(200, b.lineup())
        elif path in ("/device.xml", "/capability"):
            self._send(200, b.device_xml(), "application/xml")
        elif path in ("/xmltv.xml", "/guide.xml", "/epg.xml"):
            xml = b.xmltv()
            if xml is None:
                self._send(503, {"error": "guide not built yet"})
            else:
                self._send(200, xml, "application/xml; charset=utf-8")
        elif path == "/status.json":
            try:
                tuners = b.tablo.tuners()
            except TabloError as e:
                tuners = str(e)
            self._send(200, {"tablo": b.info, "active_streams": b.active_streams, "tuners": tuners,
                             "recordings": b.recordings.summary() if b.recordings else None})
        elif path.startswith("/auto/v"):
            self.stream(path[len("/auto/v"):])
        else:
            self._send(404, {"error": "not found"})

    # -- streaming ---------------------------------------------------------
    def stream(self, number):
        b = self.bridge
        ch = b.channel_by_number(number)
        if ch is None:
            self._send(404, {"error": f"unknown channel {number}"})
            return
        if self.command == "HEAD":
            self.send_response(200)
            self.send_header("Content-Type", "video/mp2t")
            self.end_headers()
            return
        session = b.tablo.session(ch["path"])
        try:
            session.__enter__()
        except TabloError as e:
            log.warning("Tablo refused to tune %s: %s", number, e)
            # HDHomeRun answers 503 when all tuners are busy; Plex understands it.
            self._send(503, {"error": str(e)})
            return
        log.info("Streaming %s (%s) session %s", number, ch["channel"]["call_sign"], session.token)

        cmd = [b.ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error",
               "-i", session.playlist_url, "-map", "0", "-c", "copy", "-f", "mpegts", "pipe:1"]
        proc = None
        counted = False
        sent = 0
        try:
            try:
                proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, bufsize=0)
            except OSError as e:
                log.warning("Could not start ffmpeg for %s: %s", number, e)
                self._send(502, {"error": "could not start ffmpeg"})
                return
            with b._lock:
                b.active_streams += 1
                counted = True
            self.send_response(200)
            self.send_header("Content-Type", "video/mp2t")
            self.send_header("Connection", "close")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.close_connection = True
            while True:
                data = proc.stdout.read(CHUNK)
                if not data:
                    log.info("ffmpeg ended stream %s (exit %s)", number, proc.poll())
                    break
                self.wfile.write(data)
                sent += len(data)
        except (BrokenPipeError, ConnectionResetError):
            log.info("Client closed stream %s", number)
        finally:
            try:
                if proc is not None:
                    try:
                        if proc.poll() is None:
                            proc.terminate()
                        try:
                            proc.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                            proc.wait()
                    finally:
                        proc.stdout.close()
            finally:
                try:
                    # Always release the specific session, even on ffmpeg failure.
                    session.__exit__(None, None, None)
                finally:
                    if counted:
                        with b._lock:
                            b.active_streams -= 1
                    log.info("Stream %s stopped after %.1f MB", number, sent / 1e6)


def serve(bridge: Bridge, bind="0.0.0.0", port=5004, discover=True):
    Handler.bridge = bridge
    httpd = ThreadingHTTPServer((bind, port), Handler)
    httpd.daemon_threads = True
    threading.Thread(target=bridge.guide_loop, daemon=True).start()
    if discover:
        discovery.HDHomeRunResponder(bridge).start()
        discovery.SSDPResponder(bridge).start()
    log.info("Tablo bridge for %s listening on %s:%d (advertised as %s)",
             bridge.tablo.host, bind, port, bridge.advertise_url)
    httpd.serve_forever()
