"""Active NWS alerts for the SafetyMonitor. Configured veto events make the monitor UNSAFE
while in effect over the site. By default Tornado and Dust Storm Warnings veto, and High
Wind Warnings are informational.

Three queries, all api.weather.gov (free, no key; NWS asks for a User-Agent; gzip, capped):

  * POINT  /alerts/active?point=<lat>,<lon>   every HAZARD_POINT_POLL_SEC (60 s). NWS's own
    answer to "what is in effect HERE": polygon warnings by their polygon, zone products by
    the zone that contains the point. A small, fast request: the veto's primary path.
  * AREA   /alerts/active?area=<states>       every HAZARD_AREA_POLL_SEC (120 s). Every alert
    of the states on the radar map (auto: the states whose box touches it), for the page's
    lists and the map overlay, AND an independent local test of the site: a polygon alert
    covers the site when its CAP polygon contains it (polygon ONLY: a polygon warning lists
    every county it merely touches, and Lubbock County is far larger than a storm), a zone
    alert when one of the site's own zones (/points: forecast zone, county, fire zone) is
    listed. The two sources are UNIONED for the veto (fail-safe: either one suffices).
  * CIVIL  /alerts/active?event=<CIVIL_EVENTS>  with every area poll: the civil emergency
    messages that local authorities send straight through IPAWS carry only SAME county
    codes and never appear in ?area=; kept when they touch the map (see CIVIL_EVENTS).

Three facts about the feed drive the design (all checked on the live API, 2026-09-24):

  * One VTEC event (office.phenomena.significance.ETN) is often split over several CAP
    messages at once, one per segment (58 of 328 keys in the national feed), each with its
    own zones and end time; the active feed already drops superseded messages. So an alert
    is tested per MESSAGE, and a key covers the site when any of its live messages does.
  * "Cancel" is not the only way an event ends: NWS also sends EXP (expired) segments as
    messageType Update and UPG ("has been replaced") segments as messageType Alert, the
    latter with ``expires`` in the past but ``ends`` in the future. The VTEC action decides.
  * Zone outlines come at full resolution (up to 12,000 vertices / 1.2 MB per zone). They
    are fetched once per zone and cached forever in HAZARD_CACHE_DIR: simplified (~100 m,
    below one map pixel) for zones near the map, bounding box only for far ones, so neither
    the SD card nor the Pi's RAM pays for a statewide Heat Advisory.

VETO LATCH. A veto is held until the alert's end (``ends``, else ``expires``), persisted to
HAZARD_LATCH_FILE (written only when the veto set changes) and restored at start-up. It is
released EARLY only when a fresh point query AND a fresh area query both succeed after the
alert's last sighting and neither lists it as covering the site (cancelled, expired, or its
updated polygon moved off the site). No end time => held 60 min from the last sighting. A
veto that cannot be confirmed gone does not hang on for ever: one that no fresh query has
listed at the site for 24 h (UNSEEN_RELEASE_SEC; a feed outage, a wrong clock, an end time
days away) is released whatever its end time, with a log line and a HAZARD-VETO event; a
warning that keeps being listed keeps vetoing to its end (a long-fuse High Wind Warning
runs about 2 days). Feed outage => held until its end or 24 h after its last sighting,
whichever is sooner. What is shown says so: "until <the warning's end>", and when the 24 h
come first, "held until <then> unless NWS lists it again" as well (the component's veto
entries carry both: alert_end_ts / alert_end_local and the hold, end_ts / end_local). A
wall-clock step moves each veto with it, once, the moment the poller sees it (see
_follow_clock): the 24 h keep the time they had left.
A warning issued for a LATER period (a High Wind
Warning "from 10 AM Friday") vetoes from its onset (minus a short lead), not from issuance:
"for the duration of the warning", and the observatory must not close the night before.

With no veto held the component is "unavailable" when both queries are stale, which does
NOT veto on its own (like the forecast and radar layers; the connectivity watchdog covers a
total loss of internet).
"""
from __future__ import annotations

import json
import logging
import math
import os
import re
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Dict, Iterator, List, Optional, Sequence, Tuple

from .isotime import iso_ts
from .netio import gunzip_capped, read_capped
from .textclean import clean_text

try:
    from zoneinfo import ZoneInfo
except Exception:                      # pragma: no cover - zoneinfo is stdlib on 3.9+
    ZoneInfo = None

log = logging.getLogger("ttu.safety.hazards")

BASE = "https://api.weather.gov"
SOURCE = "NWS api.weather.gov active alerts"
HTTP_TIMEOUT = 20                     # s per request
# ... and a whole reply must be in within this (wall clock): the socket timeout bounds each
# wait for a byte, so a server trickling a byte at a time would otherwise hold the poll
# thread (and with it the veto's point query) for as long as it likes.
HTTP_DEADLINE_SEC = 2 * HTTP_TIMEOUT

# Contract defaults (config.py owns the env parsing; these apply to a cfg without them).
DEFAULT_VETO_EVENTS = "Tornado Warning,Dust Storm Warning"
DEFAULT_POINT_POLL_SEC = 60
DEFAULT_AREA_POLL_SEC = 120
DEFAULT_STALE_AFTER_SEC = 600

# A veto with no end time in the alert is held this long after its last sighting.
NO_END_HOLD_SEC = 3600
# A held veto that no fresh query has listed at the site for this long is RELEASED, whatever
# its end time: an alert that cannot be confirmed gone (feeds down, a wrong clock, an end
# days away) must not hold the dome shut for ever. A warning that is still in effect is
# simply listed again by the next fresh query, which renews the bound: a long-fuse High
# Wind Warning (about 2 days) vetoes to its end as long as NWS keeps listing it.
UNSEEN_RELEASE_SEC = 24 * 3600
# The bound is kept as the veto's cap_ts (our clock), renewed by a sighting only once less
# than UNSEEN_RELEASE_SEC of it is left, to now + UNSEEN_RELEASE_SEC + CAP_RENEW_SEC. So it
# falls between 24 h and 25 h after the last sighting (never sooner), and the SD-card latch
# file is rewritten at most hourly while a long warning keeps being sighted.
CAP_RENEW_SEC = 3600
# A warning issued ahead of its onset vetoes from (onset - lead): time to park and close.
ONSET_LEAD_SEC = 900
# Zone-outline fetching per area poll: the POINT query is the veto's fast path and shares
# this thread, so a first-run backlog (hundreds of zones in a statewide event, ~0.4-2 s
# each) is spread over several polls instead of stalling it. Cached zones cost nothing.
ZONE_FETCH_BUDGET_SEC = 15.0
ZONE_FETCH_MAX = 40
ZONE_RETRY_SEC = 600                  # a failed zone fetch is retried after this (monotonic)
# A zone whose reply has no usable outline is asked for again after a day (wall clock, kept
# in the cache file): some zones really have none, but one odd reply must not cost a zone
# its outline for ever.
ZONE_NULL_TTL = 86400
# No polygon of a zone outline is wider or taller than this (degrees of longitude, of
# latitude; vlbaweather's bound): mainland Alaska, a whole state of some thirty zones,
# measures about 38 by 20. A larger polygon is a wrong reply, and would put its alerts
# over every site — it is not used (the zone then has no outline).
ZONE_MAX_SPAN_DEG = (40.0, 25.0)
POINTS_RETRY_SEC = 600                # /points failure retry
POINTS_REFRESH_SEC = 86400            # re-check the site's zones daily (write only on change)
NEAR_MARGIN_DEG = 0.5                 # zones within the map box + this keep their outline
SIMPLIFY_DEG = 0.001                  # ~100 m: below one pixel of the 1-degree map
AREA_DESC_MAX = 300
DESCRIPTION_MAX = 2000
INSTRUCTION_MAX = 1000
CLOCK_TOLERANCE_SEC = 60              # a result/stamp further "in the future" = clock stepped
# A change of (wall clock - monotonic clock) larger than this between two looks is a clock
# step: the same threshold as the daemon's own step detector (server.py's evaluator), which
# then calls clock_stepped — within EVAL_INTERVAL, so the poller handles a step itself the
# moment it sees one (_follow_clock), and clock_stepped finds nothing left to move.
CLOCK_JUMP_SEC = 30.0
# Every response body is capped (compressed and inflated): a zone outline is <= ~1.2 MB and
# the TX/NM/OK area answer 0.05-1.5 MB, so 16 MiB never cuts a real answer — and a runaway
# one cannot take the daemon that serves IsSafe out of memory.
MAX_BODY_BYTES = 16 * 1024 * 1024
# A FAILED latch write (read-only or full SD card) is retried at most this often, from the
# poll thread only, and logged when the error changes or every PERSIST_FAIL_LOG_SEC.
PERSIST_RETRY_SEC = 60
PERSIST_FAIL_LOG_SEC = 600
# A veto WITHOUT an end time is held NO_END_HOLD_SEC from its last sighting, so the latch
# file carries that sighting — rewritten at most once per this while it is re-sighted.
NO_END_SEEN_QUANTUM_SEC = 600

# Civil emergency messages. NWS relays some (with UGC zones: they come with the area query),
# but those that local authorities send straight through IPAWS carry NO zones and NO UGC,
# only SAME county codes, and api.weather.gov's ?area= filter never returns them (checked
# 2026-09-24: Ruidoso NM's three Local Area Emergencies and a Los Angeles Civil Emergency
# Message were absent from ?area=NM / ?area=CA). A small national query of these types
# (usually empty: ~200 bytes) on the area cadence brings them in; those touching the map
# (polygon) or naming a county of the map's states (SAME) are kept.
CIVIL_EVENTS = ("Civil Emergency Message", "Evacuation Immediate", "Shelter In Place Warning",
                "Local Area Emergency", "Civil Danger Warning", "Law Enforcement Warning",
                "Hazardous Materials Warning", "Fire Warning", "Nuclear Power Plant Warning",
                "Radiological Hazard Warning", "Earthquake Warning", "911 Telephone Outage")
_CIVIL_LC = frozenset(e.lower() for e in CIVIL_EVENTS)
# SAME location code PSSCCC: SS = state FIPS -> USPS code; the county zone is <ST>C<CCC>
# (048303 = TXC303, Lubbock County).
FIPS_STATES = {
    "01": "AL", "02": "AK", "04": "AZ", "05": "AR", "06": "CA", "08": "CO", "09": "CT",
    "10": "DE", "11": "DC", "12": "FL", "13": "GA", "15": "HI", "16": "ID", "17": "IL",
    "18": "IN", "19": "IA", "20": "KS", "21": "KY", "22": "LA", "23": "ME", "24": "MD",
    "25": "MA", "26": "MI", "27": "MN", "28": "MS", "29": "MO", "30": "MT", "31": "NE",
    "32": "NV", "33": "NH", "34": "NJ", "35": "NM", "36": "NY", "37": "NC", "38": "ND",
    "39": "OH", "40": "OK", "41": "OR", "42": "PA", "44": "RI", "45": "SC", "46": "SD",
    "47": "TN", "48": "TX", "49": "UT", "50": "VT", "51": "VA", "53": "WA", "54": "WV",
    "55": "WI", "56": "WY", "60": "AS", "66": "GU", "69": "MP", "72": "PR", "78": "VI",
}
# Only these reach the API: Actual alerts and their updates (a Cancel means over, and is
# dropped here anyway) — fewer bytes on every poll.
_QUERY_FILTER = "status=actual&message_type=alert,update"


# ---- config access (the config builder owns the names; defaults per the contract) ------
def _cfg(cfg, name, default):
    v = getattr(cfg, name, None)
    return default if v is None else v


def veto_event_names(cfg) -> List[str]:
    """The configured veto events (HAZARD_VETO_EVENTS: a comma list or a sequence), with
    whitespace normalised and duplicates dropped; matching is case-insensitive."""
    raw = _cfg(cfg, "HAZARD_VETO_EVENTS", DEFAULT_VETO_EVENTS)
    if isinstance(raw, str):
        items = raw.split(",")
    elif isinstance(raw, (set, frozenset)):
        items = sorted(raw)
    else:
        items = list(raw)
    out, seen = [], set()
    for it in items:
        name = " ".join(str(it).split())
        if name and name.lower() not in seen:
            seen.add(name.lower())
            out.append(name)
    return out


def _norm_event(name) -> str:
    return " ".join(str(name or "").split()).lower()


def _veto_set(cfg) -> frozenset:
    return frozenset(n.lower() for n in veto_event_names(cfg))


def _enabled(cfg) -> bool:
    v = getattr(cfg, "HAZARDS_ENABLED", True)
    if isinstance(v, str):
        return v.strip().lower() not in ("0", "false", "no", "")
    return bool(v)


# ---- small helpers ----------------------------------------------------------------------
def _clock_offset() -> float:
    """The system's wall clock minus its monotonic clock. Constant while the wall clock
    runs normally (NTP slews both alike); it changes by the size of a step when the wall
    clock is stepped. Read from the system itself, not from the ``now`` a caller passes:
    a caller's ``now`` is a wall-clock reading, and that is exactly what jumps."""
    return time.time() - time.monotonic()


def _in_frame(now: float, frame: Optional[float]) -> float:
    """``now``, a wall-clock reading taken while the clock frame was ``frame``
    (_clock_offset), read in the clock's current frame: moved by a step that came in
    between. A fetch takes up to tens of seconds, and chrony's step at boot comes when the
    network does — with the first answers; applied with the time read before the step, a
    veto they armed was stamped in the old frame, and moved by nothing."""
    if frame is None:
        return now
    moved = _clock_offset() - frame
    return now + moved if abs(moved) > CLOCK_JUMP_SEC else now


def _finite(x) -> Optional[float]:
    if isinstance(x, bool) or not isinstance(x, (int, float)):
        return None
    return float(x) if math.isfinite(x) else None


def _parse_ts(s) -> Optional[float]:
    """ISO-8601 (as the API writes it) -> epoch seconds, None when absent or malformed.
    safety.isotime reads the same text alike on every Python (datetime.fromisoformat
    reads more forms, and some of them differently, on 3.11+ than on 3.9); a text without
    an offset is UTC."""
    return _finite(iso_ts(s))


def _text(v, sep: str = " ") -> str:
    """A string from the feed, scrubbed (safety.textclean): a JSON escape such as \\ud83d
    becomes a lone surrogate in Python, which no UTF-8 writer accepts — one such headline
    would stop every status-page write and fail /setup. Non-strings read as "". ``sep``:
    what a word-separating control character becomes (clean_text) — "" for a single token
    (a time, a status, a VTEC string), which a blank inside would break."""
    return clean_text(v, sep) if isinstance(v, str) else ""


def _token(v) -> str:
    """A single-token field of the feed (status, messageType, a time): see _text."""
    return _text(v, "")


def _text_or_none(v, sep: str = " ") -> Optional[str]:
    t = _text(v, sep)
    return t if t.strip() else None


def _clip(s: Optional[str], n: int) -> Optional[str]:
    if s is None or len(s) <= n:
        return s
    return s[:n - 1].rstrip() + "…"


def _coord(v: float) -> str:
    """The API accepts at most 4 decimals in ?point= (more redirects)."""
    s = "%.4f" % float(v)
    return s.rstrip("0").rstrip(".")


_tz_cache: Dict[str, object] = {}
_tz_warned = False


def _zone_info(tzname):
    global _tz_warned
    if tzname in _tz_cache:
        return _tz_cache[tzname]
    tz = None
    if ZoneInfo is not None:
        try:
            tz = ZoneInfo(tzname)
        except Exception:
            if not _tz_warned:
                _tz_warned = True
                log.warning("TTU_SAFETY_LOCAL_TZ=%r is not a valid timezone — alert times "
                            "shown in UTC", tzname)
    _tz_cache[tzname] = tz
    return tz


def fmt_local(ts, tzname, now=None) -> Optional[str]:
    """'18:45 CDT' today, 'Fri 08:00 CDT' on another day (local to the site)."""
    ts = _finite(ts)
    if ts is None:
        return None
    tz = _zone_info(tzname) or timezone.utc
    try:
        loc = datetime.fromtimestamp(ts, timezone.utc).astimezone(tz)
        ref = datetime.fromtimestamp(time.time() if now is None else now,
                                     timezone.utc).astimezone(tz)
    except (OverflowError, OSError, ValueError):
        return None
    label = loc.strftime("%Z") or "UTC"
    if loc.date() == ref.date():
        return loc.strftime("%H:%M ") + label
    return loc.strftime("%a %H:%M ") + label


