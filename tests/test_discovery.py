import socket
import struct
import time
import unittest

from tablo_bridge import discovery as d
from tablo_bridge.server import Bridge


class DeviceIdTest(unittest.TestCase):
    def test_make_valid(self):
        self.assertFalse(d.valid_device_id(0x75C37D3E))
        fixed = d.make_valid_device_id(0x75C37D3E)
        self.assertTrue(d.valid_device_id(fixed))
        self.assertEqual(fixed & 0xFFFFFFF0, 0x75C37D30)  # only the last digit changes

    def test_every_prefix_has_a_valid_id(self):
        for raw in (0, 0x12345678, 0xFFFFFFFF, 0xA5A5A5A5):
            self.assertTrue(d.valid_device_id(d.make_valid_device_id(raw)))


class PacketTest(unittest.TestCase):
    def test_reply_round_trip(self):
        url = "http://10.0.0.5:5004/" + "x" * 200  # long enough for the 2-byte length form
        pkt = d.discover_reply(0x75C37D3C, 4, url, url + "/lineup.json")
        ptype, tags = d.unpack(pkt)
        self.assertEqual(ptype, d.TYPE_DISCOVER_RPY)
        t = dict(tags)
        self.assertEqual(struct.unpack(">I", t[d.TAG_DEVICE_ID])[0], 0x75C37D3C)
        self.assertEqual(t[d.TAG_TUNER_COUNT], b"\x04")
        self.assertEqual(t[d.TAG_BASE_URL].decode(), url)

    def test_bad_crc_rejected(self):
        pkt = bytearray(d.discover_reply(1, 4, "http://a", "http://a/l"))
        pkt[-1] ^= 0xFF
        self.assertIsNone(d.unpack(bytes(pkt)))

    def req(self, *tags):
        payload = b"".join(d._tlv(t, v) for t, v in tags)
        return d.unpack(d.pack(d.TYPE_DISCOVER_REQ, payload))[1]

    def test_request_matching(self):
        me = 0x75C37D3C
        u32 = lambda v: struct.pack(">I", v)
        self.assertTrue(d.wants_us(self.req((d.TAG_DEVICE_TYPE, u32(d.DEVICE_TYPE_TUNER))), me))
        self.assertTrue(d.wants_us(self.req((d.TAG_DEVICE_TYPE, u32(d.WILDCARD)),
                                            (d.TAG_DEVICE_ID, u32(me))), me))
        self.assertFalse(d.wants_us(self.req((d.TAG_DEVICE_TYPE, u32(5))), me))  # storage only
        self.assertFalse(d.wants_us(self.req((d.TAG_DEVICE_ID, u32(0x10000000))), me))
        self.assertTrue(d.wants_us(self.req((d.TAG_MULTI_TYPE, u32(5) + u32(1))), me))
        self.assertFalse(d.wants_us(self.req((d.TAG_MULTI_TYPE, u32(5) + u32(6))), me))


class FakeTablo:
    host = "127.0.0.1"

    def __init__(self):
        self.chans = [{"path": "/guide/channels/1", "channel": {"major": 2, "minor": 1, "call_sign": "A"}}]

    def server_info(self):
        return {"server_id": "SID_TEST", "name": "Test", "model": {"tuners": 4}}

    def channels(self):
        return list(self.chans)


class BridgeTest(unittest.TestCase):
    def test_default_device_id_is_valid_and_stable(self):
        a = Bridge(FakeTablo(), "http://127.0.0.1:5004")
        b = Bridge(FakeTablo(), "http://127.0.0.1:5004")
        self.assertTrue(d.valid_device_id(a.device_id_int))
        self.assertEqual(a.device_id, b.device_id)
        self.assertIn(f"uuid:{a.uuid}", a.device_xml().decode())

    def test_scan_picks_up_new_channels(self):
        t = FakeTablo()
        b = Bridge(t, "http://127.0.0.1:5004")
        self.assertEqual([c["GuideNumber"] for c in b.lineup()], ["2.1"])
        t.chans.append({"path": "/guide/channels/2", "channel": {"major": 4, "minor": 1, "call_sign": "B"}})
        self.assertEqual(len(b.lineup()), 1)  # cached until a scan or the 30-minute refresh
        b.start_scan()
        for _ in range(50):
            if not b.lineup_status()["ScanInProgress"]:
                break
            time.sleep(0.05)
        self.assertEqual(b.lineup_status()["ScanInProgress"], 0)
        self.assertEqual([c["GuideNumber"] for c in b.lineup()], ["2.1", "4.1"])
        self.assertTrue(b._guide_wake.is_set())  # guide rebuild requested


class ResponderTest(unittest.TestCase):
    def test_udp_reply(self):
        bridge = Bridge(FakeTablo(), "http://127.0.0.1:5004")
        r = d.HDHomeRunResponder(bridge, port=0)
        self.assertTrue(r.start())
        port = r.sock.getsockname()[1]
        c = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        c.settimeout(2)
        c.sendto(d.pack(d.TYPE_DISCOVER_REQ, d._tlv(d.TAG_DEVICE_TYPE, struct.pack(">I", 1))),
                 ("127.0.0.1", port))
        data = c.recvfrom(2048)[0]
        c.close()
        r.sock.close()
        ptype, tags = d.unpack(data)
        self.assertEqual(ptype, d.TYPE_DISCOVER_RPY)
        self.assertEqual(dict(tags)[d.TAG_LINEUP_URL], b"http://127.0.0.1:5004/lineup.json")


if __name__ == "__main__":
    unittest.main()
