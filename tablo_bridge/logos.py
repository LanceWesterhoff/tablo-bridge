"""Channel logos for the XMLTV guide.

Legacy Tablos return no channel logos, so logos come from the open-source
tv-logo/tv-logos collection on GitHub, served through jsDelivr and pinned to one
commit so the files can't change or disappear. For each channel, in order:

  1. an override from LOGOS_FILE (JSON: {"7.1" or "WABC": "https://...", "7.1": "none"})
  2. the station's own logo in the collection, matched by call sign (e.g. WABC-DT -> abc-7-wabc-us.png)
  3. a network/subchannel logo, matched by call sign or network (e.g. MeTV, NBC)
"""

import json
import logging
import re
import urllib.request

log = logging.getLogger(__name__)

REPO_COMMIT = "d32e347bb7c4c640dceec23957802ad9182f58a6"
CDN = f"https://cdn.jsdelivr.net/gh/tv-logo/tv-logos@{REPO_COMMIT}"
# jsDelivr won't list a repo this large, so the station-logo listing comes from GitHub.
LISTING = f"https://api.github.com/repos/tv-logo/tv-logos/git/trees/{REPO_COMMIT}?recursive=1"
US = "/countries/united-states"
LOCAL = f"{US}/us-local"

# Call signs (digital subchannels) and Tablo network names -> logo file in US.
NETWORK_LOGOS = {
    "ABC": "abc-us.png",
    "BOUNCE": "bounce-us.png",
    "CBS": "cbs-logo-white-us.png",
    "CREATE": "create-us.png",
    "CW": "the-cw-us.png",
    "FOX": "fox-us.png",
    "ION": "ion-television-us.png",
    "METOONS": "me-tv-toons-us.png",
    "METV": "me-tv-us.png",
    "MNT": "my-network-tv-us.png",
    "MYNETWORKTV": "my-network-tv-us.png",
    "NBC": "nbc-us.png",
    "PBS": "pbs-us.png",
    "ROARTV": "roar-us.png",
    "TELE": "telemundo-us.png",
    "TELEMUNDO": "telemundo-us.png",
    "UNI": "univision-us.png",
    "UNIMAS": "unimas-us.png",
    "UNIVISION": "univision-us.png",
    "WORLD": "world-pbs-us.png",
}

_SUFFIX = re.compile(r"-(dt\d*|tv|hd|sd|cd|ld)$")


def call_sign_base(call_sign):
    """'WBZ-DT' -> 'wbz', 'WBTS-CD' -> 'wbts'."""
    return _SUFFIX.sub("", (call_sign or "").strip().lower())


def _key(s):
    return re.sub(r"[^A-Z0-9]", "", (s or "").upper())


class LogoResolver:
    def __init__(self, overrides_file=None, fetch_listing=True):
        self.overrides = {}
        if overrides_file:
            with open(overrides_file) as f:
                self.overrides = {str(k).upper(): v for k, v in json.load(f).items()}
            log.info("Loaded %d channel logo overrides from %s", len(self.overrides), overrides_file)
        self.local_files = None  # station logos, loaded lazily
        self._fetch_listing = fetch_listing

    def _load_local(self):
        if self.local_files is not None:
            return self.local_files
        self.local_files = []
        if not self._fetch_listing:
            return self.local_files
        try:
            req = urllib.request.Request(LISTING, headers={"User-Agent": "tablo-plex-bridge",
                                                           "Accept": "application/vnd.github+json"})
            with urllib.request.urlopen(req, timeout=20) as r:
                tree = json.load(r).get("tree", [])
            self.local_files = sorted("/" + t["path"] for t in tree
                                      if ("/" + t.get("path", "")).startswith(LOCAL + "/")
                                      and t["path"].endswith(".png"))
            log.info("Logo collection: %d station logos available", len(self.local_files))
        except (OSError, ValueError) as e:
            log.warning("Couldn't list station logos (%s); using network logos only", e)
        return self.local_files

    def station_logo(self, call_sign):
        base = call_sign_base(call_sign)
        if len(base) < 3 or not base[0] in "kw":  # US call signs start with K or W
            return None
        pat = re.compile(rf"-{re.escape(base)}(-(cd|ld|tv|dt))?-us\.png$")
        hits = [f for f in self._load_local() if pat.search(f)]
        return min(hits, key=len) if hits else None  # shortest: the plain station logo

    def url_for(self, channel):
        """Logo URL for a Tablo channel object's inner `channel` dict, or None."""
        num = f"{channel['major']}.{channel['minor']}"
        cs = channel.get("call_sign") or ""
        for k in (num, cs.upper()):
            if k in self.overrides:
                v = self.overrides[k]
                return None if not v or str(v).lower() == "none" else v
        station = self.station_logo(cs)
        if station:
            return CDN + station
        for k in (_key(cs), _key(channel.get("network"))):
            if k in NETWORK_LOGOS:
                return f"{CDN}{US}/{NETWORK_LOGOS[k]}"
        return None