# ---- geometry (pure Python; GeoJSON order is lon, lat; boxes lonmin, latmin, lonmax, latmax)
Box = Tuple[float, float, float, float]


def iter_polygons(geometry) -> Iterator[list]:
    """Each polygon of a GeoJSON geometry as a list of rings (outer first): Polygon,
    MultiPolygon and GeometryCollection (zone outlines use all three); others yield nothing."""
    if not isinstance(geometry, dict):
        return
    t = geometry.get("type")
    if t == "Polygon":
        rings = geometry.get("coordinates") or []
        if rings and rings[0]:
            yield rings
    elif t == "MultiPolygon":
        for rings in geometry.get("coordinates") or []:
            if rings and rings[0]:
                yield rings
    elif t == "GeometryCollection":
        for g in geometry.get("geometries") or []:
            for rings in iter_polygons(g):
                yield rings


def point_in_ring(lon: float, lat: float, ring) -> bool:
    """Ray casting (even-odd). A point exactly on an edge counts as inside (fail-safe for
    a site on a polygon's border)."""
    n = len(ring)
    if n < 3:
        return False
    inside = False
    j = n - 1
    for i in range(n):
        xi, yi = ring[i][0], ring[i][1]
        xj, yj = ring[j][0], ring[j][1]
        if (min(xi, xj) - 1e-12 <= lon <= max(xi, xj) + 1e-12
                and min(yi, yj) - 1e-12 <= lat <= max(yi, yj) + 1e-12):
            if abs((xj - xi) * (lat - yi) - (yj - yi) * (lon - xi)) < 1e-12:
                return True
        if (yi > lat) != (yj > lat):
            if lon < (xj - xi) * (lat - yi) / (yj - yi) + xi:
                inside = not inside
        j = i
    return inside


def point_in_polygon(lon: float, lat: float, rings) -> bool:
    """Inside the outer ring and outside every hole."""
    if not rings or not point_in_ring(lon, lat, rings[0]):
        return False
    return not any(point_in_ring(lon, lat, hole) for hole in rings[1:])


def point_in_geometry(lon: float, lat: float, geometry) -> bool:
    return any(point_in_polygon(lon, lat, rings) for rings in iter_polygons(geometry))


def _position_ok(p) -> bool:
    """A GeoJSON position: a list that starts with two finite numbers (lon, lat). Numbers
    sent as strings, nulls, NaN and a ring nested one level too deep are not positions."""
    return (isinstance(p, (list, tuple)) and len(p) >= 2
            and _finite(p[0]) is not None and _finite(p[1]) is not None)


def ring_ok(ring) -> bool:
    """A ring the point test can work with: a closed GeoJSON ring has at least 4 positions
    (a triangle and its first point again), each two finite numbers."""
    return (isinstance(ring, (list, tuple)) and len(ring) >= 4
            and all(_position_ok(p) for p in ring))


_NOT_AREAS = ("Point", "MultiPoint", "LineString", "MultiLineString")
_GEOMETRY_DEPTH_MAX = 8                 # nested GeometryCollections (never seen beyond 1)


def _rings_ok(rings) -> bool:
    return (isinstance(rings, (list, tuple)) and len(rings) >= 1
            and all(ring_ok(r) for r in rings))


def _all_polygons(geometry, depth=0) -> Optional[list]:
    """Every polygon of a geometry, or None when any member cannot be read as one: unlike
    iter_polygons, which passes over such a member, this tells it apart (a MultiPolygon
    with one member "x", a collection holding a string, a ring of strings). A point or a
    line in a collection is no area and is passed over, as in iter_polygons."""
    if not isinstance(geometry, dict) or depth > _GEOMETRY_DEPTH_MAX:
        return None
    t = geometry.get("type")
    if t == "Polygon":
        rings = geometry.get("coordinates")
        return [rings] if _rings_ok(rings) else None
    if t == "MultiPolygon":
        polys = geometry.get("coordinates")
        if not isinstance(polys, (list, tuple)) or not all(_rings_ok(p) for p in polys):
            return None
        return list(polys)
    if t == "GeometryCollection":
        members = geometry.get("geometries")
        if not isinstance(members, (list, tuple)):
            return None
        out: list = []
        for g in members:
            if isinstance(g, dict) and g.get("type") in _NOT_AREAS:
                continue
            sub = _all_polygons(g, depth + 1)
            if sub is None:
                return None
            out.extend(sub)
        return out
    return []


def geometry_ok(geometry) -> bool:
    """Whether a geometry holds at least one polygon, every member of it reads as a polygon
    and every ring (the holes too) is ring_ok. One bad ring or member spoils the whole
    geometry: a shape of which a part cannot be read answers neither "inside" nor "outside"
    reliably. Never raises (ported from vlbaweather's weather/geo.py)."""
    try:
        polys = _all_polygons(geometry)
    except RecursionError:
        return False
    return bool(polys)


def ring_bbox(ring) -> Optional[Box]:
    """Box of a ring; None for an empty ring and for one that holds anything but positions
    of finite numbers (never raises: a box of strings would only fail later, in a
    comparison far from here)."""
    if not ring or not isinstance(ring, (list, tuple)) or not all(_position_ok(p) for p in ring):
        return None
    xs = [p[0] for p in ring]
    ys = [p[1] for p in ring]
    return (min(xs), min(ys), max(xs), max(ys))


def geometry_bbox(geometry) -> Optional[Box]:
    box = None
    for rings in iter_polygons(geometry):
        b = ring_bbox(rings[0])
        if b is not None:
            box = b if box is None else (min(box[0], b[0]), min(box[1], b[1]),
                                         max(box[2], b[2]), max(box[3], b[3]))
    return box


def bbox_intersects(a: Optional[Sequence[float]], b: Optional[Sequence[float]]) -> bool:
    if a is None or b is None:
        return False
    return not (a[2] < b[0] or b[2] < a[0] or a[3] < b[1] or b[3] < a[1])


def touches_box(geometry, box: Box) -> bool:
    """Any member polygon's box intersects ``box`` (per polygon, not the merged box: a watch
    made of distant zones must not count as 'on the map' because its overall box does)."""
    return any(bbox_intersects(ring_bbox(rings[0]), box) for rings in iter_polygons(geometry))


def merge_geometries(geoms) -> Optional[dict]:
    """Several geometries -> one MultiPolygon (no dissolve; fine for fills and point tests).
    Rings are shared by reference: cached zone outlines are never mutated."""
    polys = [rings for g in geoms for rings in iter_polygons(g)]
    if not polys:
        return None
    return {"type": "MultiPolygon", "coordinates": polys}


def _polygon_geometry(g) -> Optional[dict]:
    """Keep a geometry only if it has polygons that the point test can read (geometry_ok):
    a Point or an empty collection is no shape, and neither is a polygon with coordinates
    that are not finite numbers (strings, nulls, a ring nested too deep) or a ring of fewer
    than 4 positions. The alert is then placed by its zones, never dropped. Never raises."""
    try:
        if isinstance(g, dict) and geometry_ok(g) and geometry_bbox(g) is not None:
            return g
    except Exception as e:  # noqa: BLE001 — an unreadable shape is no shape
        log.warning("unreadable geometry (%s): treated as none", type(e).__name__)
    return None


def _has_shape(g) -> bool:
    """Whether a raw geometry claims to be an area (so that dropping it is worth a log line)."""
    return isinstance(g, dict) and g.get("type") in ("Polygon", "MultiPolygon",
                                                     "GeometryCollection")


_warned_once: set = set()
_WARNED_ONCE_MAX = 200


def _warn_once(key, msg, *args):
    """Log a warning about one feed item once (polls run every minute), at most
    _WARNED_ONCE_MAX distinct items per run."""
    if key in _warned_once or len(_warned_once) >= _WARNED_ONCE_MAX:
        return
    _warned_once.add(key)
    log.warning(msg, *args)


def _simplify_ring(ring, tol: float) -> list:
    """Radial-distance thinning, then Douglas-Peucker (iterative: a 12,000-vertex zone
    must not hit the recursion limit). Coordinates rounded to 5 decimals (~1 m)."""
    pts = [(float(p[0]), float(p[1])) for p in ring]
    if len(pts) <= 4:
        return [[round(x, 5), round(y, 5)] for x, y in pts]
    thin = [pts[0]]
    for p in pts[1:-1]:
        if abs(p[0] - thin[-1][0]) > tol or abs(p[1] - thin[-1][1]) > tol:
            thin.append(p)
    thin.append(pts[-1])
    n = len(thin)
    keep = [False] * n
    keep[0] = keep[-1] = True
    stack = [(0, n - 1)]
    while stack:
        a, b = stack.pop()
        if b <= a + 1:
            continue
        ax, ay = thin[a]
        bx, by = thin[b]
        dx, dy = bx - ax, by - ay
        norm = math.hypot(dx, dy)
        best, idx = -1.0, -1
        for i in range(a + 1, b):
            px, py = thin[i]
            if norm == 0.0:
                d = math.hypot(px - ax, py - ay)
            else:
                d = abs(dy * px - dx * py + bx * ay - by * ax) / norm
            if d > best:
                best, idx = d, i
        if best > tol:
            keep[idx] = True
            stack.append((a, idx))
            stack.append((idx, b))
    out = [[round(x, 5), round(y, 5)] for (x, y), k in zip(thin, keep) if k]
    return out


def simplify_geometry(geometry, tol: float = SIMPLIFY_DEG) -> Optional[dict]:
    """Polygon/MultiPolygon/GeometryCollection -> simplified MultiPolygon. Holes and islands
    that collapse below a triangle are dropped; an outer ring that would collapse is kept
    unsimplified (a zone must never vanish from the map)."""
    polys = []
    for rings in iter_polygons(geometry):
        outer = _simplify_ring(rings[0], tol)
        if len(outer) < 4:
            outer = [[round(float(p[0]), 5), round(float(p[1]), 5)] for p in rings[0]]
        holes = [h for h in (_simplify_ring(r, tol) for r in rings[1:]) if len(h) >= 4]
        polys.append([outer] + holes)
    if not polys:
        return None
    return {"type": "MultiPolygon", "coordinates": polys}


def map_box(cfg) -> Box:
    """The radar thumbnail's extent (radar._region): RADAR_THUMB_HALF_DEG around the site."""
    lat0, lon0 = cfg.GEOCODE
    h = float(_cfg(cfg, "RADAR_THUMB_HALF_DEG", 1.0))
    return (lon0 - h, lat0 - h, lon0 + h, lat0 + h)


def _grow(box: Box, m: float) -> Box:
    return (box[0] - m, box[1] - m, box[2] + m, box[3] + m)


# ---- US states (for HAZARD_AREA_STATES=auto) ----------------------------------------------
# Bounding boxes (lonmin, latmin, lonmax, latmax) of the 50 states, DC and the territories,
# ported from the owner's weather/states.py: U.S. Census Bureau 2024 TIGER/Line "States and
# Equivalent Entities" (tl_2024_us_state.zip), every vertex's min/max rounded outward to
# 0.01 deg. Keys are USPS codes, which are also the api.weather.gov area codes. A box
# over-includes near borders; that only adds alerts to the download (each alert is placed
# by its own geometry). Marine areas are left out: marine-only products are not shown.
STATE_BOXES: Dict[str, Tuple[Box, ...]] = {
    "AK": ((-179.24, 51.17, -129.97, 71.44), (172.34, 51.29, 179.86, 53.07)),
    "AL": ((-88.48, 30.14, -84.88, 35.01),), "AR": ((-94.62, 33.00, -89.64, 36.50),),
    "AS": ((-171.15, -14.61, -168.10, -10.99),), "AZ": ((-114.82, 31.33, -109.04, 37.01),),
    "CA": ((-124.49, 32.52, -114.13, 42.01),), "CO": ((-109.07, 36.99, -102.04, 41.01),),
    "CT": ((-73.73, 40.95, -71.78, 42.06),), "DC": ((-77.12, 38.79, -76.90, 39.00),),
    "DE": ((-75.79, 38.45, -74.98, 39.84),), "FL": ((-87.64, 24.39, -79.97, 31.01),),
    "GA": ((-85.61, 30.35, -80.78, 35.01),), "GU": ((144.56, 13.18, 145.01, 13.71),),
    "HI": ((-178.45, 18.86, -154.75, 28.52),), "IA": ((-96.64, 40.37, -90.14, 43.51),),
    "ID": ((-117.25, 41.98, -111.04, 49.01),), "IL": ((-91.52, 36.97, -87.01, 42.51),),
    "IN": ((-88.10, 37.77, -84.78, 41.77),), "KS": ((-102.06, 36.99, -94.58, 40.01),),
    "KY": ((-89.58, 36.49, -81.96, 39.15),), "LA": ((-94.05, 28.85, -88.75, 33.02),),
    "MA": ((-73.51, 41.18, -69.85, 42.89),), "MD": ((-79.49, 37.88, -74.98, 39.73),),
    "ME": ((-71.09, 42.91, -66.88, 47.46),), "MI": ((-90.42, 41.69, -82.12, 48.31),),
    "MN": ((-97.24, 43.49, -89.48, 49.39),), "MO": ((-95.78, 35.99, -89.09, 40.62),),
    "MP": ((144.81, 14.03, 146.16, 20.62),), "MS": ((-91.66, 30.13, -88.09, 35.00),),
    "MT": ((-116.05, 44.35, -104.03, 49.01),), "NC": ((-84.33, 33.75, -75.40, 36.59),),
    "ND": ((-104.05, 45.93, -96.55, 49.01),), "NE": ((-104.06, 39.99, -95.30, 43.01),),
    "NH": ((-72.56, 42.69, -70.57, 45.31),), "NJ": ((-75.57, 38.78, -73.88, 41.36),),
    "NM": ((-109.06, 31.33, -103.00, 37.01),), "NV": ((-120.01, 35.00, -114.03, 42.01),),
    "NY": ((-79.77, 40.47, -71.77, 45.02),), "OH": ((-84.83, 38.40, -80.51, 42.33),),
    "OK": ((-103.01, 33.61, -94.43, 37.01),), "OR": ((-124.71, 41.99, -116.46, 46.30),),
    "PA": ((-80.52, 39.71, -74.68, 42.52),), "PR": ((-68.00, 17.83, -65.16, 18.57),),
    "RI": ((-71.91, 41.09, -71.08, 42.02),), "SC": ((-83.36, 31.99, -78.49, 35.22),),
    "SD": ((-104.06, 42.47, -96.43, 45.95),), "TN": ((-90.32, 34.98, -81.64, 36.68),),
    "TX": ((-106.65, 25.83, -93.50, 36.51),), "UT": ((-114.06, 36.99, -109.04, 42.01),),
    "VA": ((-83.68, 36.54, -75.16, 39.47),), "VI": ((-65.16, 17.62, -64.51, 18.47),),
    "VT": ((-73.44, 42.72, -71.46, 45.02),), "WA": ((-124.85, 45.54, -116.91, 49.01),),
    "WI": ((-92.89, 42.49, -86.24, 47.31),), "WV": ((-82.65, 37.20, -77.71, 40.64),),
    "WY": ((-111.06, 40.99, -104.05, 45.01),),
}
# The map box grows by this before the state test: the 1-degree thumbnail around TTU
# stops 0.04 deg short of New Mexico, whose zone outlines still reach the map's edge area.
AREA_MARGIN_DEG = 0.5
_area_warned: set = set()


def states_touching(box: Sequence[float]) -> List[str]:
    return sorted(code for code, boxes in STATE_BOXES.items()
                  if any(bbox_intersects(box, b) for b in boxes))


def _warn_area_once(key, msg, *args):
    if key not in _area_warned:
        _area_warned.add(key)
        log.warning(msg, *args)


