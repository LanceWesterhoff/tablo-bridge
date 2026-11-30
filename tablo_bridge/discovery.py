"""Network discovery so Plex can find the bridge without a manual address.

Two responders:
  * HDHomeRun discovery: UDP port 65001, SiliconDust's TLV packet format
    (the protocol HDHomeRun apps use to find tuners).
  * SSDP/UPnP: UDP 239.255.255.250:1900, answering M-SEARCH and announcing
    with NOTIFY, pointing at /device.xml.
"""

import logging
import socket
import struct
import threading
import time
import zlib

log = logging.getLogger(__name__)

# -- HDHomeRun device IDs ------------------------------------------------------
_LOOKUP = [0xA, 0x5, 0xF, 0x6, 0x7, 0xC, 0x1, 0xB, 0x9, 0x2, 0x8, 0xD, 0x4, 0x3, 0xE, 0x0]


def _checksum(device_id, nibbles=8):
    c = 0
    for i in range(nibbles):
        n = (device_id >> (28 - 4 * i)) & 0xF
        c ^= _LOOKUP[n] if i % 2 == 0 else n
    return c


def valid_device_id(device_id):
    return _checksum(device_id) == 0


def make_valid_device_id(device_id):
    """Keep the first 7 hex digits and set the last so the checksum passes."""
    base = device_id & 0xFFFFFFF0
    return base | _checksum(base, 7)


# -- HDHomeRun UDP discovery ---------------------------------------------------
HDHR_PORT = 65001
TYPE_DISCOVER_REQ = 0x0002
TYPE_DISCOVER_RPY = 0x0003
TAG_DEVICE_TYPE = 0x01
TAG_DEVICE_ID = 0x02
TAG_TUNER_COUNT = 0x10
TAG_LINEUP_URL = 0x27
TAG_BASE_URL = 0x2A
TAG_DEVICE_AUTH = 0x2B
TAG_MULTI_TYPE = 0x2D
DEVICE_TYPE_TUNER = 0x00000001
WILDCARD = 0xFFFFFFFF


def _tlv(tag, value):
    n = len(value)
    length = bytes([n]) if n <= 127 else bytes([(n & 0x7F) | 0x80, n >> 7])
    return bytes([tag]) + length + value


def pack(ptype, payload):
    head = struct.pack(">HH", ptype, len(payload)) + payload
    return head + struct.pack("<I", zlib.crc32(head) & 0xFFFFFFFF)


def unpack(data):
    """Return (type, [(tag, value), ...]) or None if the packet is malformed."""
    if len(data) < 8:
        return None
    ptype, plen = struct.unpack(">HH", data[:4])
    if len(data) != 4 + plen + 4:
        return None
    if struct.unpack("<I", data[-4:])[0] != zlib.crc32(data[:-4]) & 0xFFFFFFFF:
        return None
    tags, p, payload = [], 0, data[4:4 + plen]
    while p < len(payload):
        if p + 2 > len(payload):
            return None
        tag, n = payload[p], payload[p + 1]
        p += 2
        if n & 0x80:
            if p >= len(payload):
                return None
            n = (n & 0x7F) | (payload[p] << 7)
            p += 1
        if p + n > len(payload):
            return None
        tags.append((tag, payload[p:p + n]))
        p += n
    return ptype, tags


def discover_reply(device_id, tuner_count, base_url, lineup_url, auth="tablo"):
    payload = (_tlv(TAG_DEVICE_TYPE, struct.pack(">I", DEVICE_TYPE_TUNER))
               + _tlv(TAG_DEVICE_ID, struct.pack(">I", device_id))
               + _tlv(TAG_TUNER_COUNT, bytes([tuner_count]))
               + _tlv(TAG_BASE_URL, base_url.encode())
               + _tlv(TAG_LINEUP_URL, lineup_url.encode())
               + _tlv(TAG_DEVICE_AUTH, auth.encode()))
    return pack(TYPE_DISCOVER_RPY, payload)


def wants_us(tags, device_id):
    """Does a discover request match a tuner with this ID? Missing filters match."""
    for tag, value in tags:
        if tag == TAG_MULTI_TYPE and value and len(value) % 4 == 0:
            types = struct.unpack(f">{len(value) // 4}I", value)
            if not {DEVICE_TYPE_TUNER, WILDCARD} & set(types):
                return False
        if len(value) != 4:
            continue
        v = struct.unpack(">I", value)[0]
        if tag == TAG_DEVICE_TYPE and v not in (DEVICE_TYPE_TUNER, WILDCARD):
            return False
        if tag == TAG_DEVICE_ID and v not in (device_id, WILDCARD):
            return False
    return True


def _udp_socket(port, bind=""):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    if hasattr(socket, "SO_REUSEPORT"):
        try:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        except OSError:
            pass
    s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    s.bind((bind, port))
    return s


