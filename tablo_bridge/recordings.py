"""Copy new Tablo recordings into Plex library folders and keep deletes in sync.

Layout under the recordings root (point two Plex libraries at the subfolders):

    TV Shows/<Show>/Season 02/<Show> - S02E04 - <Title>.mkv
    TV Shows/<Show>/Season 2026/<Show> - 2026-11-24 - <Title>.mkv   (no episode number)
    Movies/<Title> (<Year>)/<Title> (<Year>).mkv
    .tablo-sync/state.json   sync state (hidden from Plex)
    .tablo-sync/incoming/    partial copies (hidden from Plex)

Only recordings that finish after the first run are copied ("new only").

Deletes go both ways, for files this sync created:
  * a copied file deleted in Plex  -> its recording is deleted on the Tablo
  * a recording deleted on the Tablo -> its copied file is deleted
with these safeguards: a file must be missing on two passes in a row, protected
Tablo recordings are never deleted, nothing is deleted when the Tablo's drive
isn't ready or its recording list is empty, and a pass that would delete more
than `max_deletes` items, or that finds every copy (or every copied recording)
missing at once, deletes nothing.
"""

import datetime as dt
import json
import logging
import os
import re
import subprocess
import threading
import time

from .tablo import AIRING_PATH, TabloError

log = logging.getLogger(__name__)

STATE_DIR = ".tablo-sync"
BAD_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


def clean(name, limit=120):
    name = (name or "").replace(": ", " - ")
    name = BAD_CHARS.sub("-", name).strip().strip(".")
    name = re.sub(r"\s+", " ", name)
    return name[:limit].rstrip(" .") or "Unknown"


def _airing_time(rec):
    s = (rec.get("airing_details") or {}).get("datetime")
    if not s:
        return None
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone()  # container TZ


def relative_path(rec, shows):
    """Plex-style relative path (without extension) for one recording."""
    det = rec.get("airing_details") or {}
    title = det.get("show_title") or "Unknown"
    when = _airing_time(rec)
    if "movie_airing" in rec or "/movies/" in rec["path"]:
        movie = (shows.get(rec.get("movie_path")) or {}).get("movie") or {}
        year = (rec.get("movie_airing") or {}).get("release_year") or movie.get("release_year")
        name = clean(f"{movie.get('title') or title}" + (f" ({year})" if year else ""))
        return os.path.join("Movies", name, name)

    if "episode" in rec:
        series = (shows.get(rec.get("series_path")) or {}).get("series") or {}
        show = clean(series.get("title") or title)
        ep = rec.get("episode") or {}
        s, e, ep_title = ep.get("season_number") or 0, ep.get("number") or 0, ep.get("title")
        if s and e:
            name = f"{show} - S{s:02d}E{e:02d}"
            if ep_title:
                name += f" - {clean(ep_title, 80)}"
            return os.path.join("TV Shows", show, f"Season {s:02d}", name)
        extra = ep_title
    else:  # sports event, or anything else: date-based episode of a "show"
        show = clean(title)
        extra = (rec.get("event") or {}).get("title")
    day = when.strftime("%Y-%m-%d") if when else "0000-00-00"
    name = f"{show} - {day}"
    if extra and extra != title:
        name += f" - {clean(extra, 80)}"
    year = when.strftime("%Y") if when else "0000"
    return os.path.join("TV Shows", show, f"Season {year}", name)