def area_codes(cfg) -> List[str]:
    """HAZARD_AREA_STATES: 'auto' = the states whose box touches the map (+ margin), else
    an explicit comma list of state/territory codes.

    An explicit list is checked against STATE_BOXES: api.weather.gov rejects the WHOLE
    query (HTTP 400) for one unknown code, so a typo ('NW' for 'NM') would silently cost
    the map, the nearby list, the local site test and every early release. Unknown codes
    are dropped (loudly); nothing valid left -> 'auto'. A list naming none of the site's
    candidate states (by bounding box: TTU is inside TX's and OK's) gets them added:
    without the site's state the local test of the site could never succeed."""
    raw = _cfg(cfg, "HAZARD_AREA_STATES", "auto")
    items = raw.split(",") if isinstance(raw, str) else list(raw)
    items = [str(x).strip().upper() for x in items if str(x).strip()]
    auto = states_touching(_grow(map_box(cfg), AREA_MARGIN_DEG))
    if not items or items == ["AUTO"]:
        return auto
    good = [c for c in items if c in STATE_BOXES]
    bad = tuple(c for c in items if c not in STATE_BOXES)
    if bad:
        _warn_area_once(("bad",) + bad, "HAZARD_AREA_STATES: ignoring unknown code(s) %s "
                        "(api.weather.gov would reject the whole area query)", ", ".join(bad))
    if not good:
        _warn_area_once(("auto",) + bad, "HAZARD_AREA_STATES has no valid code — using "
                        "'auto' (%s)", ",".join(auto))
        return auto
    lat, lon = cfg.GEOCODE
    site_states = states_touching((lon, lat, lon, lat))
    missing = [] if any(c in good for c in site_states) else site_states
    if missing:
        _warn_area_once(("site",) + tuple(missing), "HAZARD_AREA_STATES: adding the site's "
                        "own state(s) %s (the local site test needs them)", ", ".join(missing))
    return sorted(set(good) | set(missing))


# ---- colours and classification (ported from the owner's weather/alerts.py) -------------
# Official NWS "Watch, Warning, Advisory Display" colours (weather.gov/help-map, checked row
# by row against the chart on 2026-09-23). Keys are the exact event strings; lookups are
# case-insensitive. The owner's rule is that HAZARDS ARE NEVER DRAWN GREEN (green reads as
# "good" and blends into the 15-35 dBZ radar greens): the chart's green rows are replaced in
# FLOOD_COLORS / NOT_GREEN below, and a test pins that no colour in the table is green.
NWS_COLORS: Dict[str, str] = {
    "Tsunami Warning": "#FD6347", "Tornado Warning": "#FF0000",
    "Extreme Wind Warning": "#FF8C00", "Severe Thunderstorm Warning": "#FFA500",
    "Flash Flood Warning": "#8B0000", "Flash Flood Statement": "#8B0000",
    "Severe Weather Statement": "#00FFFF", "Shelter In Place Warning": "#FA8072",
    "Evacuation Immediate": "#7FFF00", "Civil Danger Warning": "#FFB6C1",
    "Nuclear Power Plant Warning": "#4B0082", "Radiological Hazard Warning": "#4B0082",
    "Hazardous Materials Warning": "#4B0082", "Fire Warning": "#A0522D",
    "Civil Emergency Message": "#FFB6C1", "Law Enforcement Warning": "#C0C0C0",
    "Storm Surge Warning": "#B524F7", "Hurricane Force Wind Warning": "#CD5C5C",
    "Hurricane Warning": "#DC143C", "Typhoon Warning": "#DC143C",
    "Special Marine Warning": "#FFA500", "Blizzard Warning": "#FF4500",
    "Snow Squall Warning": "#C71585", "Ice Storm Warning": "#8B008B",
    "Heavy Freezing Spray Warning": "#00BFFF", "Winter Storm Warning": "#FF69B4",
    "Lake Effect Snow Warning": "#008B8B", "Dust Storm Warning": "#FFE4C4",
    "Blowing Dust Warning": "#FFE4C4", "High Wind Warning": "#DAA520",
    "Tropical Storm Warning": "#B22222", "Storm Warning": "#9400D3",
    "Gale Warning": "#DDA0DD", "Hazardous Seas Warning": "#D8BFD8",
    "Avalanche Warning": "#1E90FF", "Earthquake Warning": "#8B4513",
    "Volcano Warning": "#2F4F4F", "Ashfall Warning": "#A9A9A9",
    "Flood Warning": "#00FF00", "Flood Statement": "#00FF00",
    "Coastal Flood Warning": "#228B22", "Lakeshore Flood Warning": "#228B22",
    "High Surf Warning": "#228B22", "Extreme Heat Warning": "#C71585",
    "Excessive Heat Warning": "#C71585", "Extreme Cold Warning": "#0000FF",
    "Wind Chill Warning": "#B0C4DE", "Hard Freeze Warning": "#9400D3",
    "Freeze Warning": "#483D8B", "Red Flag Warning": "#FF1493",
    "Tornado Watch": "#FFFF00", "Severe Thunderstorm Watch": "#DB7093",
    "Flood Watch": "#2E8B57", "Flash Flood Watch": "#2E8B57",
    "Coastal Flood Watch": "#66CDAA", "Lakeshore Flood Watch": "#66CDAA",
    "Tsunami Watch": "#FF00FF", "Hurricane Watch": "#FF00FF",
    "Hurricane Force Wind Watch": "#9932CC", "Typhoon Watch": "#FF00FF",
    "Tropical Storm Watch": "#F08080", "Storm Watch": "#FFE4B5",
    "Storm Surge Watch": "#DB7FF7", "Gale Watch": "#FFC0CB",
    "Hazardous Seas Watch": "#483D8B", "Heavy Freezing Spray Watch": "#BC8F8F",
    "Winter Storm Watch": "#4682B4", "Blizzard Watch": "#ADFF2F",
    "Lake Effect Snow Watch": "#87CEFA", "Avalanche Watch": "#F4A460",
    "High Wind Watch": "#B8860B", "Excessive Heat Watch": "#800000",
    "Extreme Heat Watch": "#800000", "Extreme Cold Watch": "#5F9EA0",
    "Wind Chill Watch": "#5F9EA0", "Hard Freeze Watch": "#4169E1",
    "Freeze Watch": "#00FFFF", "Fire Weather Watch": "#FFDEAD",
    "Tsunami Advisory": "#D2691E", "Winter Weather Advisory": "#7B68EE",
    "Freezing Rain Advisory": "#7B68EE", "Blowing Snow Advisory": "#7B68EE",
    "Lake Effect Snow Advisory": "#48D1CC", "Wind Chill Advisory": "#AFEEEE",
    "Cold Weather Advisory": "#AFEEEE", "Heat Advisory": "#FF7F50",
    "Flood Advisory": "#00FF7F", "Urban and Small Stream Flood Advisory": "#00FF7F",
    "Small Stream Flood Advisory": "#00FF7F", "Arroyo and Small Stream Flood Advisory": "#00FF7F",
    "Hydrologic Advisory": "#00FF7F", "Coastal Flood Advisory": "#7CFC00",
    "Lakeshore Flood Advisory": "#7CFC00", "High Surf Advisory": "#BA55D3",
    "Dense Fog Advisory": "#708090", "Freezing Fog Advisory": "#008080",
    "Dense Smoke Advisory": "#F0E68C", "Small Craft Advisory": "#D8BFD8",
    "Brisk Wind Advisory": "#D8BFD8", "Freezing Spray Advisory": "#00BFFF",
    "Low Water Advisory": "#A52A2A", "Dust Advisory": "#BDB76B",
    "Blowing Dust Advisory": "#BDB76B", "Wind Advisory": "#D2B48C",
    "Lake Wind Advisory": "#D2B48C", "Frost Advisory": "#6495ED",
    "Ashfall Advisory": "#696969", "Avalanche Advisory": "#CD853F",
    "Air Stagnation Advisory": "#808080",
    "Special Weather Statement": "#FFE4B5", "Marine Weather Statement": "#FFDAB9",
    "Coastal Flood Statement": "#6B8E23", "Lakeshore Flood Statement": "#6B8E23",
    "Rip Current Statement": "#40E0D0", "Beach Hazards Statement": "#40E0D0",
    "Hurricane Local Statement": "#FFE4B5", "Typhoon Local Statement": "#FFE4B5",
    "Tropical Storm Local Statement": "#FFE4B5",
    "Tropical Depression Local Statement": "#FFE4B5",
    "Tropical Cyclone Local Statement": "#FFE4B5", "Air Quality Alert": "#808080",
    "Hazardous Weather Outlook": "#EEE8AA", "Hydrologic Outlook": "#90EE90",
    "Short Term Forecast": "#98FB98", "Extreme Fire Danger": "#E9967A",
    "Local Area Emergency": "#C0C0C0", "911 Telephone Outage": "#C0C0C0",
    "Administrative Message": "#C0C0C0", "Child Abduction Emergency": "#FFFFFF",
    "Blue Alert": "#FFFFFF", "Test": "#F0FFFF",
}
# Inland flood products in reds (the owner's choice, ported): darker = more serious.
FLOOD_COLORS: Dict[str, str] = {
    "Flood Watch": "#E53935", "Flash Flood Watch": "#E53935",
    "Flood Warning": "#C62828", "Flash Flood Warning": "#8B0000",
    "Flash Flood Statement": "#8B0000", "Flood Advisory": "#FA8072",
    "Flood Statement": "#FA8072", "Hydrologic Outlook": "#F4A6A6",
    "Arroyo and Small Stream Flood Advisory": "#FA8072",
    "Urban and Small Stream Flood Advisory": "#FA8072",
    "Small Stream Flood Advisory": "#FA8072", "Hydrologic Advisory": "#FA8072",
}
# The chart's remaining green rows (the port kept coastal NWS colours; the rule here is
# general): coastal/lakeshore flood follow the inland flood reds, the rest get non-green hues.
NOT_GREEN: Dict[str, str] = {
    "Coastal Flood Warning": "#C62828", "Lakeshore Flood Warning": "#C62828",
    "Coastal Flood Watch": "#E53935", "Lakeshore Flood Watch": "#E53935",
    "Coastal Flood Advisory": "#FA8072", "Lakeshore Flood Advisory": "#FA8072",
    "Coastal Flood Statement": "#FA8072", "Lakeshore Flood Statement": "#FA8072",
    "Evacuation Immediate": "#E040FB", "High Surf Warning": "#6A1B9A",
    "Blizzard Watch": "#7EC8E3", "Short Term Forecast": "#D3D3D3",
}
# The flood reds above gave Flood Advisory the chart's salmon (#FA8072), which is also the
# chart's Shelter In Place Warning: a hazmat shelter order must not look like a minor flood
# on the map. The owner's flood colours stay; Shelter In Place Warning gets a plum that no
# other shown product uses (CIELAB distance >= 30 to every other colour in this table).
DISTINCT: Dict[str, str] = {"Shelter In Place Warning": "#804870"}
EVENT_COLORS: Dict[str, str] = dict(NWS_COLORS)
EVENT_COLORS.update(FLOOD_COLORS)
EVENT_COLORS.update(NOT_GREEN)
EVENT_COLORS.update(DISTINCT)
# Fallback per kind for events not in the table (new products appear now and then).
KIND_COLORS = {"warning": "#d00000", "watch": "#e6b800", "advisory": "#7b68ee",
               "statement": "#ffe4b5", "other": "#808080"}
KIND_RANK = {"warning": 0, "watch": 1, "advisory": 2, "statement": 3, "other": 4}
SEVERITY_RANK = {"extreme": 0, "severe": 1, "moderate": 2, "minor": 3, "unknown": 4}
_COLORS_LC = {k.lower(): v for k, v in EVENT_COLORS.items()}
_STATEMENT_SUFFIXES = ("statement", "outlook", "alert", "message", "forecast", "emergency")
# Civil products whose name does not end in their grade. In the EAS/IPAWS scheme a Civil
# Emergency Message and an Evacuation Immediate are WARNING-level (an order to act now), so
# they sort and draw with the warnings — not after the statements, and not first to fall
# off a capped list. A Local Area Emergency and a 911 Telephone Outage are statement-level.
CIVIL_KINDS = {"evacuation immediate": "warning", "civil emergency message": "warning",
               "local area emergency": "statement", "911 telephone outage": "statement"}


def event_kind(event) -> str:
    """warning | watch | advisory | statement | other, by the event name's last word (the
    suffix NWS itself grades by; new products need no table entry), except the civil
    products named in CIVIL_KINDS."""
    name = _norm_event(event)
    if name in CIVIL_KINDS:
        return CIVIL_KINDS[name]
    if name.endswith("warning"):
        return "warning"
    if name.endswith("watch"):
        return "watch"
    if name.endswith("advisory"):
        return "advisory"
    if name.endswith(_STATEMENT_SUFFIXES):
        return "statement"
    return "other"


def color_for(event, kind=None) -> str:
    return _COLORS_LC.get(_norm_event(event)) or KIND_COLORS.get(
        kind or event_kind(event), KIND_COLORS["other"])


def alert_rank(kind: str, severity) -> int:
    """0 = Extreme warning ... 44 = unknown-severity oddity (lower = more serious)."""
    return (KIND_RANK.get(kind, KIND_RANK["other"]) * 10
            + SEVERITY_RANK.get(_norm_event(severity), SEVERITY_RANK["unknown"]))


def _param_values(params, key: str, sep: str = " ") -> List[str]:
    v = params.get(key) if isinstance(params, dict) else None
    if isinstance(v, str):
        v = [v]
    if not isinstance(v, list):
        return []
    return [t for t in (_text(x, sep).strip() for x in v) if t]


# Impact-based-warning damage tags -> chip text, most serious first (the tag, not the event
# name, decides: an emergency must never be missed because of how the event is spelled).
_THREATS = (
    ("tornadoDamageThreat", "CATASTROPHIC", "TORNADO EMERGENCY"),
    ("flashFloodDamageThreat", "CATASTROPHIC", "FLASH FLOOD EMERGENCY"),
    ("tornadoDamageThreat", "CONSIDERABLE", "PDS"),
    ("thunderstormDamageThreat", "DESTRUCTIVE", "DESTRUCTIVE"),
    ("flashFloodDamageThreat", "CONSIDERABLE", "CONSIDERABLE FLASH FLOODING"),
    ("thunderstormDamageThreat", "CONSIDERABLE", "CONSIDERABLE DAMAGE"),
)


def alert_threat(params) -> Optional[str]:
    for key, level, label in _THREATS:
        if level in (v.upper() for v in _param_values(params, key)):
            return label
    return None


# ---- what is shown at all -----------------------------------------------------------------
# Not natural hazards to an observatory, or not real messages: never listed (the owner's
# rule: every active Actual alert on the map EXCEPT these). A configured veto event is never
# dropped by these product-type rules.
EXCLUDED_EVENTS = frozenset({
    "child abduction emergency", "blue alert", "test", "test message",
    "administrative message", "required weekly test", "required monthly test",
    "practice/demo warning", "national periodic test", "network message notification",
})
EXCLUDED_SAME = frozenset({"CAE", "BLU", "ADR", "RWT", "RMT", "DMO", "NPT", "NMN", "NIC"})
EXCLUDED_NWS_CODES = frozenset({"TST"})
# Marine-only products (open water), and the NWS marine area prefixes of marine zone ids
# (LMZ740 is Lake Michigan; they are served under /zones/forecast/ like land zones).
MARINE_EVENTS = frozenset({
    "small craft advisory", "small craft advisory for hazardous seas",
    "small craft advisory for rough bar", "small craft advisory for winds",
    "gale warning", "gale watch", "storm warning", "storm watch",
    "hazardous seas warning", "hazardous seas watch", "special marine warning",
    "marine weather statement", "heavy freezing spray warning", "heavy freezing spray watch",
    "freezing spray advisory", "hurricane force wind warning", "hurricane force wind watch",
    "brisk wind advisory", "low water advisory",
})
MARINE_AREAS = frozenset({"AM", "AN", "GM", "LC", "LE", "LH", "LM", "LO", "LS", "PH", "PK",
                          "PM", "PS", "PZ", "SL"})
# VTEC actions after which a segment is no longer in effect, whatever the messageType says
# (EXP arrives as Update, UPG as Alert with expires in the past; checked on the live feed).
TERMINAL_VTEC_ACTIONS = frozenset({"CAN", "EXP", "UPG"})

