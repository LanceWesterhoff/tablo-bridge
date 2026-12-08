"""Regression tests for playback session and ffmpeg cleanup (no hardware needed)."""
import io
import subprocess
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

from tablo_bridge.server import Handler
from tablo_bridge.tablo import Tablo, TabloError, WatchSession


class WatchSessionTests(unittest.TestCase):
    def test_close_waits_for_inflight_keepalive(self):
        entered = threading.Event()
        release = threading.Event()
        events = []
        tablo = Mock()
        tablo.watch.return_value = {"token": "owned", "playlist_url": "url"}

        def keepalive(token):
            self.assertEqual(token, "owned")
            entered.set()
            if not release.wait(5):
                raise RuntimeError("test keepalive timed out")
            events.append("keepalive done")

        tablo.keepalive.side_effect = keepalive
        tablo.end_session.side_effect = lambda token: events.append(("end", token))
        session = WatchSession(tablo, "/channel")
        # Exercise the real keepalive loop without waiting its production interval.
        loop = session._keepalive
        session._keepalive = lambda interval: loop(0.001)
        session.__enter__()
        closer = threading.Thread(target=session.__exit__, args=(None, None, None))
        try:
            self.assertTrue(entered.wait(2))
            closer.start()
            self.assertTrue(session._stop.wait(2))
            tablo.end_session.assert_not_called()
        finally:
            release.set()
            if closer.ident is not None:
                closer.join(5)
            else:
                session.__exit__(None, None, None)
        self.assertFalse(closer.is_alive())
        self.assertEqual(events, ["keepalive done", ("end", "owned")])
        tablo.keepalive.assert_called_once_with("owned")
        tablo.end_session.assert_called_once_with("owned")

    def test_invalid_watch_response_releases_owned_token(self):
        tablo = Mock()
        tablo.watch.return_value = {"token": "owned"}
        with self.assertRaises(KeyError):
            WatchSession(tablo, "/channel").__enter__()
        tablo.end_session.assert_called_once_with("owned")

    def test_failed_delete_is_logged(self):
        tablo = Mock()
        tablo.watch.return_value = {"token": "owned", "playlist_url": "url"}
        tablo.end_session.side_effect = TabloError("test failure")
        with self.assertLogs("tablo_bridge.tablo", level="WARNING") as logs:
            with WatchSession(tablo, "/channel"):
                pass
        self.assertIn("Could not end session owned", "\n".join(logs.output))
        tablo.end_session.assert_called_once_with("owned")

    def test_delete_response_status_logged(self):
        response = Mock(status=204)
        response.read.return_value = b""
        with patch("tablo_bridge.tablo.urllib.request.urlopen") as urlopen:
            urlopen.return_value.__enter__.return_value = response
            with self.assertLogs("tablo_bridge.tablo", level="INFO") as logs:
                Tablo("localhost").end_session("owned")
        request = urlopen.call_args.args[0]
        self.assertEqual(request.get_method(), "DELETE")
        self.assertTrue(request.full_url.endswith("/player/sessions/owned"))
        self.assertIn("HTTP 204", "\n".join(logs.output))


class HandlerCleanupTests(unittest.TestCase):
    def setUp(self):
        self.session = MagicMock(token="owned", playlist_url="url")
        self.handler = Handler.__new__(Handler)
        self.handler.command = "GET"
        self.handler.bridge = SimpleNamespace(
            channel_by_number=lambda number: {
                "path": "/channel", "channel": {"call_sign": "TEST"}
            },
            tablo=Mock(), ffmpeg="ffmpeg", _lock=threading.Lock(), active_streams=0,
        )
        self.handler.bridge.tablo.session.return_value = self.session
        self.handler._send = Mock()
        self.handler.send_response = Mock()
        self.handler.send_header = Mock()
        self.handler.end_headers = Mock()
        self.handler.wfile = Mock()

    def assert_released(self):
        self.session.__exit__.assert_called_once_with(None, None, None)
        self.assertEqual(self.handler.bridge.active_streams, 0)

    def test_popen_failure_releases_session(self):
        with patch("tablo_bridge.server.subprocess.Popen", side_effect=OSError("test")):
            self.handler.stream("8.1")
        self.handler._send.assert_called_once_with(502, {"error": "could not start ffmpeg"})
        self.assert_released()

    def test_kill_is_followed_by_wait_on_client_disconnect(self):
        proc = Mock(stdout=io.BytesIO(b"data"))
        proc.poll.return_value = None
        proc.wait.side_effect = [subprocess.TimeoutExpired("ffmpeg", 5), 0]
        self.handler.wfile.write.side_effect = BrokenPipeError
        with patch("tablo_bridge.server.subprocess.Popen", return_value=proc):
            self.handler.stream("8.1")
        proc.terminate.assert_called_once()
        proc.kill.assert_called_once()
        self.assertEqual(proc.wait.call_count, 2)
        self.assertTrue(proc.stdout.closed)
        self.assert_released()

    def test_cleanup_exception_still_releases_session(self):
        proc = Mock(stdout=io.BytesIO(b""))
        proc.poll.return_value = None
        proc.terminate.side_effect = OSError("test")
        with patch("tablo_bridge.server.subprocess.Popen", return_value=proc):
            with self.assertRaises(OSError):
                self.handler.stream("8.1")
        self.assertTrue(proc.stdout.closed)
        self.assert_released()


if __name__ == "__main__":
    unittest.main()