class RecordingSync:
    def __init__(self, tablo, root, ffmpeg="ffmpeg", interval_minutes=5,
                 max_deletes=5, delete_sync=True):
        self.tablo = tablo
        self.root = os.path.abspath(root)
        self.ffmpeg = ffmpeg
        self.ffprobe = os.path.join(os.path.dirname(ffmpeg), "ffprobe") if os.sep in ffmpeg else "ffprobe"
        self.interval = interval_minutes * 60
        self.max_deletes = max_deletes
        self.delete_sync = delete_sync
        self.state_dir = os.path.join(self.root, STATE_DIR)
        self.state_file = os.path.join(self.state_dir, "state.json")
        self.incoming = os.path.join(self.state_dir, "incoming")
        self.status = {"last_pass": None, "last_error": None, "copying": None}
        self.state = None

    # -- state -------------------------------------------------------------
    def load(self):
        if not os.path.isdir(self.root):
            raise RuntimeError(f"recordings folder {self.root} does not exist")
        os.makedirs(self.incoming, exist_ok=True)
        for f in os.listdir(self.incoming):  # leftovers from an interrupted copy
            os.remove(os.path.join(self.incoming, f))
        if os.path.exists(self.state_file):
            with open(self.state_file) as f:
                self.state = json.load(f)
        else:
            self.state = None  # first run: baseline is taken on the first pass

    def save(self):
        tmp = self.state_file + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.state, f, indent=1, sort_keys=True)
        os.replace(tmp, self.state_file)

    # -- main loop ---------------------------------------------------------
    def loop(self):
        while True:
            try:
                self.sync_once()
                self.status["last_error"] = None
            except Exception as e:
                log.exception("Recording sync failed")
                self.status["last_error"] = str(e)
            self.status["last_pass"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
            time.sleep(self.interval)

    def start(self):
        self.load()
        threading.Thread(target=self.loop, daemon=True, name="recording-sync").start()

    def drive_ready(self):
        drives = self.tablo.harddrives() or []
        return any(d.get("connected") and d.get("busy_state") == "ready" for d in drives)

    def sync_once(self):
        if not self.drive_ready():
            log.warning("Tablo drive not ready; skipping recording sync")
            return
        recs = self.tablo.recordings()

        if self.state is None:
            done = sorted(p for p, r in recs.items() if self._state_of(r) in ("finished", "failed"))
            self.state = {"version": 1, "baseline": done, "items": {}, "skipped": {}}
            self.save()
            log.info("Recording sync initialised: %d existing recordings left on the Tablo only", len(done))

        if self.delete_sync:
            self._sync_deletes(recs)
        self._copy_new(recs)

    @staticmethod
    def _state_of(rec):
        return (rec.get("video_details") or {}).get("state")

    # -- deletes -----------------------------------------------------------
    def _sync_deletes(self, recs):
        items = self.state["items"]
        if not items:
            return
        if not recs:
            log.error("Tablo returned no recordings while %d copies exist; not deleting anything", len(items))
            return

        gone_on_tablo = [p for p in items if p not in recs]
        now = time.time()
        gone_in_plex = []
        for p, it in items.items():
            if p not in recs:
                continue
            if os.path.exists(os.path.join(self.root, it["file"])):
                it.pop("missing_since", None)
            elif "missing_since" not in it:
                it["missing_since"] = now  # confirm on the next pass
            else:
                gone_in_plex.append(p)

        total = len(gone_on_tablo) + len(gone_in_plex)
        on_tablo = len(items) - len(gone_on_tablo)
        reason = None
        if total > self.max_deletes:
            reason = f"more than the limit of {self.max_deletes}"
        elif len(gone_in_plex) >= 2 and len(gone_in_plex) == on_tablo:
            reason = "every copied file is missing (is the recordings folder mounted?)"
        elif len(gone_on_tablo) >= 2 and len(gone_on_tablo) == len(items):
            reason = "every copied recording is missing on the Tablo (drive problem?)"
        if reason:
            log.error("Refusing to sync %d deletes (%d from Tablo, %d from Plex): %s. Nothing was deleted. "
                      "Raise RECORDINGS_MAX_DELETES for one run if this is intended.",
                      total, len(gone_on_tablo), len(gone_in_plex), reason)
            self.save()
            return

        for p in gone_on_tablo:
            f = os.path.join(self.root, items[p]["file"])
            log.info("Recording %s was deleted on the Tablo; removing %s", p, items[p]["file"])
            if os.path.exists(f):
                os.remove(f)
                self._prune_dirs(os.path.dirname(f))
            del items[p]

        for p in gone_in_plex:
            rec = recs[p]
            if (rec.get("user_info") or {}).get("protected"):
                log.warning("%s was deleted in Plex but is protected on the Tablo; keeping it there", p)
                self.state["skipped"][p] = "protected; deleted in Plex"
                del items[p]
                continue
            log.info("%s was deleted in Plex; deleting recording %s on the Tablo", items[p]["file"], p)
            try:
                self.tablo.delete_recording(p)
            except (TabloError, ValueError) as e:
                log.error("Could not delete %s on the Tablo: %s", p, e)
                continue
            del items[p]
            self.state["skipped"][p] = "deleted"
        self.save()

    def _prune_dirs(self, d):
        stop = {self.root, os.path.join(self.root, "TV Shows"), os.path.join(self.root, "Movies")}
        while d not in stop and d.startswith(self.root) and os.path.isdir(d) and not os.listdir(d):
            os.rmdir(d)
            d = os.path.dirname(d)

    # -- copies ------------------------------------------------------------
    def _copy_new(self, recs):
        st = self.state
        todo = [p for p, r in recs.items()
                if p not in st["items"] and p not in st["skipped"] and p not in st["baseline"]]
        if not todo:
            return
        failed = [p for p in todo if self._state_of(recs[p]) == "failed"]
        for p in failed:
            st["skipped"][p] = "failed on Tablo"
        ready = sorted((p for p in todo if self._state_of(recs[p]) == "finished"
                        and AIRING_PATH.fullmatch(p)), key=lambda p: recs[p]["airing_details"]["datetime"])
        if failed:
            self.save()
        if not ready:
            return
        parents = {recs[p].get(k) for p in ready for k in ("series_path", "movie_path", "sport_path")}
        shows = self.tablo.batch([x for x in parents if x])
        for p in ready:
            self._copy(p, recs[p], shows)

    def _unique(self, rel, rec):
        taken = {it["file"] for it in self.state["items"].values()}
        cand = rel
        when = _airing_time(rec)
        n = 1
        while cand + ".mkv" in taken or os.path.exists(os.path.join(self.root, cand + ".mkv")):
            n += 1
            suffix = when.strftime(" %H%M") if when and n == 2 else f" ({n})"
            cand = rel + suffix
        return cand + ".mkv"

    def _copy(self, path, rec, shows):
        rel = self._unique(relative_path(rec, shows), rec)
        expected = (rec.get("video_details") or {}).get("duration") or 0
        tmp = os.path.join(self.incoming, f"{rec['object_id']}.mkv")
        log.info("Copying %s -> %s", path, rel)
        self.status["copying"] = rel
        t0 = time.time()
        try:
            with self.tablo.session(path) as s:
                cmd = [self.ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", "-y",
                       "-i", s.playlist_url, "-map", "0", "-c", "copy", tmp]
                r = subprocess.run(cmd, capture_output=True, text=True)
            if r.returncode != 0:
                raise RuntimeError(f"ffmpeg exit {r.returncode}: {r.stderr.strip()[-300:]}")
            got = self._duration(tmp)
            if expected and got is not None and got < expected * 0.9:
                raise RuntimeError(f"copy is {got:.0f}s, expected about {expected}s")
            dest = os.path.join(self.root, rel)
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            os.replace(tmp, dest)
        except (TabloError, RuntimeError, OSError) as e:
            log.error("Copy of %s failed (will retry next pass): %s", path, e)
            if os.path.exists(tmp):
                os.remove(tmp)
            return
        finally:
            self.status["copying"] = None
        self.state["items"][path] = {"file": rel, "copied_at": int(time.time())}
        self.save()
        log.info("Copied %s in %.0fs", rel, time.time() - t0)

    def _duration(self, f):
        try:
            r = subprocess.run([self.ffprobe, "-v", "error", "-show_entries", "format=duration",
                                "-of", "default=nw=1:nk=1", f], capture_output=True, text=True)
            return float(r.stdout.strip())
        except (OSError, ValueError):
            return None

    def summary(self):
        st = self.state or {}
        return {**self.status, "root": self.root, "copied": len(st.get("items", {})),
                "baseline": len(st.get("baseline", [])), "skipped": len(st.get("skipped", {})),
                "delete_sync": self.delete_sync}
