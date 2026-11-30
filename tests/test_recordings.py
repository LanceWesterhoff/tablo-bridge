"""Recording sync tests against a fake Tablo (no network, nothing real is deleted)."""

import contextlib
import os
import shutil
import subprocess
import tempfile
import unittest

from tablo_bridge.recordings import RecordingSync, relative_path
from tablo_bridge.tablo import AIRING_PATH, Tablo

HAVE_FFMPEG = shutil.which("ffmpeg") and shutil.which("ffprobe")


def episode(oid, s=2, e=4, title="Pilot", state="finished", when="2026-11-24T01:30Z",
            protected=False, duration=2):
    return {"object_id": oid, "path": f"/recordings/series/episodes/{oid}",
            "series_path": "/recordings/series/9",
            "airing_details": {"datetime": when, "duration": duration, "show_title": "My Show"},
            "video_details": {"state": state, "duration": duration},
            "user_info": {"protected": protected},
            "episode": {"title": title, "season_number": s, "number": e}}


SHOWS = {"/recordings/series/9": {"series": {"title": "My Show"}}}


class FakeTablo:
    def __init__(self, source):
        self.recs, self.deleted, self.source, self.drive_ok = {}, [], source, True

    def harddrives(self):
        return [{"connected": self.drive_ok, "busy_state": "ready"}]

    def recordings(self):
        return dict(self.recs)

    def batch(self, paths):
        return {p: SHOWS[p] for p in paths if p in SHOWS}

    def delete_recording(self, path):
        assert AIRING_PATH.fullmatch(path), path
        self.deleted.append(path)
        self.recs.pop(path, None)

    @contextlib.contextmanager
    def session(self, path):
        class S:
            playlist_url = self.source
        yield S()


class NamingTest(unittest.TestCase):
    def test_episode(self):
        self.assertEqual(relative_path(episode(1), SHOWS),
                         os.path.join("TV Shows", "My Show", "Season 02", "My Show - S02E04 - Pilot"))

    def test_date_based_and_cleaning(self):
        r = episode(2, s=0, e=0, title="A/B: C?")
        rel = relative_path(r, SHOWS)
        self.assertTrue(rel.startswith(os.path.join("TV Shows", "My Show", "Season 2026", "My Show - 2026-11-2")))
        self.assertTrue(rel.endswith(" - A-B - C-"))

    def test_movie(self):
        r = {"path": "/recordings/movies/airings/5", "movie_path": "/recordings/movies/4",
             "movie_airing": {"release_year": 1948}, "airing_details": {"show_title": "Fort Apache"}}
        self.assertEqual(relative_path(r, {}),
                         os.path.join("Movies", "Fort Apache (1948)", "Fort Apache (1948)"))

    def test_delete_refuses_non_airing_paths(self):
        t = Tablo("127.0.0.1")
        for bad in ("/recordings/series/2198558", "/recordings/series/seasons/1", "/guide/series/1",
                    "/recordings/series/episodes/1/../../2"):
            with self.assertRaises(ValueError):
                t.delete_recording(bad)