class HDHomeRunResponder:
    def __init__(self, bridge, port=HDHR_PORT):
        self.bridge, self.port = bridge, port

    def start(self):
        try:
            self.sock = _udp_socket(self.port)
        except OSError as e:
            log.warning("HDHomeRun discovery disabled: can't bind UDP %d (%s)", self.port, e)
            return False
        threading.Thread(target=self._run, daemon=True, name="hdhr-discovery").start()
        log.info("HDHomeRun discovery listening on UDP %d (device %08X)", self.port, self.bridge.device_id_int)
        return True

    def _run(self):
        while True:
            try:
                data, addr = self.sock.recvfrom(2048)
                pkt = unpack(data)
                if not pkt or pkt[0] != TYPE_DISCOVER_REQ or not wants_us(pkt[1], self.bridge.device_id_int):
                    continue
                b = self.bridge
                reply = discover_reply(b.device_id_int, b.tuner_count, b.advertise_url,
                                       f"{b.advertise_url}/lineup.json")
                self.sock.sendto(reply, addr)
                log.info("Answered HDHomeRun discovery from %s", addr[0])
            except OSError as e:
                log.warning("HDHomeRun discovery error: %s", e)
                time.sleep(1)


# -- SSDP ----------------------------------------------------------------------
SSDP_ADDR, SSDP_PORT = "239.255.255.250", 1900
SSDP_TYPES = ("upnp:rootdevice", "urn:schemas-upnp-org:device:MediaServer:1")


class SSDPResponder:
    def __init__(self, bridge, notify_interval=900):
        self.bridge = bridge
        self.notify_interval = notify_interval
        self.uuid = bridge.uuid  # same UDN as /device.xml
        self.location = f"{bridge.advertise_url}/device.xml"
        self.iface = bridge.advertise_url.split("//", 1)[1].rsplit(":", 1)[0]

    def start(self):
        try:
            s = _udp_socket(SSDP_PORT)
            mreq = socket.inet_aton(SSDP_ADDR) + socket.inet_aton(self.iface)
            s.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
            s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(self.iface))
            s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
            self.sock = s
        except OSError as e:
            log.warning("SSDP discovery disabled: can't use UDP %d (%s)", SSDP_PORT, e)
            return False
        threading.Thread(target=self._run, daemon=True, name="ssdp").start()
        threading.Thread(target=self._notify_loop, daemon=True, name="ssdp-notify").start()
        log.info("SSDP discovery listening on UDP %d (uuid %s)", SSDP_PORT, self.uuid)
        return True

    def _usn(self, st):
        return f"uuid:{self.uuid}" if st.startswith("uuid:") else f"uuid:{self.uuid}::{st}"

    def _response(self, st):
        return ("HTTP/1.1 200 OK\r\n"
                "CACHE-CONTROL: max-age=1800\r\n"
                "EXT:\r\n"
                f"LOCATION: {self.location}\r\n"
                "SERVER: Linux/1.0 UPnP/1.0 TabloPlexBridge/1.0\r\n"
                f"ST: {st}\r\n"
                f"USN: {self._usn(st)}\r\n"
                "\r\n").encode()

    def _notify(self, nt):
        return ("NOTIFY * HTTP/1.1\r\n"
                f"HOST: {SSDP_ADDR}:{SSDP_PORT}\r\n"
                "CACHE-CONTROL: max-age=1800\r\n"
                f"LOCATION: {self.location}\r\n"
                f"NT: {nt}\r\n"
                "NTS: ssdp:alive\r\n"
                "SERVER: Linux/1.0 UPnP/1.0 TabloPlexBridge/1.0\r\n"
                f"USN: {self._usn(nt)}\r\n"
                "\r\n").encode()

    def matching_types(self, st):
        ours = SSDP_TYPES + (f"uuid:{self.uuid}",)
        if st == "ssdp:all":
            return list(ours)
        return [st] if st in ours else []

    def _run(self):
        while True:
            try:
                data, addr = self.sock.recvfrom(4096)
                text = data.decode(errors="replace")
                if not text.startswith("M-SEARCH"):
                    continue
                headers = {}
                for line in text.split("\r\n")[1:]:
                    if ":" in line:
                        k, v = line.split(":", 1)
                        headers[k.strip().upper()] = v.strip()
                if headers.get("MAN", "").strip('"') != "ssdp:discover":
                    continue
                for st in self.matching_types(headers.get("ST", "")):
                    self.sock.sendto(self._response(st), addr)
            except OSError as e:
                log.warning("SSDP error: %s", e)
                time.sleep(1)

    def _notify_loop(self):
        while True:
            for nt in SSDP_TYPES + (f"uuid:{self.uuid}",):
                try:
                    self.sock.sendto(self._notify(nt), (SSDP_ADDR, SSDP_PORT))
                except OSError as e:
                    log.debug("SSDP notify failed: %s", e)
            time.sleep(self.notify_interval)
