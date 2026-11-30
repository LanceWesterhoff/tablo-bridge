import unittest
import xml.etree.ElementTree as ET

from tablo_bridge import guide
from tablo_bridge.tablo import Tablo

CH = {"object_id": 1, "path": "/guide/channels/1",
      "channel": {"call_sign": "WXYZ", "major": 6, "minor": 1, "network": "ABC",
                  "resolution": "hd_720", "logos": []}}
EP = {"path": "/guide/series/episodes/10", "series_path": "/guide/series/9",
      "episode": {"title": "Pilot", "description": "First one.", "number": 1,
                  "season_number": 2, "orig_air_date": "2020-01-02"},
      "airing_details": {"datetime": "2026-11-26T16:00Z", "duration": 1800,
                         "channel_path": "/guide/channels/1", "show_title": "Show"},
      "qualifiers": ["new", "cc"]}
MV = {"path": "/guide/movies/airings/11", "movie_path": "/guide/movies/8",
      "movie_airing": {"release_year": 1948},
      "airing_details": {"datetime": "2026-11-26T16:30Z", "duration": 7200,
                         "channel_path": "/guide/channels/1", "show_title": "Film"},
      "qualifiers": []}
SHOWS = {"/guide/series/9": {"series": {"genres": ["Comedy"], "cast": ["A"],
                                        "thumbnail_image": {"image_id": 5}}},
         "/guide/movies/8": {"movie": {"plot": "Plot.", "genres": ["Western"],
                                       "directors": ["D"], "cast": []}}}


class GuideTest(unittest.TestCase):
    def test_build(self):
        xml = guide.build_xmltv(Tablo("1.2.3.4"), [CH], {EP["path"]: EP, MV["path"]: MV}, SHOWS)
        root = ET.fromstring(xml)
        self.assertEqual(root.find("channel").get("id"), "6.1")
        ep, mv = root.findall("programme")
        self.assertEqual(ep.get("start"), "20261126160000 +0000")
        self.assertEqual(ep.get("stop"), "20261126163000 +0000")
        self.assertEqual(ep.findtext("sub-title"), "Pilot")
        self.assertEqual([c.text for c in ep.findall("category")], ["Series", "Comedy"])
        self.assertEqual(ep.find("episode-num[@system='onscreen']").text, "S02E01")
        self.assertEqual(ep.find("episode-num[@system='xmltv_ns']").text, "1.0.")
        self.assertIsNotNone(ep.find("new"))
        self.assertEqual(ep.find("icon").get("src"), "http://1.2.3.4:8885/images/5")
        self.assertEqual([c.text for c in mv.findall("category")], ["Movie", "Western"])
        self.assertEqual(mv.findtext("date"), "1948")
        self.assertEqual(mv.findtext("credits/director"), "D")


if __name__ == "__main__":
    unittest.main()