@unittest.skipUnless(HAVE_FFMPEG, "needs ffmpeg")
class SyncTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.source = os.path.join(cls.tmp, "src.mkv")
        subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=d=2:s=64x48",
                        "-c:v", "mpeg4", cls.source], check=True)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp)

    def setUp(self):
        self.root = tempfile.mkdtemp(dir=self.tmp)
        self.tablo = FakeTablo(self.source)
        self.tablo.recs = {r["path"]: r for r in (episode(1), episode(2, state="recording"))}
        self.sync = RecordingSync(self.tablo, self.root, max_deletes=3)
        self.sync.load()
        self.sync.sync_once()  # first run: #1 is baseline, #2 still recording

    def add(self, *recs):
        for r in recs:
            self.tablo.recs[r["path"]] = r

    def file_of(self, oid):
        return os.path.join(self.root, self.sync.state["items"][f"/recordings/series/episodes/{oid}"]["file"])

    def test_new_only_and_copy_when_finished(self):
        self.assertEqual(self.sync.state["baseline"], ["/recordings/series/episodes/1"])
        self.assertEqual(self.sync.state["items"], {})
        self.tablo.recs["/recordings/series/episodes/2"]["video_details"]["state"] = "finished"
        self.add(episode(3, e=5, state="failed"))
        self.sync.sync_once()
        self.assertEqual(list(self.sync.state["items"]), ["/recordings/series/episodes/2"])
        self.assertTrue(os.path.exists(self.file_of(2)))
        self.assertIn("/recordings/series/episodes/3", self.sync.state["skipped"])
        self.assertEqual(os.listdir(self.sync.incoming), [])

    def test_name_collision_gets_suffix(self):
        self.add(episode(3), episode(4, when="2026-11-24T02:00Z"))  # same S02E04 as each other
        self.sync.sync_once()
        names = sorted(os.path.basename(self.file_of(i)) for i in (3, 4))
        self.assertEqual(len(set(names)), 2)

    def copied(self, *ids):
        self.add(*(episode(i, e=i) for i in ids))
        self.sync.sync_once()
        return [self.file_of(i) for i in ids]

    def test_plex_delete_needs_two_passes_then_deletes_on_tablo(self):
        f, = self.copied(10)
        os.remove(f)
        self.sync.sync_once()
        self.assertEqual(self.tablo.deleted, [])  # first sighting only
        self.sync.sync_once()
        self.assertEqual(self.tablo.deleted, ["/recordings/series/episodes/10"])
        self.assertNotIn("/recordings/series/episodes/10", self.sync.state["items"])
        self.sync.sync_once()  # not copied again
        self.assertEqual(self.sync.state["items"], {})

    def test_file_reappearing_cancels_delete(self):
        f, = self.copied(10)
        os.rename(f, f + ".x")
        self.sync.sync_once()
        os.rename(f + ".x", f)
        self.sync.sync_once()
        self.sync.sync_once()
        self.assertEqual(self.tablo.deleted, [])

    def test_tablo_delete_removes_copy_and_empty_dirs(self):
        f, = self.copied(10)
        del self.tablo.recs["/recordings/series/episodes/10"]
        self.sync.sync_once()
        self.assertFalse(os.path.exists(f))
        self.assertFalse(os.path.exists(os.path.join(self.root, "TV Shows", "My Show")))
        self.assertTrue(os.path.isdir(os.path.join(self.root, "TV Shows")))

    def test_protected_is_never_deleted(self):
        f, = self.copied(10)
        self.tablo.recs["/recordings/series/episodes/10"]["user_info"]["protected"] = True
        os.remove(f)
        self.sync.sync_once()
        self.sync.sync_once()
        self.assertEqual(self.tablo.deleted, [])

    def test_guard_all_copies_missing(self):
        for f in self.copied(10, 11):
            os.remove(f)
        self.sync.sync_once()
        self.sync.sync_once()
        self.assertEqual(self.tablo.deleted, [])

    def test_guard_over_limit(self):
        files = self.copied(10, 11, 12, 13, 14)
        for f in files[:4]:  # 4 > max_deletes=3
            os.remove(f)
        self.sync.sync_once()
        self.sync.sync_once()
        self.assertEqual(self.tablo.deleted, [])

    def test_guard_tablo_empty_or_drive_down(self):
        files = self.copied(10, 11)
        self.tablo.recs = {}
        self.sync.sync_once()
        self.tablo.drive_ok = False
        self.sync.sync_once()
        self.assertTrue(all(os.path.exists(f) for f in files))

    def test_delete_sync_off(self):
        f, = self.copied(10)
        self.sync.delete_sync = False
        os.remove(f)
        del self.tablo.recs["/recordings/series/episodes/1"]
        self.sync.sync_once()
        self.sync.sync_once()
        self.assertEqual(self.tablo.deleted, [])

    def test_state_survives_restart(self):
        self.copied(10)
        again = RecordingSync(self.tablo, self.root)
        again.load()
        self.assertIn("/recordings/series/episodes/10", again.state["items"])
        self.assertEqual(again.state["baseline"], ["/recordings/series/episodes/1"])


if __name__ == "__main__":
    unittest.main()