_VTEC_RE = re.compile(r"([OTEX])\.([A-Z]{3})\.([A-Z0-9]{4})\.([A-Z0-9]{2})\.([A-Z])\.(\d{4})\.")
_ZONE_URL_RE = re.compile(
    r"^https://api\.weather\.gov/zones/(forecast|county|fire|public)/([A-Z]{2}[CZ]\d{3})$")
_ZONE_ID_RE = re.compile(r"^[A-Z]{2}[CZ]\d{3}$")


def _valid_zone(d, zid: str) -> bool:
    """A zone document that names the zone asked for: ``properties.id`` is the id, and where
    the document gives its own address (``id``, ``properties.@id``) that address names the
    same id. A reply about another zone is not this zone's outline (vlbaweather's
    _valid_zone; the kind in the address is not compared)."""
    if not isinstance(d, dict) or "geometry" not in d:
        return False
    props = d.get("properties") if isinstance(d.get("properties"), dict) else {}
    named = False
    if props.get("id") is not None:
        if props.get("id") != zid:
            return False
        named = True
    for ref in (d.get("id"), props.get("@id")):
        m = _ZONE_URL_RE.match(ref.strip()) if isinstance(ref, str) else None
        if m is None:
            continue
        if m.group(2) != zid:
            return False
        named = True
    return named


def _oversized(geom) -> bool:
    """Whether a polygon of an outline is larger than any zone is (ZONE_MAX_SPAN_DEG)."""
    for rings in iter_polygons(geom):
        b = ring_bbox(rings[0])
        if b is None or b[2] - b[0] > ZONE_MAX_SPAN_DEG[0] or b[3] - b[1] > ZONE_MAX_SPAN_DEG[1]:
            return True
    return False


def _zone_entry_ok(d, zid: str) -> bool:
    """A zone cache file this version can use: its own id (when given) is the zone's, its
    box is None or four finite numbers, its outline None or a readable geometry."""
    if not isinstance(d, dict) or "bbox" not in d:
        return False
    if d.get("id") is not None and d.get("id") != zid:
        return False
    b = d.get("bbox")
    if b is not None and not (isinstance(b, list) and len(b) == 4
                              and all(_finite(x) is not None for x in b)):
        return False
    g = d.get("geometry")
    return g is None or geometry_ok(g)


def _vtec(params) -> List[dict]:
    out = []
    for s in _param_values(params, "VTEC", ""):         # one token: see _token
        m = _VTEC_RE.search(s)
        if m:
            cls, action, office, phen, sig, etn = m.groups()
            out.append({"class": cls, "action": action,
                        "key": "%s.%s.%s.%s" % (office, phen, sig, etn)})
    return out


def _same_county(code) -> Optional[str]:
    """SAME location code 'PSSCCC' -> the NWS county zone id ('048303' -> 'TXC303'), or
    None (unknown state, the all-state code CCC=000, malformed)."""
    if not isinstance(code, str) or not re.fullmatch(r"\d{6}", code.strip()):
        return None
    code = code.strip()
    st = FIPS_STATES.get(code[1:3])
    if st is None or code[3:] == "000":
        return None
    return "%sC%s" % (st, code[3:])


def _zone_refs(props) -> List[Tuple[str, str, str]]:
    """[(type, id, url)] from affectedZones; only api.weather.gov zone URLs are accepted (a
    URL taken from feed data is never fetched blindly). UGC codes are the fallback, then
    SAME county codes (civil messages sent straight through IPAWS carry nothing else)."""
    out = []
    for u in props.get("affectedZones") or []:
        m = _ZONE_URL_RE.match(u.strip()) if isinstance(u, str) else None
        if m:
            ztype = "forecast" if m.group(1) == "public" else m.group(1)
            out.append((ztype, m.group(2), "%s/zones/%s/%s" % (BASE, ztype, m.group(2))))
    geocode = props.get("geocode") if isinstance(props.get("geocode"), dict) else {}
    if not out:
        for ugc in geocode.get("UGC") or []:
            if isinstance(ugc, str) and _ZONE_ID_RE.match(ugc.strip()):
                zid = ugc.strip()
                ztype = "county" if zid[2] == "C" else "forecast"
                out.append((ztype, zid, "%s/zones/%s/%s" % (BASE, ztype, zid)))
    if not out:
        seen = set()
        for same in geocode.get("SAME") or []:
            zid = _same_county(same)
            if zid is not None and zid not in seen:
                seen.add(zid)
                out.append(("county", zid, "%s/zones/county/%s" % (BASE, zid)))
    return out


def _event_name(v, veto_set) -> str:
    """The event name, its words split by blanks. A word-separating control character
    (see textclean) between two words is a blank, but one INSIDE a word must vanish:
    "High<VT>Wind Warning" and "Hi<VT>gh Wind Warning" are both a High Wind Warning, and
    which of the two a feed meant cannot be told. So the name is read both ways, and the
    reading with the separators dropped is taken when only it is one of the veto events
    (``veto_set``) — a veto if either reading matches."""
    event = " ".join(_text(v).split())
    if veto_set and event.lower() not in veto_set:
        joined = " ".join(_token(v).split())
        if joined.lower() in veto_set:
            return joined
    return event


def normalize(feature, veto_set=None) -> dict:
    """One GeoJSON alert feature -> an internal alert record. Pure; never raises on missing
    keys (the feed omits ends, instruction, geometry ... now and then). ``veto_set``: the
    configured veto events (lower case), against which the event name is matched in both
    of its readings (see _event_name). The single-token fields — status, messageType, the
    VTEC strings, the times — are read with word-separating control characters dropped
    (_token): a blank inside one would break it, and a status "Act ual" made a warning
    "not live" and dropped it, an end time "...:00 -05:00" fell back to an earlier one."""
    feature = feature if isinstance(feature, dict) else {}
    props = feature.get("properties")
    props = props if isinstance(props, dict) else {}
    event = _event_name(props.get("event"), veto_set)
    kind = event_kind(event)
    severity = _text(props.get("severity")) or "Unknown"
    params = props.get("parameters")
    vt = _vtec(params)
    live_v = [v for v in vt if v["action"] not in TERMINAL_VTEC_ACTIONS]
    primary = (live_v or vt or [None])[0]
    cap_id = _text(props.get("id")) or _text(feature.get("id"))
    geometry = _polygon_geometry(feature.get("geometry"))
    if geometry is None and _has_shape(feature.get("geometry")):
        # a storm-based polygon that cannot be read: its zones (every county it touches)
        # place it instead — the cautious side for a veto warning
        _warn_once(("geometry", cap_id, event), "NWS %s (%s): its polygon cannot be read; "
                   "placed by its zone(s) instead", event or "alert", cap_id or "no id")
    headlines = _param_values(params, "NWSheadline")
    ends = _text_or_none(props.get("ends"), "")
    expires = _text_or_none(props.get("expires"), "")
    sent = _text_or_none(props.get("sent"), "")
    onset = _text_or_none(props.get("onset"), "") or _text_or_none(props.get("effective"), "")
    ec = props.get("eventCode") if isinstance(props.get("eventCode"), dict) else {}
    zones = _zone_refs(props)
    return {
        "id": cap_id,
        "key": primary["key"] if primary else cap_id,
        "event": event, "event_lc": event.lower(), "kind": kind,
        "severity": severity, "urgency": _text(props.get("urgency")) or "Unknown",
        "rank": alert_rank(kind, severity), "color": color_for(event, kind),
        "headline": _text(props.get("headline")),
        "nws_headline": headlines[0] if headlines else None,
        "threat": alert_threat(params),
        "description": _text(props.get("description")),
        "instruction": _text_or_none(props.get("instruction")),
        "area_desc": _text(props.get("areaDesc")),
        "sender": _text(props.get("senderName")) or _text(props.get("sender")),
        "status": _token(props.get("status")),
        "message_type": _token(props.get("messageType")),
        "vtec_class": primary["class"] if primary else None,
        "vtec_action": primary["action"] if primary else None,
        "sent": sent, "onset": onset, "ends": ends, "expires": expires,
        "sent_ts": _parse_ts(sent),
        "onset_ts": (_parse_ts(_text_or_none(props.get("onset"), ""))
                     or _parse_ts(_text_or_none(props.get("effective"), ""))),
        "end_ts": _parse_ts(ends) or _parse_ts(expires),
        "zones": zones,
        "zone_keys": frozenset((t, z) for t, z, _u in zones),
        "same_codes": frozenset(_param_values(ec, "SAME")),
        "nws_codes": frozenset(_param_values(ec, "NationalWeatherService")),
        "geometry": geometry,
        "geometry_source": "polygon" if geometry is not None else None,
    }


UNREAD_EVENT = "NWS alert (could not be read)"


def _has_text(v) -> bool:
    """Whether a feed value is a string with something left once scrubbed (textclean)."""
    return bool(_text(v).strip())


def _unreadable(feature) -> Optional[str]:
    """Why a feature cannot be read for what the veto needs, or None when it can.

    normalize reads anything without raising, but a feature with no readable event,
    status or messageType becomes a record that matches no veto event (event "") or is not
    live (status or type ""): dropped as if NWS had not listed it, so the answer looked
    complete and its silence could release a held veto. Such a feature is kept as an
    unread stub instead (_parse_feed, _unread_stub), exactly like one normalize cannot read
    at all: the point answer cannot confirm a release, the area answer is blind to it."""
    if not isinstance(feature, dict):
        return "the feature is not an object"
    props = feature.get("properties")
    if not isinstance(props, dict):
        return "its properties are not an object"
    for k in ("event", "status", "messageType"):
        if not _has_text(props.get(k)):
            return "its %s is missing or not text" % k
    return None


def _unread_stub(feature, veto_set=None) -> dict:
    """What is kept of a feature that could not be read (normalize raised, or _unreadable):
    whatever non-blank strings it has (event, id, ends/expires, sent/onset,
    status/messageType, VTEC), flagged "unread".
    It must not vanish: the query would still look complete, and its silence could then
    release a held veto. A stub has no shape and no zones; poll_point treats it as at the
    site (NWS listed it there) and poll_area as an answer blind to its event (see
    _blindness). With no readable event name its event_lc is "" (matches nothing). A
    missing or blank status / messageType reads as Actual / Alert: one left blank would
    make the stub itself "not live", and it would be dropped like the feature was."""
    feature = feature if isinstance(feature, dict) else {}
    props = feature.get("properties")
    props = props if isinstance(props, dict) else {}
    keep = {k: props.get(k) for k in ("event", "id", "ends", "expires", "sent", "onset",
                                      "effective", "status", "messageType")
            if _has_text(props.get(k))}
    if "id" not in keep and _has_text(feature.get("id")):
        keep["id"] = feature["id"]
    keep.setdefault("status", "Actual")
    keep.setdefault("messageType", "Alert")
    params = props.get("parameters")
    vtec = params.get("VTEC") if isinstance(params, dict) else None
    vtec = [v for v in vtec if isinstance(v, str)] if isinstance(vtec, list) else []
    keep["parameters"] = {"VTEC": vtec}
    rec = normalize({"properties": keep}, veto_set)   # plain strings only: cannot fail
    rec["unread"] = True
    if not rec["key"]:
        rec["key"] = "unread:%s" % (rec["event_lc"] or "unnamed")
    if not rec["event"]:
        rec["event"] = UNREAD_EVENT            # shown; event_lc stays "" (matches nothing)
    return rec


def _blindness(recs, veto_set) -> Tuple[frozenset, bool]:
    """(veto events these records' answer cannot rule out, blind to every one): an unread
    feature of a veto event cannot be placed, and one whose event cannot be read could be
    any of them."""
    events, every = set(), False
    for r in recs:
        if not r.get("unread"):
            continue
        if not r.get("event_lc"):
            every = True
        elif r["event_lc"] in veto_set:
            events.add(r["event_lc"])
    return frozenset(events), every


def is_live(rec: dict, now: float) -> bool:
    """Actual Alert/Update messages whose segment is still in effect: a Cancel, a terminal
    VTEC action (CAN/EXP/UPG) or a passed end means the event is over; a VTEC test (T)
    product never counts. No end at all is kept ('no end given' is not 'over')."""
    if rec.get("status", "").lower() != "actual":
        return False
    if rec.get("message_type", "").lower() not in ("alert", "update"):
        return False
    if rec.get("vtec_class") == "T" or rec.get("vtec_action") in TERMINAL_VTEC_ACTIONS:
        return False
    end = rec.get("end_ts")
    return end is None or end > now


def excluded_reason(rec: dict, veto_set) -> Optional[str]:
    """Why a live alert is not shown at all (None = shown). Veto events are never excluded."""
    ev = rec.get("event_lc", "")
    if ev in veto_set:
        return None
    if (ev in EXCLUDED_EVENTS or rec.get("same_codes", frozenset()) & EXCLUDED_SAME
            or rec.get("nws_codes", frozenset()) & EXCLUDED_NWS_CODES):
        return "not a natural hazard / test / administrative"
    zones = rec.get("zones") or []
    if ev in MARINE_EVENTS or (zones and all(z[1][:2] in MARINE_AREAS for z in zones)):
        return "marine-only"
    return None


def _readable_first(recs: List[dict]) -> List[dict]:
    """The messages that could be read, or — when none of them could — all of them (the
    unread stubs, see _unread_stub)."""
    return [r for r in recs if not r.get("unread")] or recs


def _latest_end(recs: List[dict], now: float) -> Optional[float]:
    """The latest end among a key's live messages, a stub's readable end included, so the
    veto is held at least as long as any one of them alone would hold it. None (no end
    time: held NO_END_HOLD_SEC after each sighting) when no message gives an end, or when
    a readable one gives none (NWS: no end) and every end given lies within
    NO_END_HOLD_SEC — then the open end is the later. A stub without an end says nothing
    about it (its end could not be read), so it counts only when no message gives one."""
    ends = [r["end_ts"] for r in recs if r.get("end_ts") is not None]
    if not ends:
        return None
    latest = max(ends)
    open_end = any(r.get("end_ts") is None and not r.get("unread") for r in recs)
    if open_end and latest <= now + NO_END_HOLD_SEC:
        return None
    return latest


def _sighting(recs: List[dict], now: float) -> dict:
    """The site's version of one key from one feed: the newest message wins (an Update
    replaces earlier versions); among equally new ones the latest end.

    A message that could be read always wins over an unread stub of the same key for what
    it says of the warning (event, headline, sender, onset, sent), whatever their times or
    their order in the answer: a stub knows too little to stand for a key that a readable
    message speaks for. When a stub won (it has no end, so it ranked as the latest), the
    readable EXT update next to it was ignored — a stub never replaces what an earlier
    message said (_apply_sightings) — and the veto ran out at the old end until a later
    poll re-armed it. A stub stands for a key only when no message of that key could be
    read.

    The END is the latest of all the key's messages (_latest_end), not the winner's: an
    OLDER readable message next to a newer one that could not be read (an extension whose
    'ends' was readable) armed the veto with the older, earlier end, and it was released
    there although NWS still listed the key — until the next poll re-armed it."""
    def order(r):
        return (r.get("sent_ts") or 0.0,
                r["end_ts"] if r.get("end_ts") is not None else float("inf"))
    r = max(_readable_first(recs), key=order)
    return {"event": r["event"], "headline": r.get("nws_headline") or r.get("headline", ""),
            "sender": r.get("sender", ""), "end_ts": _latest_end(recs, now),
            "onset_ts": r.get("onset_ts"), "sent_ts": r.get("sent_ts"),
            "geometry": r.get("geometry"), "unread": bool(r.get("unread"))}


def _group_sightings(recs: List[dict], now: float) -> Dict[str, dict]:
    by_key: Dict[str, List[dict]] = {}
    for r in recs:
        by_key.setdefault(r["key"], []).append(r)
    return {k: _sighting(v, now) for k, v in by_key.items()}


