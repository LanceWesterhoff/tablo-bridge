"""Minimal client for the Tablo (legacy, gen 1-3) local REST API on port 8885.

Implements read operations, watch sessions (start, keepalive, end) and deleting
a single recorded airing. Nothing here touches schedules or channels.
"""

import json
import logging
import re
import threading
import urllib.error
import urllib.request

log = logging.getLogger(__name__)

BATCH_SIZE = 50
AIRING_PATH = re.compile(r"/recordings/(series/episodes|movies/airings|sports/events)/\d+")


class TabloError(Exception):
    pass


class Tablo:
    def __init__(self, host, port=8885, timeout=30):
        self.host = host
        self.base = f"http://{host}:{port}"
        self.timeout = timeout

    # -- transport -------------------------------------------------------
    def _request(self, method, path, body=None):
        data = None
        headers = {}
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read()
                if method == "DELETE" and path.startswith("/player/sessions/"):
                    log.info("Tablo session DELETE %s -> HTTP %s (%d response bytes)",
                             path, resp.status, len(raw))
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")[:500]
            raise TabloError(f"{method} {path} -> HTTP {e.code}: {detail}") from e
        except (urllib.error.URLError, OSError) as e:
            raise TabloError(f"{method} {path} failed: {e}") from e
        if not raw:
            return None
        result = json.loads(raw)
        if isinstance(result, dict) and "error" in result and len(result) == 1:
            raise TabloError(f"{method} {path}: {result['error']}")
        return result

    def get(self, path):
        return self._request("GET", path)

    def post(self, path, body=None):
        return self._request("POST", path, body)

    def batch(self, paths):
        """Resolve many object paths at once. Returns {path: object}."""
        out = {}
        paths = list(dict.fromkeys(paths))
        for i in range(0, len(paths), BATCH_SIZE):
            chunk = paths[i:i + BATCH_SIZE]
            res = self.post("/batch", chunk) or {}
            out.update({k: v for k, v in res.items() if v is not None})
        return out

    # -- server ----------------------------------------------------------
    def server_info(self):
        return self.get("/server/info")

    def tuners(self):
        return self.get("/server/tuners")

    # -- guide -----------------------------------------------------------
    def channels(self):
        """Return channel objects sorted by major/minor number."""
        objs = self.batch(self.get("/guide/channels"))
        chans = list(objs.values())
        chans.sort(key=lambda c: (c["channel"]["major"], c["channel"]["minor"]))
        return chans

    def airing_paths(self):
        return self.get("/guide/airings")

    # -- live tv ---------------------------------------------------------
    def watch(self, channel_path):
        """Start a live session. Returns dict with token, playlist_url, keepalive."""
        return self.post(f"{channel_path}/watch")

    def keepalive(self, token):
        return self.post(f"/player/sessions/{token}/keepalive")

    def end_session(self, token):
        """End a player session (frees nothing else: not a recording or schedule)."""
        return self._request("DELETE", f"/player/sessions/{token}")

    def session(self, path):
        """Context manager: watch `path` (channel or recording), keep it alive, end it."""
        return WatchSession(self, path)

    # -- recordings --------------------------------------------------------
    def harddrives(self):
        return self.get("/server/harddrives")

    def recordings(self):
        """All recording airings: {path: object}."""
        return self.batch(self.get("/recordings/airings"))

    def delete_recording(self, path):
        """Permanently delete one recorded airing from the Tablo."""
        # Only single airings. Never a series/season/show path, which could cover many recordings.
        if not AIRING_PATH.fullmatch(path):
            raise ValueError(f"refusing to delete non-airing path {path!r}")
        return self._request("DELETE", path)

    def image_url(self, image_id):
        return f"{self.base}/images/{int(image_id)}"


class WatchSession:
    def __init__(self, tablo, path):
        self.tablo, self.path = tablo, path
        self._stop = threading.Event()
        self._keepalive_thread = None

    def __enter__(self):
        s = self.tablo.watch(self.path)
        self.token = s["token"]
        try:
            self.playlist_url = s["playlist_url"]
            interval = max(10, int(s.get("keepalive") or 120) // 3)
            thread = threading.Thread(target=self._keepalive, args=(interval,), daemon=True)
            thread.start()
            self._keepalive_thread = thread
        except Exception:
            # The watch request already allocated a session.
            self.__exit__(None, None, None)
            raise
        return self

    def _keepalive(self, interval):
        while not self._stop.wait(interval):
            try:
                self.tablo.keepalive(self.token)
            except TabloError as e:
                log.warning("Keepalive for %s failed: %s", self.token, e)

    def __exit__(self, *exc):
        self._stop.set()
        # Do not DELETE while a keepalive request is still in flight.
        if self._keepalive_thread is not None:
            self._keepalive_thread.join()
        log.info("Ending Tablo session %s", self.token)
        try:
            self.tablo.end_session(self.token)
        except (TabloError, ValueError) as e:
            log.warning("Could not end session %s: %s", self.token, e)
        else:
            log.info("Tablo accepted session end for %s", self.token)
        return False
