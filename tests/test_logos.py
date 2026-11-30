import json
import os
import tempfile
import unittest
import xml.etree.ElementTree as ET

from tablo_bridge import guide
from tablo_bridge.logos import CDN, LogoResolver, call_sign_base
from tablo_bridge.tablo import Tablo

LOCAL = ["/countries/united-states/us-local/cbs-4-wbz-us.png",
         "/countries/united-states/us-local/7-news-boston-whdh-us.png",
         "/countries/united-states/us-local/7-whdh-us.png",
         "/countries/united-states/us-local/nbc-10-wbts-cd-us.png",
         "/countries/united-states/us-local/abc-5-wbzx-us.png"]


def ch(major, minor, call_sign, network=None):
    return {"major": major, "minor": minor, "call_sign": call_sign, "network": network, "logos": []}


def resolver(overrides=None):
    path = None
    if overrides is not None:
        fd, path = tempfile.mkstemp(suffix=".json")
        with os.fdopen(fd, "w") as f:
            json.dump(overrides, f)
    r = LogoResolver(path, fetch_listing=False)
    r.local_files = LOCAL
    if path:
        os.remove(path)
    return r


class LogoTest(unittest.TestCase):
    def test_call_sign_base(self):
        self.assertEqual(call_sign_base("WBZ-DT"), "wbz")
        self.assertEqual(call_sign_base("WBTS-CD"), "wbts")
        self.assertEqual(call_sign_base("WCVB-TV"), "wcvb")

    def test_station_logo_beats_network(self):
        r = resolver()
        self.assertEqual(r.url_for(ch(4, 1, "WBZ-DT", "CBS")),
                         CDN + "/countries/united-states/us-local/cbs-4-wbz-us.png")
        self.assertEqual(r.url_for(ch(15, 1, "WBTS-CD", "NBC")),
                         CDN + "/countries/united-states/us-local/nbc-10-wbts-cd-us.png")

    def test_shortest_station_match_and_no_partial_match(self):
        r = resolver()
        self.assertTrue(r.url_for(ch(7, 1, "WHDH")).endswith("/7-whdh-us.png"))
        # "wbz" must not match "wbzx"
        self.assertNotIn("wbzx", r.url_for(ch(4, 1, "WBZ-DT", "CBS")))

    def test_network_and_subchannel_fallbacks(self):
        r = resolver()
        self.assertTrue(r.url_for(ch(10, 1, "WJAR", "NBC")).endswith("/nbc-us.png"))
        self.assertTrue(r.url_for(ch(6, 5, "MeTV", "OUTLAW")).endswith("/me-tv-us.png"))
        self.assertTrue(r.url_for(ch(12, 2, "Bounce", "MNT")).endswith("/bounce-us.png"))
        self.assertIsNone(r.url_for(ch(99, 1, "Nothing", None)))

    def test_overrides(self):
        r = resolver({"6.1": "https://example.test/roar.png", "WJAR": "none"})
        self.assertEqual(r.url_for(ch(6, 1, "WLNE-TV", "ROARTV")), "https://example.test/roar.png")
        self.assertIsNone(r.url_for(ch(10, 1, "WJAR", "NBC")))

    def test_in_xmltv(self):
        chans = [{"path": "/guide/channels/1", "channel": ch(4, 1, "WBZ-DT", "CBS")}]
        root = ET.fromstring(guide.build_xmltv(Tablo("1.2.3.4"), chans, {}, {}, logos=resolver()))
        self.assertTrue(root.find("channel/icon").get("src").endswith("/cbs-4-wbz-us.png"))
        root = ET.fromstring(guide.build_xmltv(Tablo("1.2.3.4"), chans, {}, {}))
        self.assertIsNone(root.find("channel/icon"))  # logos off


if __name__ == "__main__":
    unittest.main()