def _feed_skew(data, recs: List[dict], fetch_ts: float) -> float:
    """Lower bound of (server clock - our clock) from timestamps the server wrote (sent,
    the feed's 'updated'): all are <= the server's now. Used ONLY to start an onset-gated
    veto no later than the server says (a Pi booted with a clock behind — the 2026-08
    incident — would otherwise see every onset in the future); never to end anything."""
    cands = [r["sent_ts"] - fetch_ts for r in recs if r.get("sent_ts") is not None]
    upd = _parse_ts(data.get("updated")) if isinstance(data, dict) else None
    if upd is not None:
        cands.append(upd - fetch_ts)
    return max([0.0] + cands)


# ---- network ------------------------------------------------------------------------------
def _get(url, ua, max_bytes=MAX_BODY_BYTES):
    """GET one api.weather.gov JSON document.

    gzip is requested and inflated here (urllib does not): the area answer shrinks ~7x
    (49 KB -> 8 KB on a quiet day for TX/NM/OK, and 0.5-1.5 MB -> ~10 % on a busy one),
    and it is fetched ~30 times an hour. Every body is CAPPED, compressed and inflated:
    this runs inside the daemon that answers IsSafe, and a runaway answer (a captive
    portal, a proxy streaming garbage) must fail the query — a normal, logged failure —
    never push the whole safety daemon out of memory on the Pi. The whole reply must also
    be in within HTTP_DEADLINE_SEC (safety.netio.read_capped), and the gzip stream must
    end where the body does (safety.netio.gunzip_capped, inflated step by step)."""
    req = urllib.request.Request(url, headers={"User-Agent": ua,
                                               "Accept": "application/geo+json",
                                               "Accept-Encoding": "gzip"})
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as r:
        raw = read_capped(r, max_bytes, HTTP_DEADLINE_SEC, what="NWS reply")
        enc = (r.headers.get("Content-Encoding") or "").strip().lower()
    if enc in ("gzip", "x-gzip"):
        raw = gunzip_capped(raw, max_bytes)
    elif enc not in ("", "identity"):
        raise ValueError("unexpected Content-Encoding %r" % enc)
    return json.loads(raw.decode("utf-8-sig"))


def _atomic_write_json(path: str, obj) -> None:
    d = os.path.dirname(path) or "."
    os.makedirs(d, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, separators=(",", ":"))
    os.replace(tmp, path)


_DEFERRED = object()     # a zone outline not cached and not fetched in this poll


