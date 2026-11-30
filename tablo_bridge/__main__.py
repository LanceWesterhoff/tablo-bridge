import argparse
import logging
import os
import shutil
import sys

from .logos import LogoResolver
from .recordings import RecordingSync
from .server import Bridge, local_ip_towards, serve
from .tablo import Tablo


def main(argv=None):
    env = os.environ.get
    p = argparse.ArgumentParser(prog="tablo_bridge",
                                description="Expose a Tablo to Plex Live TV as an HDHomeRun tuner.")
    p.add_argument("--tablo", default=env("TABLO_HOST"), help="Tablo IP or hostname (env TABLO_HOST)")
    p.add_argument("--tablo-port", type=int, default=int(env("TABLO_PORT", 8885)))
    p.add_argument("--bind", default=env("BRIDGE_BIND", "0.0.0.0"))
    p.add_argument("--port", type=int, default=int(env("BRIDGE_PORT", 5004)))
    p.add_argument("--advertise-host", default=env("BRIDGE_ADVERTISE_HOST"),
                   help="Address Plex should use to reach this bridge (default: auto-detect)")
    p.add_argument("--guide-hours", type=float, default=float(env("GUIDE_REFRESH_HOURS", 6)),
                   help="How often to rebuild the XMLTV guide")
    p.add_argument("--xmltv-file", default=env("XMLTV_FILE"),
                   help="Also write the guide to this file")
    p.add_argument("--recordings-dir", default=env("RECORDINGS_DIR"),
                   help="Copy new Tablo recordings here for Plex (off if unset)")
    p.add_argument("--recordings-interval", type=float,
                   default=float(env("RECORDINGS_INTERVAL_MINUTES", 5)), help="Minutes between sync passes")
    p.add_argument("--recordings-max-deletes", type=int, default=int(env("RECORDINGS_MAX_DELETES", 5)),
                   help="Most deletes one sync pass may make (more means something is wrong)")
    p.add_argument("--no-delete-sync", action="store_true",
                   default=env("RECORDINGS_DELETE_SYNC", "true").lower() in ("0", "false", "no", "off"),
                   help="Copy only; never sync deletes in either direction")
    p.add_argument("--ffmpeg", default=env("FFMPEG", "ffmpeg"))
    p.add_argument("--device-id", default=env("DEVICE_ID"), help="8 hex digits (default: from Tablo ID)")
    p.add_argument("--no-discovery", action="store_true",
                   default=env("DISCOVERY", "true").lower() in ("0", "false", "no", "off"),
                   help="Don't answer HDHomeRun (UDP 65001) or SSDP (UDP 1900) discovery")
    p.add_argument("--no-logos", action="store_true",
                   default=env("LOGOS", "true").lower() in ("0", "false", "no", "off"),
                   help="Don't add channel logos to the guide")
    p.add_argument("--logos-file", default=env("LOGOS_FILE"),
                   help='JSON of logo overrides: {"7.1" or "WHDH": "https://...", "6.1": "none"}')
    p.add_argument("-v", "--verbose", action="store_true")
    a = p.parse_args(argv)

    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if not a.tablo:
        p.error("--tablo (or TABLO_HOST) is required")
    if not shutil.which(a.ffmpeg):
        p.error(f"ffmpeg not found ({a.ffmpeg}); install it or pass --ffmpeg")

    # Group-writable files by default, so Plex can delete the copies it's given.
    os.umask(int(env("UMASK", "002"), 8))

    tablo = Tablo(a.tablo, a.tablo_port)
    host = a.advertise_host or local_ip_towards(a.tablo)
    bridge = Bridge(tablo, f"http://{host}:{a.port}", guide_refresh_hours=a.guide_hours,
                    ffmpeg=a.ffmpeg, device_id=a.device_id, xmltv_file=a.xmltv_file,
                    logos=None if a.no_logos else LogoResolver(a.logos_file))
    if a.recordings_dir:
        bridge.recordings = RecordingSync(tablo, a.recordings_dir, ffmpeg=a.ffmpeg,
                                          interval_minutes=a.recordings_interval,
                                          max_deletes=a.recordings_max_deletes,
                                          delete_sync=not a.no_delete_sync)
        bridge.recordings.start()
    try:
        serve(bridge, a.bind, a.port, discover=not a.no_discovery)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
