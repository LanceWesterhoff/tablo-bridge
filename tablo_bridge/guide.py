"""Build an XMLTV guide from the Tablo's on-device guide data."""

import datetime as dt
import logging
import xml.etree.ElementTree as ET

log = logging.getLogger(__name__)


def guide_number(channel_obj):
    c = channel_obj["channel"]
    return f"{c['major']}.{c['minor']}"


def _parse_time(s):
    # Tablo uses e.g. "2026-11-26T14:30Z"
    s = s.replace("Z", "+00:00")
    return dt.datetime.fromisoformat(s)


def _xmltv_time(t):
    return t.astimezone(dt.timezone.utc).strftime("%Y%m%d%H%M%S +0000")


def _sub(parent, tag, text=None, **attrs):
    el = ET.SubElement(parent, tag, {k: str(v) for k, v in attrs.items() if v is not None})
    if text is not None:
        el.text = str(text)
    return el


def _image_id(info, *keys):
    for k in keys:
        img = (info or {}).get(k)
        if img and img.get("image_id"):
            return img["image_id"]
    return None


def fetch_guide(tablo):
    """Fetch channels, airings and their parent shows. Returns (channels, airings, shows)."""
    channels = tablo.channels()
    paths = tablo.airing_paths()
    log.info("Guide: %d channels, %d airings; fetching details", len(channels), len(paths))
    airings = tablo.batch(paths)
    parents = set()
    for a in airings.values():
        for key in ("series_path", "movie_path", "sport_path"):
            if a.get(key):
                parents.add(a[key])
    shows = tablo.batch(sorted(parents))
    log.info("Guide: fetched %d airings, %d shows", len(airings), len(shows))
    return channels, airings, shows


def build_xmltv(tablo, channels, airings, shows, logos=None):
    root = ET.Element("tv", {
        "generator-info-name": "tablo-plex-bridge",
        "source-info-name": "Tablo",
    })
    known = set()
    for ch in channels:
        c = ch["channel"]
        num = guide_number(ch)
        known.add(ch["path"])
        el = _sub(root, "channel", id=num)
        _sub(el, "display-name", f"{num} {c['call_sign']}")
        _sub(el, "display-name", num)
        _sub(el, "display-name", c["call_sign"])
        if c.get("network"):
            _sub(el, "display-name", c["network"])
        _sub(el, "lcn", num)
        icons = [tablo.image_url(lg["image_id"]) for lg in c.get("logos") or []
                 if isinstance(lg, dict) and lg.get("image_id")]
        if not icons and logos is not None:
            url = logos.url_for(c)
            icons = [url] if url else []
        for url in icons:
            _sub(el, "icon", src=url)

    chan_by_path = {ch["path"]: ch for ch in channels}
    progs = []
    for a in airings.values():
        det = a.get("airing_details") or {}
        cpath = det.get("channel_path")
        if cpath not in known or not det.get("datetime"):
            continue
        start = _parse_time(det["datetime"])
        stop = start + dt.timedelta(seconds=det.get("duration") or 0)
        progs.append((cpath, start, stop, a))
    progs.sort(key=lambda p: (guide_number(chan_by_path[p[0]]), p[1]))

    for cpath, start, stop, a in progs:
        det = a["airing_details"]
        qualifiers = a.get("qualifiers") or []
        p = _sub(root, "programme", start=_xmltv_time(start), stop=_xmltv_time(stop),
                 channel=guide_number(chan_by_path[cpath]))
        _sub(p, "title", det.get("show_title") or "Unknown", lang="en")

        desc = sub_title = date = None
        genres, cast, directors = [], [], []
        image = None
        episode = None
        kind = None

        if "episode" in a:
            ep = a["episode"] or {}
            show = (shows.get(a.get("series_path")) or {}).get("series") or {}
            sub_title = ep.get("title")
            desc = ep.get("description") or show.get("description")
            genres = show.get("genres") or []
            cast = show.get("cast") or []
            date = ep.get("orig_air_date")
            image = _image_id(show, "thumbnail_image", "cover_image", "background_image")
            if ep.get("season_number") or ep.get("number"):
                episode = (ep.get("season_number") or 0, ep.get("number") or 0)
            kind = "Series"
        elif "movie_airing" in a:
            show = (shows.get(a.get("movie_path")) or {}).get("movie") or {}
            desc = show.get("plot")
            genres = show.get("genres") or []
            cast = show.get("cast") or []
            directors = show.get("directors") or []
            year = (a.get("movie_airing") or {}).get("release_year") or show.get("release_year")
            date = str(year) if year else None
            image = _image_id(show, "cover_image", "thumbnail_image", "background_image")
            kind = "Movie"
        elif "event" in a:
            ev = a["event"] or {}
            show = (shows.get(a.get("sport_path")) or {}).get("sport") or {}
            sub_title = ev.get("title")
            desc = ev.get("description") or show.get("description")
            genres = show.get("genres") or []
            image = _image_id(show, "thumbnail_image", "cover_image", "background_image")
            kind = "Sports"
        if sub_title and sub_title != det.get("show_title"):
            _sub(p, "sub-title", sub_title, lang="en")
        if desc:
            _sub(p, "desc", desc, lang="en")
        if cast or directors:
            credits = _sub(p, "credits")
            for d in directors:
                _sub(credits, "director", d)
            for actor in cast:
                _sub(credits, "actor", actor)
        if date:
            _sub(p, "date", date.replace("-", ""))
        for g in ([kind] if kind else []) + [g for g in genres if g != kind]:
            _sub(p, "category", g, lang="en")
        if image:
            _sub(p, "icon", src=tablo.image_url(image))
        if episode:
            s, e = episode
            _sub(p, "episode-num", f"{max(s - 1, 0)}.{max(e - 1, 0)}.", system="xmltv_ns")
            _sub(p, "episode-num", f"S{s:02d}E{e:02d}", system="onscreen")
        if "new" in qualifiers or "premiere" in qualifiers:
            _sub(p, "new")
        elif "episode" in a:
            _sub(p, "previously-shown")
        if "live" in qualifiers:
            _sub(p, "live")
        if "cc" in qualifiers:
            _sub(p, "subtitles", type="teletext")

    ET.indent(root)
    return b'<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="utf-8")