# ---- the poller ---------------------------------------------------------------------------
class NwsAlertsPoller:
    """Polls the two NWS queries (maybe_poll, from its own thread) and owns the persistent
    veto latch; component()/overlays() only read cached state (no network), so IsSafe and
    the radar thread never wait on NWS."""

    def __init__(self, cfg, eventlog):
        self.cfg = cfg
        self.log = eventlog
        self._lock = threading.Lock()
        self._point = None              # last SUCCESSFUL point result
        self._area = None               # last SUCCESSFUL area result
        self._point_error = None        # latest attempt's error (None = it succeeded)
        self._area_error = None
        self._point_attempt_ts = None   # scheduling (wall clock, like the other pollers)
        self._area_attempt_ts = None
        self._fail_logged = {}          # which -> monotonic of the last failure log line
        self._civil_error = None        # the national civil-message query (see CIVIL_EVENTS)
        self._veto: Dict[str, dict] = {}
        self._saved_sig = None
        self._latch_dirty = False
        self._persist_retry_mono = 0.0  # no latch write attempt before this (after a failure)
        self._persist_error = None      # the last latch-write error (None = the file is current)
        self._persist_logged_mono = None
        # zone outlines + the site's zones: owned by the polling thread (no lock needed)
        self._zones: Dict[Tuple[str, str], dict] = {}
        self._cache_warned = False
        self._site_geo = None
        self._site_zones = None         # frozenset {(type, id)} or None (unknown)
        self._site_meta = {}
        self._points_next_mono = 0.0
        self._coverage_warned = False
        self._noveto_warned = False
        # The clock frame (wall minus monotonic, _clock_offset) at the last look: a change
        # of it is a wall-clock step, handled the moment it is seen (_follow_clock).
        self._clock_off = _clock_offset()
        self._load_latch()
        if not self._latch_dirty:
            self._saved_sig = self._sig()   # the file already says this: no write at start
        else:
            with self._lock:                # clamped / dropped / placeholder: say so on disk
                self._persist()

    # -- config ---------------------------------------------------------------------------
    def _ua(self):
        return getattr(self.cfg, "NWS_USER_AGENT", "ttu-safety-monitor")

    def _tz(self):
        return getattr(self.cfg, "LOCAL_TZ", "America/Chicago")

    def _stale_after(self):
        return float(_cfg(self.cfg, "HAZARD_STALE_AFTER_SEC", DEFAULT_STALE_AFTER_SEC))

    def _onset_lead(self):
        return float(_cfg(self.cfg, "HAZARD_VETO_ONSET_LEAD_SEC", ONSET_LEAD_SEC))

    def _latch_path(self):
        return _cfg(self.cfg, "HAZARD_LATCH_FILE",
                    os.path.expanduser("~/safety_hazard_latch.json"))

    def _cache_dir(self):
        return _cfg(self.cfg, "HAZARD_CACHE_DIR", os.path.expanduser("~/.cache/ttu-hazards"))

    def _covered(self) -> bool:
        """NWS covers the US and its territories only. Outside them the layer would report
        an eternal 'no alerts' — refuse loudly instead (like MRMS/GLM coverage guards)."""
        lat, lon = self.cfg.GEOCODE
        ok = bool(states_touching((lon, lat, lon, lat)))
        if not ok and not self._coverage_warned:
            self._coverage_warned = True
            log.error("site %s is outside NWS coverage — NWS alerts layer disabled (it "
                      "would otherwise report a false 'no alerts')", self.cfg.GEOCODE)
            if self.log is not None:
                self.log.record("CONFIG", reason="site outside NWS alert coverage",
                                result="NWS alerts layer disabled")
        return ok

    def _is_enabled(self) -> bool:
        return _enabled(self.cfg) and self._covered()

    # -- latch persistence ------------------------------------------------------------------
    def _new_rec(self, key, event, headline, sender, end_ts, onset_ts, first_seen, now):
        # end_ts/onset_ts are ABSOLUTE NWS times; first/last_seen and cap_ts are stamps of
        # OUR clock. shift (<= 0) maps the former into our clock's frame after a clock
        # step or a wrong-clock restore: our clock's equivalent of an NWS time = ts + shift.
        # cap_ts: released then at the latest, unless sighted again (UNSEEN_RELEASE_SEC).
        return {"key": key, "event": event, "headline": headline or "", "sender": sender or "",
                "end_ts": end_ts, "onset_ts": onset_ts, "sent_ts": None,
                "cap_ts": now + UNSEEN_RELEASE_SEC + CAP_RENEW_SEC,
                "shift": 0.0, "active": False,
                "first_seen_ts": first_seen, "last_seen_ts": now, "geometry": None,
                # the clock frame of the stamps (wall minus monotonic when they were taken
                # or last moved; not saved): a step moves each veto by its own frame's
                # change (_follow_clock) — one first seen after the step is in the new
                # frame already and is not moved
                "frame_off": self._clock_off}

    def _load_latch(self):
        path = self._latch_path()
        now = time.time()
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except FileNotFoundError:
            return
        except Exception:
            data = None
        items = data if isinstance(data, list) else (
            data.get("vetoes") if isinstance(data, dict) else None)
        if not isinstance(items, list):
            log.warning("hazard latch file %s unreadable; arming a placeholder veto "
                        "(fail-safe) until fresh NWS queries confirm the site is clear", path)
            self._emit([self._placeholder(now, "hazard latch file unreadable")])
            return
        events, unreadable = [], 0
        veto_set = _veto_set(self.cfg)
        for it in items:
            if not isinstance(it, dict) or not isinstance(it.get("key"), str) or not it["key"]:
                # An entry that cannot be read (not an object, no key: a damaged or foreign
                # file) stood for a veto, and which one cannot be told. Skipping it in
                # silence could reopen the dome mid-warning, so it counts like an unreadable
                # file: logged, recorded, and the placeholder veto armed (below).
                unreadable += 1
                continue
            first = _finite(it.get("first_seen_ts"))
            first = now if first is None else first
            # The last sighting is restored too: a veto WITHOUT an end time is held
            # NO_END_HOLD_SEC from it, and restarting that hour from "now" on every boot
            # would let a crash or reboot loop during an NWS outage hold it for ever. A
            # file that lacks it (older format) is read as "seen now" (fail-safe).
            last = _finite(it.get("last_seen_ts"))
            last = None if last is None else max(last, first)
            end = _finite(it.get("end_ts"))
            onset = _finite(it.get("onset_ts"))
            rec = self._new_rec(it["key"], _text(it.get("event")) or "NWS alert",
                                _text(it.get("headline")), _text(it.get("sender")),
                                end, onset, first, now)
            # the file's cap (None in an older file; a 72 h span in one written before
            # UNSEEN_RELEASE_SEC) is bounded below, after the clock checks
            rec["cap_ts"] = _finite(it.get("cap_ts"))
            rec["shift"] = min(0.0, _finite(it.get("shift")) or 0.0)
            rec["active"] = it.get("active") is True
            # CLAMP (same rule as the other latches): a first sighting in the future means
            # the clock is (or was) wrong — the 2026-08 boot read August latches under a
            # March clock. Move the veto into our clock's frame, so it runs its own
            # duration from now; the alert's absolute NWS times are kept and become
            # authoritative again when the clock steps back to the truth (clock_stepped).
            if first > now + CLOCK_TOLERANCE_SEC:
                log.warning("persisted hazard veto %s was first seen %.1f days in the "
                            "future — system clock is (or was) wrong; clamping", it["key"],
                            (first - now) / 86400.0)
                self._reframe(rec, now - first, now)
                if last is not None:
                    last += now - first
            # never "seen" in the future: a last sighting beyond now (a wrong clock at the
            # time) counts as now — the hold then runs its full length from here
            rec["last_seen_ts"] = now if last is None else min(last, now)
            # The unseen bound: the cap saved with the veto, which a restart never moves
            # later (a reboot loop during an NWS outage must not keep a veto alive past
            # it), and never more than UNSEEN_RELEASE_SEC (+ the renewal step) from now.
            # This version saves a cap at most that far after a sighting, so the second
            # rule changes nothing for its files. It is what a file of the version before
            # the bound gets: no cap_ts (or its 72 h stale-information cap). It must NOT be
            # bounded from that file's last_seen_ts: that version rewrote the file only
            # when the veto set changed, so for a warning with an end time last_seen_ts
            # is the time of that write — often the FIRST sighting of a warning NWS has
            # listed every minute since — and bounded from there, a long warning still in
            # force was dropped at the upgrade restart. From now it is one more day at
            # most, and the file carries this version's cap from the next write on.
            self._bound_unseen(rec, now)
            # Apply the current policy to saved warnings. Keep holds for unreadable alerts
            # whose event could not be determined.
            event_name = _norm_event(rec["event"])
            why = None
            if (event_name not in ("", "nws alert") and rec["key"] != "latch-file-unreadable"
                    and event_name not in veto_set):
                why = "event no longer configured as a veto"
            elif self._hold_until(rec) <= now:
                why = self._release_why(rec, now)
            if why is not None:
                self._latch_dirty = True
                events.append({"reason": "NWS %s" % rec["event"], "source": "latch",
                               "result": "released at start-up: " + why, "key": rec["key"]})
                log.warning("HAZARD VETO released at start-up: NWS %s (%s): %s",
                            rec["event"], rec["key"], why)
                continue
            self._veto[rec["key"]] = rec
            until = self._until(rec, now)
            events.append({"reason": "NWS %s over the site" % rec["event"], "source": "latch",
                           "result": "restored: unsafe %s" % until, "key": rec["key"]})
            log.info("restored hazard veto %s (%s) %s", rec["key"], rec["event"], until)
        if unreadable:
            log.warning("hazard latch file %s: %d entr%s unreadable; arming a placeholder "
                        "veto (fail-safe) until fresh NWS queries confirm the site is clear",
                        path, unreadable, "y" if unreadable == 1 else "ies")
            events.append(self._placeholder(now, "%d hazard latch entr%s unreadable" % (
                unreadable, "y" if unreadable == 1 else "ies")))
        self._emit(events)

    def _placeholder(self, now, reason) -> dict:
        """Arm the fail-safe veto for a latch that cannot be read — the whole file, or an
        entry of it — and return its event. We cannot prove no warning was in effect. It
        holds at most NO_END_HOLD_SEC and is released within ~2 min by the first fresh
        point+area queries that list nothing at the site. One restored from the file (a
        restart within its hour) is kept as it is: re-arming it would restart its hour."""
        if "latch-file-unreadable" not in self._veto:
            rec = self._new_rec("latch-file-unreadable", "Unknown hazard (latch file "
                                "unreadable)", "", "", None, None, now, now)
            self._veto[rec["key"]] = rec
        self._latch_dirty = True
        return {"reason": reason, "source": "latch",
                "result": "unsafe until fresh NWS queries confirm"}

    def _reframe(self, rec, delta, now):
        """Our clock moved by ``delta`` relative to the stamps in ``rec`` (callers set
        last_seen_ts themselves: its meaning differs between restore, step and self-heal)."""
        rec["shift"] = min(0.0, rec["shift"] + delta)
        if rec["cap_ts"] is not None:
            rec["cap_ts"] += delta
        rec["first_seen_ts"] = min(rec["first_seen_ts"] + delta, now)
        self._latch_dirty = True

    def _bound_unseen(self, rec, base):
        """The cap never lies more than UNSEEN_RELEASE_SEC + CAP_RENEW_SEC after ``base`` (a
        stamp of our clock: the last sighting, or now when the stamps were just moved by a
        clock step); a missing or unreadable cap is set to that."""
        limit = base + UNSEEN_RELEASE_SEC + CAP_RENEW_SEC
        cap = rec.get("cap_ts")
        if cap is None or cap > limit:
            rec["cap_ts"] = limit
            self._latch_dirty = True

    def _renew_cap(self, rec, now):
        """A sighting (a fresh query lists the key at the site) is news: the veto may be
        held UNSEEN_RELEASE_SEC from now again. Renewed in CAP_RENEW_SEC steps, so a warning
        re-sighted every minute does not rewrite the latch file every minute."""
        cap = rec.get("cap_ts")
        if cap is None or cap - now < UNSEEN_RELEASE_SEC:
            rec["cap_ts"] = now + UNSEEN_RELEASE_SEC + CAP_RENEW_SEC

    def _latch_payload(self):
        out = []
        for k in sorted(self._veto):
            r = self._veto[k]
            item = {"key": k, "event": r["event"], "headline": r["headline"],
                    "sender": r["sender"], "end_ts": r["end_ts"],
                    "first_seen_ts": r["first_seen_ts"], "onset_ts": r["onset_ts"],
                    "last_seen_ts": r["last_seen_ts"]}
            if r.get("cap_ts") is not None:
                item["cap_ts"] = r["cap_ts"]
            if r.get("shift"):
                item["shift"] = r["shift"]
            if r.get("active"):
                item["active"] = True
            out.append(item)
        return out

    def _sig(self):
        # What the file must say. The last sighting matters only for a veto without an end
        # time (its hold runs from it), and only to NO_END_SEEN_QUANTUM_SEC: a warning
        # re-sighted every minute must not rewrite the SD-card file every minute.
        return json.dumps([(k, r["event"], r["end_ts"], r["onset_ts"], r["first_seen_ts"],
                            r.get("cap_ts"), r.get("shift"), r.get("active"),
                            None if r["end_ts"] is not None
                            else int(r["last_seen_ts"] // NO_END_SEEN_QUANTUM_SEC))
                           for k, r in sorted(self._veto.items())])

    def _persist(self):
        """Write the latch ONLY when the veto set (keys, ends, onsets) changed — it lives on
        the SD card and the check runs every minute. Caller holds the lock.

        Called from the poll thread only (poll_point / poll_area / maybe_poll's retry /
        clock_stepped), never from component(): IsSafe must not wait on — or keep hitting
        — a failing SD card. After a failed write the next attempt waits
        PERSIST_RETRY_SEC, and the failure is logged when its error changes or every
        PERSIST_FAIL_LOG_SEC (the journal is on the same card). The veto itself is held in
        memory throughout; only a restart during the failure could lose it."""
        sig = self._sig()
        if sig == self._saved_sig and not self._latch_dirty:
            return
        mono = time.monotonic()
        if mono < self._persist_retry_mono:
            self._latch_dirty = True
            return
        try:
            _atomic_write_json(self._latch_path(), self._latch_payload())
        except Exception as e:  # noqa: BLE001 — any write failure: keep in memory, retry
            self._latch_dirty = True
            self._persist_retry_mono = mono + PERSIST_RETRY_SEC
            msg = "%s: %s" % (type(e).__name__, e)
            last = self._persist_logged_mono
            if (msg != self._persist_error or last is None
                    or mono - last >= PERSIST_FAIL_LOG_SEC):
                self._persist_logged_mono = mono
                log.error("cannot persist hazard veto latch to %s (%s) — the veto is held "
                          "in memory, but a restart now would lose it; retrying every %d s",
                          self._latch_path(), msg, PERSIST_RETRY_SEC)
            self._persist_error = msg
            return
        self._saved_sig = sig
        self._latch_dirty = False
        self._persist_retry_mono = 0.0
        if self._persist_error is not None:
            log.info("hazard veto latch %s written again", self._latch_path())
            self._persist_error = None
            self._persist_logged_mono = None

    # -- veto state (caller holds the lock) -----------------------------------------------
    @staticmethod
    def _own_end(rec) -> float:
        """When the alert itself says the veto ends (in our clock's frame): its end time,
        or NO_END_HOLD_SEC after the last sighting without one."""
        if rec["end_ts"] is not None:
            return rec["end_ts"] + rec.get("shift", 0.0)
        return rec["last_seen_ts"] + NO_END_HOLD_SEC

    @classmethod
    def _hold_until(cls, rec) -> float:
        """The alert's own end, or the unseen bound (cap_ts) when that comes first."""
        end = cls._own_end(rec)
        cap = rec.get("cap_ts")
        return end if cap is None else min(end, cap)

    @classmethod
    def _capped(cls, rec) -> bool:
        """Whether the unseen bound, not the alert's own end, decides the release."""
        cap = rec.get("cap_ts")
        return cap is not None and cap < cls._own_end(rec)

    def _fmt(self, ts, now=None):
        return fmt_local(ts, self._tz(), now) or "?"

    def _until(self, rec, now, was=None) -> str:
        """How long a veto lasts, for its events, log lines and reasons — the same words
        the IsSafe reason, /setup and the status page use (they build them from the
        component's alert_end_ts and end_ts):

          'until <the warning's own end>', and when the veto is held to an earlier time —
          the 24 h unseen bound (UNSEEN_RELEASE_SEC), or the time it had left kept across
          a clock step — '; held until <then> unless NWS lists it again' as well;
          without an end time: 'with no end time given; held until <then> unless NWS lists
          it again' (NO_END_HOLD_SEC after its last sighting).

        Never the hold alone: for every warning with more than a day to run that read as
        the warning's end, while NWS was listing it every minute. ``was`` (an update's
        previous end) goes right after the end."""
        hold = self._hold_until(rec)
        end = rec["end_ts"]
        text = "with no end time given" if end is None else "until %s" % self._fmt(end, now)
        if was is not None:
            text += " (was %s)" % was
        if end is None or end > hold + 1.0:
            text += "; held until %s unless NWS lists it again" % self._fmt(hold, now)
        return text

    def _release_why(self, rec, now) -> str:
        """Why a veto whose hold has run out is released (see _hold_until)."""
        if self._capped(rec):
            return ("not sighted for %d h, could not be confirmed gone"
                    % (UNSEEN_RELEASE_SEC // 3600))
        if rec["end_ts"] is not None:
            return "ended %s" % self._fmt(self._hold_until(rec), now)
        return "no end time given; %d min after the last sighting" % (NO_END_HOLD_SEC // 60)

    def _in_effect(self, rec, now, skew) -> bool:
        """In effect from (onset - lead). STICKY: once a veto has been in effect it stays so
        until released — a clock step or the server-clock estimate going stale must never
        turn an active veto back into 'pending'."""
        if rec.get("active"):
            return True
        onset = rec.get("onset_ts")
        if onset is None or onset + rec.get("shift", 0.0) - self._onset_lead() <= now + skew:
            rec["active"] = True
            return True
        return False

    def _apply_sightings(self, source, sightings, now, skew=0.0, blind=frozenset(),
                         blind_all=False) -> List[dict]:
        """Arm, update and renew the vetoes the answer of one query lists at the site.
        ``blind`` / ``blind_all``: the veto events this answer could not read every message
        of (see _blindness) — for those its sighting may move an end later, not earlier."""
        events = []
        for key, s in sightings.items():
            rec = self._veto.get(key)
            if rec is None:
                rec = self._new_rec(key, s["event"], s["headline"], s["sender"], s["end_ts"],
                                    s["onset_ts"], now, now)
                rec["sent_ts"] = s["sent_ts"]
                rec["geometry"] = s["geometry"]
                self._veto[key] = rec
                # both times when they differ: the warning's end, and the 24 h bound that
                # comes first for a warning with more than a day to run (see _until)
                if self._in_effect(rec, now, skew):
                    result = "unsafe %s" % self._until(rec, now)
                else:
                    result = "pending: unsafe from %s %s" % (
                        self._fmt(rec["onset_ts"] - self._onset_lead(), now),
                        self._until(rec, now))
                events.append({"reason": "NWS %s over the site" % s["event"], "source": source,
                               "result": result, "key": key, "sender": s["sender"]})
                log.warning("HAZARD VETO: NWS %s over the site (%s, %s) — %s", s["event"],
                            key, source, result)
                continue
            # an unread stub (see _unread_stub) is a sighting, but knows too little to
            # replace what an earlier, readable message said (its end time above all: a
            # stub may only move it later, below)
            newer = not s.get("unread") and (s["sent_ts"] is None or rec.get("sent_ts") is None
                                             or s["sent_ts"] >= rec["sent_ts"])
            if newer:
                # the end the last event gave (see _until): the warning's own end
                old_end = self._fmt(rec["end_ts"] if rec["end_ts"] is not None
                                    else self._hold_until(rec), now)
                rec.update(event=s["event"], headline=s["headline"] or rec["headline"],
                           sender=s["sender"] or rec["sender"], onset_ts=s["onset_ts"],
                           sent_ts=s["sent_ts"])
                if s["geometry"] is not None:
                    rec["geometry"] = s["geometry"]
                changed = s["end_ts"] != rec["end_ts"]
                if changed and (blind_all or _norm_event(s["event"]) in blind) \
                        and self._ends_earlier(rec, s, now):
                    # This answer has a message of the event it could not read — the area
                    # query drops such stubs, and one whose key could not be read stands
                    # apart — which may be a later message of this very key: an older
                    # readable message must not cut the end that one gave (the point query
                    # armed the veto with the stub's later end, the area query's older
                    # message cut it, and the veto was released at that earlier end).
                    changed = False
                elif changed or rec["shift"]:
                    # fresh NWS times, read against the current clock, replace any clamp
                    # (the cap is a stamp of OUR clock: the renewal below handles it)
                    rec["end_ts"] = s["end_ts"]
                    rec["shift"] = 0.0
                    self._renew_cap(rec, now)
                if changed:
                    # the warning's new end against its old one — an extension of a warning
                    # held to its 24 h bound read "until <bound> (was <bound>)" before
                    events.append({"reason": "NWS %s updated" % s["event"], "source": source,
                                   "result": "unsafe %s" % self._until(rec, now, old_end),
                                   "key": key})
            elif s.get("unread") and self._stub_extends(rec, s):
                # ... but a later end it can read still counts, as it does when a stub
                # arms a veto (_sighting takes the latest end): NWS lists the key at the
                # site beyond the end the readable message gave, and releasing the veto
                # there left the dome free to open until the next poll re-armed it. It
                # only ever extends; the rest of what the veto says stays.
                old_end = self._fmt(rec["end_ts"] if rec["end_ts"] is not None
                                    else self._hold_until(rec), now)
                rec["end_ts"] = s["end_ts"]
                rec["shift"] = 0.0
                events.append({"reason": "NWS %s updated" % rec["event"], "source": source,
                               "result": "unsafe %s" % self._until(rec, now, old_end),
                               "key": key})
            # A sighting is fresh news, so it renews the unseen bound: the cap bounds how
            # long a veto is held WITHOUT news (UNSEEN_RELEASE_SEC), not how long a warning
            # may last (a High Wind Warning runs about 2 days, and letting the cap run out
            # mid-warning would release it until the next poll re-armed it).
            self._renew_cap(rec, now)
            rec["last_seen_ts"] = max(rec["last_seen_ts"], now)
        return events

    def _ends_earlier(self, rec, s, now) -> bool:
        """Whether a sighting would hold the veto less long than its own end does now (a
        sighting without an end holds it NO_END_HOLD_SEC from now)."""
        new = s["end_ts"] if s["end_ts"] is not None else now + NO_END_HOLD_SEC
        return new < self._own_end(rec) - 1.0

    def _stub_extends(self, rec, s) -> bool:
        """Whether unread stubs of a key give a later end than the veto's own: an end they
        could read (an absolute NWS time). A stub without one says nothing of the end
        (see _latest_end)."""
        return s["end_ts"] is not None and s["end_ts"] > self._own_end(rec) + 1.0

    def _fresh(self, res, now) -> bool:
        if not res or not res.get("ok") or res.get("ts") is None:
            return False
        age = now - res["ts"]
        return -CLOCK_TOLERANCE_SEC <= age <= self._stale_after()

    def _confirmed_gone(self, rec, now) -> bool:
        """EARLY release: a fresh point query AND a fresh area query, both after the last
        sighting, and neither lists the key at the site. The area result must know the
        site's zones, or its silence about a zone product proves nothing."""
        p, a = self._point, self._area
        if not (self._fresh(p, now) and self._fresh(a, now) and a.get("site_capable")):
            return False
        if p.get("blind_all") or a.get("blind_all"):
            return False            # a feature of unreadable event: it could be this one
        ev = _norm_event(rec["event"])
        if ev in a.get("blind_events", frozenset()) or ev in p.get("blind_events", frozenset()):
            # that answer could not have seen it (civil query down, or a feature of this
            # event that could not be read)
            return False
        last = rec["last_seen_ts"]
        return (p["ts"] > last and a["ts"] > last
                and rec["key"] not in p["site_keys"] and rec["key"] not in a["site_keys"])

    def _follow_clock(self, now):
        """Move every veto into the clock's current frame as soon as a step is seen (caller
        holds the lock). Called before anything reads or writes a veto's stamps: on every
        release check, every IsSafe evaluation and every answer applied.

        A veto's own stamps — its first and last sighting and its 24 h unseen bound
        (cap_ts) — are readings of the wall clock, and each veto remembers the clock frame
        they were taken in (frame_off: wall minus monotonic, _clock_offset). A change of
        that frame by more than CLOCK_JUMP_SEC since the last look is a step: each veto is
        moved by the change of its OWN frame (_step_move), as clock_stepped moves it — the
        24 h keep the time they had left, a forward step never holds a veto past its NWS
        end — its last sighting with it; the answers fetched before the step are dropped
        (an early release needs queries made after it) and both queries re-poll.

        This used to wait for the step detector's clock_stepped (server.py, within
        EVAL_INTERVAL), and an IsSafe call or a poll could come first: after a forward step
        of a day or more (a Pi booted with fake-hwclock that far behind, then chrony's step)
        the bound of a warning NWS had listed minutes before looked a day old, and the veto
        was released. Waiting instead for the report, with the bound held back meanwhile,
        left a step the detector never reported (one during start-up, before it took its
        baseline) suspending the release at a warning's end until the next restart, and
        bookkeeping of who had moved what was wrong in corners (a veto moved twice, or not
        at all). Moved by the change of its own frame, a veto is moved exactly once
        whoever sees the step first, and one first listed after the step — in the new
        frame already — not at all."""
        off = _clock_offset()
        jump = off - self._clock_off
        self._clock_off = off
        if abs(jump) <= CLOCK_JUMP_SEC:
            return
        moved = 0
        for rec in self._veto.values():
            move = self._step_move(rec)
            rec["frame_off"] = off
            if abs(move) <= CLOCK_JUMP_SEC:
                continue
            self._reframe(rec, move, now)
            # the last sighting moves with the step too (the move is exact): a veto with
            # no end time is held an hour after it was really last listed, and answers
            # fetched after the step — the ones before it are dropped below — can confirm
            # a veto gone
            rec["last_seen_ts"] = min(rec["last_seen_ts"] + move, now)
            self._bound_unseen(rec, now)
            moved += 1
        self._drop_answers()
        log.warning("NWS alerts: the wall clock stepped %+.0f s — %d veto(es) moved with it, "
                    "keeping the time each had left; both queries re-poll", jump, moved)

    def _step_move(self, rec) -> float:
        """How far a step moves ``rec``: the change of the clock frame since its stamps were
        taken or last moved — 0 for a veto already in the current frame, and for any change
        within CLOCK_JUMP_SEC, which is no step here as anywhere else. Two readings of the
        frame differ by the microseconds between their two clock reads: applied by
        clock_stepped to a veto an IsSafe call had moved already, that difference released
        a 17:00 warning as "ended 16:59"."""
        move = self._clock_off - rec.get("frame_off", self._clock_off)
        return move if abs(move) > CLOCK_JUMP_SEC else 0.0

    def _drop_answers(self):
        """After a clock step: the answers fetched before it are no longer fresh, and both
        queries re-poll now (caller holds the lock)."""
        self._point_attempt_ts = None
        self._area_attempt_ts = None
        self._point = None
        self._area = None

    def _release_due(self, now) -> List[dict]:
        events = []
        self._follow_clock(now)
        for key in sorted(self._veto):
            rec = self._veto[key]
            hold = self._hold_until(rec)
            if now >= hold:
                why = self._release_why(rec, now)
            elif self._confirmed_gone(rec, now):
                why = ("no longer in effect at the site per fresh NWS point and area queries "
                       "(cancelled, expired or moved)")
            else:
                continue
            del self._veto[key]
            events.append({"reason": "NWS %s" % rec["event"], "source": "nws",
                           "result": "released: " + why, "key": key})
            log.warning("HAZARD VETO released: NWS %s (%s): %s", rec["event"], key, why)
        return events

    def _self_heal(self, now):
        """A backward clock step this poller could not see (one before it took its
        baseline: vetoes restored from a latch file written under a clock that was ahead;
        a step it sees is handled by _follow_clock, which runs first). Two stamps prove
        such a step: a first sighting in the future, impossible under a sane clock, and an
        unseen bound further ahead than any sighting puts one (UNSEEN_RELEASE_SEC +
        CAP_RENEW_SEC). The veto is moved back by what they prove — never by more than the
        step — so it runs for its own duration and its bound, not for the size of the step
        on top. (The tolerance: a poll renewing the bound a moment after this call's
        ``now`` was taken is no step.) What it moves is no change of the clock frame, so a
        later step does not count it (subtracted from the next step, as it was, it made a
        step seen later move such a veto by too much)."""
        tol = now + CLOCK_TOLERANCE_SEC
        for rec in self._veto.values():
            delta = 0.0
            if rec["first_seen_ts"] > tol:
                delta = now - rec["first_seen_ts"]
            cap = rec.get("cap_ts")
            if cap is not None and cap > tol + UNSEEN_RELEASE_SEC + CAP_RENEW_SEC:
                delta = min(delta, tol + UNSEEN_RELEASE_SEC + CAP_RENEW_SEC - cap)
            if delta < 0.0:
                log.warning("hazard veto %s stamped %.0f s in the future (clock step?) — "
                            "moving it into this clock's frame", rec["key"], -delta)
                self._reframe(rec, delta, now)
                rec["last_seen_ts"] = min(rec["last_seen_ts"] + delta, now)

    def _emit(self, events):
        if self.log is None:
            return
        for ev in events:
            try:
                self.log.record("HAZARD-VETO", **ev)
            except Exception:
                log.exception("event log record failed")

    def _retry_persist(self):
        """From the poll thread: write what component() changed (a veto released at its
        end time, a clock self-heal) and retry a failed write — _persist decides whether
        anything is due (a signature compare when nothing is)."""
        with self._lock:
            self._persist()

    # -- zones ----------------------------------------------------------------------------
    def _zone_path(self, ztype, zid):
        return os.path.join(self._cache_dir(), "zones", "%s_%s.json" % (ztype, zid))

    def _make_zone_entry(self, geometry, near_box, zid=""):
        geom = _polygon_geometry(geometry)
        if geom is not None and _oversized(geom):
            log.warning("zone %s: outline larger than any zone (over %g by %g degrees), not "
                        "used", zid, ZONE_MAX_SPAN_DEG[0], ZONE_MAX_SPAN_DEG[1])
            geom = None
        bbox = geometry_bbox(geom)
        near = bbox is not None and bbox_intersects(bbox, near_box)
        return {"bbox": list(bbox) if bbox else None,
                "geometry": simplify_geometry(geom) if near else None,
                "fetched_ts": time.time()}

    def _needs_refetch(self, ent, near_box) -> bool:
        if ent.get("bbox") is None:
            # no outline: asked again after ZONE_NULL_TTL (an entry without its fetch time,
            # written by an older version, or stamped in the future: now)
            ts, now = _finite(ent.get("fetched_ts")), time.time()
            return (ts is None or now - ts >= ZONE_NULL_TTL
                    or ts - now > CLOCK_TOLERANCE_SEC)
        # a far zone (bbox only) that the map now reaches (the site moved): fetch once more
        return ent.get("geometry") is None and bbox_intersects(ent["bbox"], near_box)

    def _zone(self, ztype, zid, url, budget, near_box):
        """The cached outline entry of one zone, fetching it (once, ever) within ``budget``.
        Returns the entry, None (no outline / fetch failed), or _DEFERRED."""
        k = (ztype, zid)
        ent = self._zones.get(k)
        if ent is not None and "failed_mono" in ent:
            if time.monotonic() - ent["failed_mono"] < ZONE_RETRY_SEC:
                return None
            ent = None
        if ent is not None and not self._needs_refetch(ent, near_box):
            return ent
        if ent is None:
            try:
                with open(self._zone_path(ztype, zid), encoding="utf-8") as f:
                    d = json.load(f)
                if not _zone_entry_ok(d, zid):
                    raise ValueError("not a zone cache entry of %s" % zid)
                ent = {"bbox": d.get("bbox"), "geometry": d.get("geometry"),
                       "fetched_ts": d.get("fetched_ts")}
            except FileNotFoundError:
                pass
            except Exception:
                log.warning("zone cache %s unreadable; re-fetching", self._zone_path(ztype, zid))
            if ent is not None and not self._needs_refetch(ent, near_box):
                self._zones[k] = ent
                return ent
        if budget is None or budget["left"] <= 0 or time.monotonic() > budget["deadline"]:
            if ent is not None and ent.get("bbox") is None:
                return ent              # no outline, due again: still none until fetched
            return _DEFERRED
        budget["left"] -= 1
        try:
            data = _get(url, self._ua())
            if not isinstance(data, dict) or "geometry" not in data:
                raise ValueError("no geometry member in zone payload")
            if not _valid_zone(data, zid):
                raise ValueError("the reply does not name zone %s" % zid)
            # inside the try: an outline that breaks the entry code is a failed fetch
            # (retried after ZONE_RETRY_SEC), not an exception out of every area poll
            ent = self._make_zone_entry(data.get("geometry"), near_box, zid)
        except Exception as e:  # noqa: BLE001 — a zone is decoration; retry later
            log.warning("zone %s/%s outline unavailable: %s", ztype, zid, e)
            self._zones[k] = {"failed_mono": time.monotonic()}
            return None
        self._zones[k] = ent
        try:   # written ONCE per zone (SD card): never re-fetched while the site stays put
            _atomic_write_json(self._zone_path(ztype, zid),
                               {"id": zid, "type": ztype, "bbox": ent["bbox"],
                                "geometry": ent["geometry"],
                                "fetched_ts": ent["fetched_ts"]})
        except Exception as e:  # noqa: BLE001
            if not self._cache_warned:
                self._cache_warned = True
                log.warning("cannot write zone cache in %s (%s) — keeping outlines in "
                            "memory only", self._cache_dir(), e)
        return ent

    def _attach_zone_geometry(self, rec, budget, near_box):
        """Give a zone-based alert the outline of its zones that are near the map. While some
        of its outlines are still deferred it gets none (listed if at the site, not drawn in
        part); a later poll completes it."""
        if rec.get("geometry_source") == "polygon" or not rec.get("zones"):
            return
        geoms, deferred = [], False
        for ztype, zid, url in rec["zones"]:
            ent = self._zone(ztype, zid, url, budget, near_box)
            if ent is _DEFERRED:
                deferred = True
            elif ent is not None and ent.get("geometry") is not None:
                geoms.append(ent["geometry"])
        rec["zones_deferred"] = deferred
        if deferred:
            return
        merged = merge_geometries(geoms)
        if merged is not None:
            rec["geometry"] = merged
            rec["geometry_source"] = "zones"

    def _points_path(self, lat, lon):
        return os.path.join(self._cache_dir(), "points_%s_%s.json" % (_coord(lat), _coord(lon)))

    def _ensure_site_zones(self):
        """The site's forecast zone, county and fire zone (/points), cached on disk and in
        memory; re-checked daily, the file rewritten only if they changed."""
        lat, lon = self.cfg.GEOCODE
        geo = (lat, lon)
        if geo != self._site_geo:
            self._site_geo = geo
            self._site_zones = None
            self._site_meta = {}
            self._points_next_mono = 0.0
            try:
                with open(self._points_path(lat, lon), encoding="utf-8") as f:
                    d = json.load(f)
                zs = frozenset((t, z) for t, z in d.get("zones", [])
                               if isinstance(t, str) and isinstance(z, str)
                               and _ZONE_ID_RE.match(z))
                if zs:
                    self._site_zones = zs
                    self._site_meta = {"cwa": d.get("cwa")}
            except FileNotFoundError:
                pass
            except Exception:
                log.warning("site zone cache unreadable; re-resolving")
        if time.monotonic() < self._points_next_mono:
            return self._site_zones
        try:
            p = _get("%s/points/%s,%s" % (BASE, _coord(lat), _coord(lon)), self._ua())["properties"]
            zones = []
            for field in ("forecastZone", "county", "fireWeatherZone"):
                m = _ZONE_URL_RE.match(p.get(field) or "")
                if m:
                    zones.append(("forecast" if m.group(1) == "public" else m.group(1), m.group(2)))
            if not zones:
                raise ValueError("no zones in /points answer")
        except Exception as e:  # noqa: BLE001
            log.warning("NWS /points lookup for the site failed: %s", e)
            self._points_next_mono = time.monotonic() + POINTS_RETRY_SEC
            return self._site_zones
        self._points_next_mono = time.monotonic() + POINTS_REFRESH_SEC
        zs = frozenset(zones)
        if zs != self._site_zones:
            self._site_zones = zs
            self._site_meta = {"cwa": p.get("cwa")}
            log.info("site NWS zones: %s", ", ".join("%s (%s)" % (z, t) for t, z in sorted(zs)))
            try:
                _atomic_write_json(self._points_path(lat, lon),
                                   {"zones": sorted([list(x) for x in zs]),
                                    "cwa": p.get("cwa")})
            except Exception as e:  # noqa: BLE001
                log.warning("cannot cache site zones: %s", e)
        return self._site_zones

    def _covers_site(self, rec, site_zones) -> bool:
        lat, lon = self.cfg.GEOCODE
        try:
            if rec.get("geometry_source") == "polygon":
                # polygon ONLY: its affectedZones are every county the polygon touches
                return point_in_geometry(lon, lat, rec["geometry"])
            if site_zones:
                return bool(site_zones & rec.get("zone_keys", frozenset()))
            # site zones unknown (/points failed, nothing cached): the outline decides
            return rec.get("geometry") is not None and point_in_geometry(lon, lat, rec["geometry"])
        except Exception as e:  # noqa: BLE001 — bad coordinates in one alert
            log.warning("site test failed for %s: %s", rec.get("id"), e)
            return False

    # -- polling --------------------------------------------------------------------------
    def _parse_feed(self, data, now):
        if not isinstance(data, dict) or not isinstance(data.get("features"), list):
            raise ValueError("not an alert FeatureCollection")
        recs, veto_set = [], _veto_set(self.cfg)
        for f in data["features"]:
            try:
                # a feature normalize would read without raising, but whose event, status
                # or type cannot be read, counts as unreadable too (see _unreadable)
                why = _unreadable(f)
                if why is not None:
                    raise ValueError(why)
                recs.append(normalize(f, veto_set))
            except Exception as e:  # noqa: BLE001 — one odd feature must not drop the rest
                # ... nor vanish itself: kept as a stub (see _unread_stub)
                stub = _unread_stub(f, veto_set)
                _warn_once(("unread", stub["key"], stub["id"]),
                           "NWS alert feature could not be read (%s: %s): kept as %r (%s), "
                           "which cannot be placed", type(e).__name__, e, stub["event"],
                           stub["key"])
                recs.append(stub)
        return recs, _feed_skew(data, recs, now)

    def _unplaceable(self, r, e):
        """One record whose shape broke the site or map test: no shape, not on the map
        (the callers decide at_site without it). Logged once per alert."""
        _warn_once(("place", r.get("id"), r.get("key")), "NWS %s (%s): cannot be placed by "
                   "its shape (%s: %s); its zones decide", r.get("event"), r.get("id"),
                   type(e).__name__, e)
        r["geometry"] = None
        r["geometry_source"] = None
        r["on_map"] = False

    def _keep(self, recs, now, veto_set):
        out = []
        for r in recs:
            if is_live(r, now) and excluded_reason(r, veto_set) is None:
                out.append(r)
        return out

    def _fail(self, which, now, err):
        msg = "%s: %s" % (type(err).__name__, err)
        with self._lock:
            setattr(self, "_%s_error" % which, msg)
        mono = time.monotonic()
        last = self._fail_logged.get(which)
        if last is None or mono - last >= 600:     # not every minute during an outage
            self._fail_logged[which] = mono
            log.warning("NWS alerts %s query failed: %s", which, msg)
        return {"ok": False, "error": msg}

    def _succeeded(self, which):
        if self._fail_logged.pop(which, None) is not None:
            log.info("NWS alerts %s query recovered", which)

    def poll_point(self, now=None, frame=None):
        """NWS's own determination of what is in effect AT the site (the veto's fast path).
        ``frame``: the clock frame ``now`` was read in (_clock_offset; default: the
        current one) — a step during the fetch is read out of ``now`` (_in_frame)."""
        now = time.time() if now is None else now
        frame = _clock_offset() if frame is None else frame
        with self._lock:
            self._point_attempt_ts = now
        lat, lon = self.cfg.GEOCODE
        url = "%s/alerts/active?point=%s,%s&%s" % (BASE, _coord(lat), _coord(lon),
                                                   _QUERY_FILTER)
        try:
            data = _get(url, self._ua())
            now = _in_frame(now, frame)
            recs, skew = self._parse_feed(data, now)
        except Exception as e:  # noqa: BLE001 — any failure = this query unavailable
            return self._fail("point", now, e)
        veto_set = _veto_set(self.cfg)
        recs = self._keep(recs, now, veto_set)
        box = map_box(self.cfg)
        near_box = _grow(box, NEAR_MARGIN_DEG)
        for r in recs:
            r["at_site"] = True                             # NWS says so
            try:
                self._attach_zone_geometry(r, None, near_box)   # cache only: stay fast
                r["on_map"] = touches_box(r.get("geometry"), box)
            except Exception as e:  # noqa: BLE001 — one alert's shape, not the query
                self._unplaceable(r, e)
        # Every listed feature is at the site (NWS decided): an unread one of a veto event
        # vetoes as usual (by its key: the VTEC key when that can be read); one whose event
        # cannot be read creates no veto, but this answer then cannot confirm that any
        # veto is gone.
        blind, blind_all = _blindness(recs, veto_set)
        sightings = _group_sightings([r for r in recs if r["event_lc"] in veto_set], now)
        result = {"ok": True, "ts": now, "recs": recs, "site_keys": frozenset(sightings),
                  "skew": skew, "site_capable": True, "blind_all": blind_all, "unread": sum(1 for r in recs if r.get("unread"))}
        with self._lock:
            # a step since the last look moves the vetoes into the clock's frame before the
            # answer (read in that frame, above) touches them
            self._follow_clock(now)
            self._point = result
            self._point_error = None
            if self._point_attempt_ts is None:      # (dropped by the step: this answer is new)
                self._point_attempt_ts = now
            events = self._apply_sightings("point", sightings, now, skew, blind, blind_all)
            events += self._release_due(now)
            self._persist()
        self._succeeded("point")
        self._emit(events)
        return {"ok": True, "count": len(recs), "veto_keys": sorted(sightings)}

    def _poll_civil(self, now, codes, have_ids):
        """The national query of CIVIL_EVENTS -> (records that can concern the map, ok,
        the events it is blind to: those of messages that could not be read).

        Kept: a message whose polygon touches the map, or (no polygon) whose zones — the
        SAME county codes, for IPAWS messages — lie in the map's states; the area pipeline
        then places them like any other alert. A failure leaves the area result standing
        (logged like the other queries, at most every 10 min) and is reported as blind."""
        url = "%s/alerts/active?%s&event=%s" % (
            BASE, _QUERY_FILTER, urllib.parse.quote(",".join(CIVIL_EVENTS), safe=","))
        try:
            recs, _skew = self._parse_feed(_get(url, self._ua()), now)
            recs = self._keep(recs, now, _veto_set(self.cfg))
        except Exception as e:  # noqa: BLE001 — information only; the area result stands
            msg = "%s: %s" % (type(e).__name__, e)
            with self._lock:
                self._civil_error = msg
            mono = time.monotonic()
            last = self._fail_logged.get("civil")
            if last is None or mono - last >= 600:
                self._fail_logged["civil"] = mono
                log.warning("NWS alerts civil-message query failed: %s", msg)
            return [], False, frozenset()
        with self._lock:
            self._civil_error = None
        self._succeeded("civil")
        box, states, out, blind = map_box(self.cfg), set(codes), [], set()
        for r in recs:
            if r.get("unread"):
                # cannot be placed: blind to its event (every civil event when the name
                # cannot be read — the query asks for those only)
                blind |= {r["event_lc"]} if r["event_lc"] else set(_CIVIL_LC)
                continue
            if r["id"] and r["id"] in have_ids:
                continue                        # relayed by NWS: already in the area answer
            try:
                if r.get("geometry") is not None:
                    if touches_box(r["geometry"], box):
                        out.append(r)
                elif any(zid[:2] in states for _t, zid, _u in r["zones"]):
                    out.append(r)
            except Exception as e:  # noqa: BLE001 — one message, not the query
                self._unplaceable(r, e)
        return out, True, frozenset(blind)

    def poll_area(self, now=None, frame=None):
        """Every alert of the states on the map: text list, overlay, and the local site test.
        ``frame``: as for poll_point (the answer, the civil query and the zone outlines may
        take a while: a step in between is read out of ``now`` before each use)."""
        now0 = now = time.time() if now is None else now
        frame = _clock_offset() if frame is None else frame
        with self._lock:
            self._area_attempt_ts = now
        codes = area_codes(self.cfg)
        if not codes:
            return self._fail("area", now, ValueError("no NWS states on the map"))
        site_zones = self._ensure_site_zones()
        url = "%s/alerts/active?area=%s&%s" % (BASE, ",".join(codes), _QUERY_FILTER)
        try:
            data = _get(url, self._ua())
            now = _in_frame(now0, frame)
            recs, skew = self._parse_feed(data, now)
        except Exception as e:  # noqa: BLE001
            return self._fail("area", now, e)
        veto_set = _veto_set(self.cfg)
        civil, civil_ok, civil_blind = self._poll_civil(now, codes,
                                                        {r["id"] for r in recs if r["id"]})
        recs += civil
        count_raw = len(recs)
        recs = self._keep(recs, now, veto_set)
        # An unread feature cannot be placed, so this answer is blind to its event (to all
        # of them when the event cannot be read): its silence must not release such a veto.
        blind, blind_all = _blindness(recs, veto_set)
        unread = sum(1 for r in recs if r.get("unread"))
        recs = [r for r in recs if not r.get("unread")]
        # veto events first, then the most serious: they get the zone-fetch budget first
        recs.sort(key=lambda r: (r["event_lc"] not in veto_set, r["rank"]))
        box = map_box(self.cfg)
        near_box = _grow(box, NEAR_MARGIN_DEG)
        budget = {"deadline": time.monotonic() + ZONE_FETCH_BUDGET_SEC, "left": ZONE_FETCH_MAX}
        kept, deferred = [], 0
        for r in recs:
            try:
                self._attach_zone_geometry(r, budget, near_box)
                r["at_site"] = self._covers_site(r, site_zones)
                r["on_map"] = touches_box(r.get("geometry"), box)
            except Exception as e:  # noqa: BLE001 — one alert's shape, not the query
                self._unplaceable(r, e)
                # by the zone match only (unplaced when the site's zones are unknown)
                r["at_site"] = bool(site_zones and site_zones & r.get("zone_keys", frozenset()))
            if r["at_site"] or r["on_map"]:
                kept.append(r)
            elif r.get("zones_deferred"):
                deferred += 1
        if deferred:
            log.info("NWS alerts: %d zone-based alert(s) not yet placed (zone outlines "
                     "still being fetched; later polls continue)", deferred)
        now = _in_frame(now0, frame)
        sightings = _group_sightings([r for r in kept
                                      if r["at_site"] and r["event_lc"] in veto_set], now)
        result = {"ok": True, "ts": now, "recs": kept, "site_keys": frozenset(sightings),
                  "skew": skew, "site_capable": bool(site_zones), "areas": codes,
                  "count_raw": count_raw, "count_live": len(recs), "deferred": deferred,
                  # without the civil query this result is blind to IPAWS civil messages:
                  # its silence must not release a (configured) civil-event veto
                  "blind_events": (frozenset() if civil_ok else _CIVIL_LC) | blind
                  | civil_blind,
                  "blind_all": blind_all, "unread": unread}
        with self._lock:
            self._follow_clock(now)                 # (as in poll_point)
            self._area = result
            self._area_error = None
            if self._area_attempt_ts is None:
                self._area_attempt_ts = now
            events = self._apply_sightings("local", sightings, now, skew,
                                           result["blind_events"], blind_all)
            events += self._release_due(now)
            self._persist()
        self._succeeded("area")
        self._emit(events)
        return {"ok": True, "count": len(kept), "live": len(recs), "raw": count_raw,
                "veto_keys": sorted(sightings), "areas": codes}

    @staticmethod
    def _due(last, interval, now) -> bool:
        # elapsed < 0: the clock stepped backward past the last attempt — poll now rather
        # than stalling for the size of the step
        if last is None:
            return True
        elapsed = now - last
        return elapsed < 0 or elapsed >= interval

    def maybe_poll(self, now=None):
        """Point query every HAZARD_POINT_POLL_SEC, area query every HAZARD_AREA_POLL_SEC."""
        explicit = now is not None
        now = time.time() if now is None else now
        frame = _clock_offset()                 # the clock frame ``now`` belongs to
        if not self._is_enabled():
            return None
        if not _veto_set(self.cfg) and not self._noveto_warned:
            self._noveto_warned = True
            log.warning("HAZARD_VETO_EVENTS is empty — NWS alerts are information only")
        self._retry_persist()
        p_every = float(_cfg(self.cfg, "HAZARD_POINT_POLL_SEC", DEFAULT_POINT_POLL_SEC))
        a_every = float(_cfg(self.cfg, "HAZARD_AREA_POLL_SEC", DEFAULT_AREA_POLL_SEC))
        with self._lock:
            due_p = self._due(self._point_attempt_ts, p_every, now)
            due_a = self._due(self._area_attempt_ts, a_every, now)
        out = {}
        # each query on its own: a bug that raises in one must not cost the other its
        # round (the area query is the veto's second, independent source)
        if due_p:
            try:
                out["point"] = self.poll_point(now, frame)
            except Exception as e:  # noqa: BLE001
                log.exception("NWS alerts point poll crashed")
                out["point"] = self._fail("point", now, e)
        if due_a:
            t, f = (now, frame) if explicit else (time.time(), _clock_offset())
            try:
                out["area"] = self.poll_area(t, f)
            except Exception as e:  # noqa: BLE001
                log.exception("NWS alerts area poll crashed")
                out["area"] = self._fail("area", t, e)
        return out or None

    def clock_stepped(self, pre_now: float, post_now: float) -> None:
        """The step detector's report of a wall-clock step (server.py). Our own stamps
        (first/last seen, caps) move with the clock; the alerts' ABSOLUTE NWS times do not.
        So each veto's shift absorbs a backward step (the veto keeps exactly the time it
        had left, however far away its NWS end now looks) and a forward step returns the
        shift towards 0, never above it: a forward step never holds a veto beyond its NWS
        end (an end the step carries into the past is over in real time, and the contract
        bounds every veto by its end). last_seen = the step, so an early release needs
        queries made AFTER it; results fetched before it are no longer fresh; both
        queries re-poll now.

        Each veto is moved by the change of its own clock frame, measured on the system's
        clocks (_step_move), not by the reported delta: the poller has usually moved it
        already, the moment an IsSafe call or a poll saw the step (_follow_clock), and a
        veto first listed after the step is in the new frame. Moved by the delta as well,
        such a veto lost (or gained) the step a second time."""
        with self._lock:
            self._clock_off = _clock_offset()
            for rec in self._veto.values():
                # (the cap moves with the step in _reframe: the time left of the unseen
                # bound is kept; it is not renewed, a clock step is no sighting)
                self._reframe(rec, self._step_move(rec), post_now)
                rec["frame_off"] = self._clock_off
                rec["last_seen_ts"] = post_now
                self._bound_unseen(rec, post_now)
            self._drop_answers()
            self._persist()
        log.warning("NWS alerts: clock step handled (%+.0f s) — re-polling both queries",
                    post_now - pre_now)

    # -- output ---------------------------------------------------------------------------
    def _groups(self, p, a, now):
        """Fresh alert messages grouped by key: {key: {"all": [...], "site": [...]}}."""
        by_id: Dict[str, dict] = {}
        order = []
        for res, from_point in ((a, False), (p, True)):
            for r in (res or {}).get("recs", []):
                if r.get("end_ts") is not None and r["end_ts"] <= now:
                    continue
                cur = by_id.get(r["id"])
                if cur is None:
                    by_id[r["id"]] = dict(r)
                    order.append(r["id"])
                else:   # same message in both feeds: union the flags, keep a shape
                    cur["at_site"] = cur.get("at_site") or r.get("at_site")
                    cur["on_map"] = cur.get("on_map") or r.get("on_map")
                    if cur.get("geometry") is None and r.get("geometry") is not None:
                        cur["geometry"] = r["geometry"]
                        cur["geometry_source"] = r.get("geometry_source")
        groups: Dict[str, dict] = {}
        for i in order:
            r = by_id[i]
            g = groups.setdefault(r["key"], {"all": [], "site": []})
            g["all"].append(r)
            if r.get("at_site"):
                g["site"].append(r)
        return groups

    def _view(self, recs, all_recs, now, active_keys, veto_set):
        # shown: the newest message, a readable one over an unread stub (as _sighting)
        prim = max(_readable_first(recs), key=lambda r: (r.get("sent_ts") or 0.0,
                                                         r["end_ts"] if r.get("end_ts")
                                                         is not None else float("inf")))
        areas = []
        for r in recs + all_recs:
            if r.get("area_desc") and r["area_desc"] not in areas:
                areas.append(r["area_desc"])
        gsrc = prim.get("geometry_source") or next(
            (r.get("geometry_source") for r in all_recs if r.get("geometry_source")), None)
        return {
            "key": prim["key"], "event": prim["event"], "kind": prim["kind"],
            "severity": prim["severity"], "urgency": prim["urgency"],
            "headline": prim["headline"], "nws_headline": prim["nws_headline"],
            "sender": prim["sender"], "area_desc": _clip("; ".join(areas), AREA_DESC_MAX),
            "onset": prim["onset"], "ends": prim["ends"], "expires": prim["expires"],
            "end_local": fmt_local(prim["end_ts"], self._tz(), now),
            "color": prim["color"], "threat": prim["threat"],
            "vetoes": prim["key"] in active_keys,
            "veto_event": prim["event_lc"] in veto_set,
            "geometry_source": gsrc,
            # a feature that could not be read (see _unread_stub): what is shown is all
            # that could be read of it
            "unread": bool(prim.get("unread")),
            "description": _clip(prim["description"], DESCRIPTION_MAX),
            "instruction": _clip(prim["instruction"], INSTRUCTION_MAX),
            "_sort": (prim["key"] not in active_keys, prim["rank"],
                      prim["end_ts"] if prim["end_ts"] is not None else float("inf"),
                      prim["event"]),
        }

    def _active_keys(self, p, a, now):
        skew = max(0.0, (p or {}).get("skew", 0.0), (a or {}).get("skew", 0.0))
        return {k for k, rec in self._veto.items() if self._in_effect(rec, now, skew)}, skew

    def component(self, now=None) -> dict:
        now = time.time() if now is None else now
        veto_set = _veto_set(self.cfg)
        with self._lock:
            # (no disk I/O here: this runs on every IsSafe evaluation; what changes here —
            # a veto that ran out, a clock step, a clock self-heal — is written by the poll
            # thread). A step the clock shows is followed first: what _self_heal is left
            # with is a step from before this poller's start.
            self._follow_clock(now)
            self._self_heal(now)
            events = self._release_due(now)
            p = self._point if self._fresh(self._point, now) else None
            a = self._area if self._fresh(self._area, now) else None
            active_keys, skew = self._active_keys(p, a, now)
            veto, pending, reasons = [], [], []
            for key in sorted(self._veto, key=lambda k: self._hold_until(self._veto[k])):
                rec = self._veto[key]
                in_p = p is not None and key in p["site_keys"]
                in_a = a is not None and key in a["site_keys"]
                hold = self._hold_until(rec)
                entry = {
                    "key": key, "event": rec["event"], "headline": rec["headline"],
                    # end_ts: until when the veto is held at the latest — the warning's own
                    # end, or an earlier time (the 24 h unseen bound) when that comes first
                    "sender": rec["sender"], "end_ts": hold,
                    "end_local": self._fmt(hold, now),
                    # the warning's own (NWS) end, None without one. The IsSafe reason,
                    # /setup and the status page show THIS as "until", and end_ts as "held
                    # until ... unless NWS lists it again" when it is earlier (see _until)
                    "alert_end_ts": rec["end_ts"],
                    "alert_end_local": fmt_local(rec["end_ts"], self._tz(), now),
                    "first_seen_ts": rec["first_seen_ts"],
                    "onset_ts": rec["onset_ts"],
                    "onset_local": fmt_local(rec["onset_ts"], self._tz(), now),
                    "source": ("both" if in_p and in_a else "point" if in_p
                               else "local" if in_a else "latched"),
                }
                if key in active_keys:
                    veto.append(entry)
                    # the same words as monitor.hazard_veto_reason (see _until)
                    who = " (%s)" % rec["sender"] if rec["sender"] else ""
                    reasons.append("NWS %s in effect for the site %s%s"
                                   % (rec["event"], self._until(rec, now), who))
                else:
                    pending.append(entry)
            groups = self._groups(p, a, now)
            at_site, nearby = [], []
            for key, g in groups.items():
                if g["site"]:
                    at_site.append(self._view(g["site"], g["all"], now, active_keys, veto_set))
                elif any(r.get("on_map") for r in g["all"]):
                    nearby.append(self._view(g["all"], g["all"], now, active_keys, veto_set))
            for lst in (at_site, nearby):
                lst.sort(key=lambda v: v["_sort"])
                for v in lst:
                    del v["_sort"]
            # a feature that could not be read is kept (see _unread_stub) and said here
            unread = ["%s query: %d alert(s) could not be read" % (w, res["unread"])
                      for w, res in (("point", p), ("area", a)) if res and res.get("unread")]
            errors = [("point query: " + self._point_error) if self._point_error else None,
                      ("area query: " + self._area_error) if self._area_error else None,
                      ("civil-message query: " + self._civil_error)
                      if self._civil_error else None,
                      ("latch file not written: " + self._persist_error)
                      if self._persist_error else None] + unread
            comp = {
                "safe": not veto,
                "enabled": self._is_enabled(),
                "available": p is not None or a is not None,
                # freshness as THIS daemon judges it (TTU_SAFETY_HAZARD_STALE_SEC), so the
                # page never has to guess the threshold
                "point_fresh": p is not None,
                "area_fresh": a is not None,
                "stale_after_s": self._stale_after(),
                "veto_events": veto_event_names(self.cfg),
                "veto": veto,
                "veto_pending": pending,
                "reasons": reasons,
                "at_site": at_site,
                "nearby": nearby,
                "counts": {"at_site": len(at_site), "nearby": len(nearby)},
                "point_age_s": (round(now - self._point["ts"])
                                if self._point and self._point.get("ts") is not None else None),
                "area_age_s": (round(now - self._area["ts"])
                               if self._area and self._area.get("ts") is not None else None),
                "error": "; ".join(e for e in errors if e) or None,
                "site_zones": ["%s (%s)" % (z, t) for t, z in sorted(self._site_zones or ())],
                "areas": list((self._area or {}).get("areas") or []),
                "source": SOURCE,
            }
        self._emit(events)
        return comp

    def overlays(self, now=None) -> list:
        """Alert areas for the radar map, in DRAW ORDER: watches/advisories first, warnings
        later, the vetoing alert(s) last. Cheap (cached shapes, no network). A held veto
        whose feeds went stale is still drawn with its last known shape."""
        now = time.time() if now is None else now
        box = map_box(self.cfg)
        with self._lock:
            p = self._point if self._fresh(self._point, now) else None
            a = self._area if self._fresh(self._area, now) else None
            active_keys, _skew = self._active_keys(p, a, now)
            out, drawn = [], set()
            for key, g in self._groups(p, a, now).items():
                geoms = [r["geometry"] for r in g["all"]
                         if r.get("geometry") is not None and r.get("on_map")]
                if not geoms:
                    continue
                recs = g["site"] or g["all"]
                prim = max(_readable_first(recs), key=lambda r: r.get("sent_ts") or 0.0)
                out.append({"kind": "alert", "key": key, "event": prim["event"],
                            "color": prim["color"],
                            "geometry": geoms[0] if len(geoms) == 1 else merge_geometries(geoms),
                            "rank": prim["rank"], "vetoes": key in active_keys,
                            "at_site": bool(g["site"])})
                drawn.add(key)
            for key in sorted(active_keys - drawn):
                rec = self._veto[key]
                if rec.get("geometry") is not None and touches_box(rec["geometry"], box):
                    out.append({"kind": "alert", "key": key, "event": rec["event"],
                                "color": color_for(rec["event"]), "geometry": rec["geometry"],
                                "rank": alert_rank(event_kind(rec["event"]), "Extreme"),
                                "vetoes": True, "at_site": True})
        out.sort(key=lambda o: (o["vetoes"], -o["rank"], o["event"], o["key"]))
        return out


def unavailable_component(cfg) -> dict:
    """The component when the NWS alerts layer is disabled/absent (never affects IsSafe)."""
    return {
        "safe": True, "enabled": False, "available": False,
        "veto_events": veto_event_names(cfg), "veto": [], "veto_pending": [], "reasons": [],
        "at_site": [], "nearby": [], "counts": {"at_site": 0, "nearby": 0},
        "point_age_s": None, "area_age_s": None, "error": None,
        "point_fresh": False, "area_fresh": False,
        "stale_after_s": float(_cfg(cfg, "HAZARD_STALE_AFTER_SEC", DEFAULT_STALE_AFTER_SEC)),
        "site_zones": [], "areas": [],
        "source": SOURCE + " (disabled)",
    }
