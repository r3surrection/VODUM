"""Read-only monitoring endpoints of the dashboard API (fork addition).

Registered on the ``dashboard_api`` blueprint, so every route here shares its
guard (``X-Api-Key``, 404 for a missing/wrong key and on the portal host) and
the ``Cache-Control: no-store`` header.

Nothing here recomputes statistics from scratch on the request path:
* ``usage-risk`` reads the precomputed ``usage_risk`` snapshot only.
* ``live`` reads the current ``media_sessions`` rows (a handful) and the
  stored server resource samples.
* The history views (``overview``, ``activity``, ``heatmap``, ``top``,
  ``locations``) are aggregated by SQLite (see "data" below) and cached in the process:
  ``CACHE_TTL`` for short ranges, ``LONG_CACHE_TTL`` for 180d/365d/all, one build per key at a time.
  ``events`` runs one bounded query and uses the short cache.
  ``computed_at`` of each block is the time that result was built.

No IP address, mail address, token or server URL is ever part of a response.
"""
from __future__ import annotations

import bisect
import json
import re
import threading
import time
from datetime import date, datetime, timedelta, timezone

from flask import Response, abort, jsonify, request

from api.dashboard import (
    _MAIL_RE, _bad_request, _display_name, _int_arg, _iso, _json, _now, _scrub, dashboard_api,
)
from db_manager import isolated_read_operation
from web.helpers import get_db

RANGES = {"7d": 7, "30d": 30, "180d": 180, "365d": 365, "all": None}
DEFAULT_RANGE = "7d"
WEEK_FROM_DAYS = 180          # day buckets up to 30d, ISO-week buckets (KW) from 6 months
LIVE_WINDOW_SECONDS = 300
CACHE_TTL = 300               # short ranges (7d, 30d) and the non-history views
LONG_CACHE_TTL = 3600         # 180d, 365d, all: the data hardly moves, the computation is the cost
LONG_RANGES = ("180d", "365d", "all")
MAX_GEO_IPS = 300
WEEKDAYS = ("Mo", "Di", "Mi", "Do", "Fr", "Sa", "So")
RISK_LEVELS = {"low": "niedrig", "medium": "mittel", "high": "hoch"}
TOP_KINDS = ("users", "series", "movies")

_IP_RE = re.compile(
    r"(?:\b\d{1,3}(?:\.\d{1,3}){3}\b)"
    r"|(?:\b(?:[0-9a-fA-F]{1,4}:){3,7}[0-9a-fA-F]{1,4}\b)"
    r"|(?:\b(?:[0-9a-fA-F]{1,4}:){1,6}:[0-9a-fA-F]{0,4}\b)")
_cache: dict = {}
_cache_lock = threading.Lock()
_build_locks: dict = {}


# ------------------------------------------------------------------ helpers
def _ttl(range_key):
    return LONG_CACHE_TTL if range_key in LONG_RANGES else CACHE_TTL


def _key_lock(key):
    with _cache_lock:
        lock = _build_locks.get(key)
        if lock is None:
            lock = _build_locks[key] = threading.Lock()
        return lock


def _cached(key, builder, ttl=CACHE_TTL):
    """Cache ``builder()`` for ``ttl`` seconds; concurrent callers of one key wait for a single build."""
    def fresh():
        hit = _cache.get(key)
        if hit and time.monotonic() - hit[0] < ttl:
            return hit[1]
    with _cache_lock:
        value = fresh()
    if value is not None:
        return value
    with _key_lock(key):                    # one build per key, other keys stay independent
        with _cache_lock:
            value = fresh()
        if value is not None:
            return value
        started = time.monotonic()
        value = builder()
        value["computed_at"] = _iso(_now())
        with _cache_lock:
            if len(_cache) > 64:
                _cache.clear()
            _cache[key] = (started, value)
    return value


def _safe_text(value, limit=200):
    """Text for output: no mail addresses, no IP addresses."""
    if value is None:
        return None
    text = _IP_RE.sub("[ip]", _MAIL_RE.sub("[mail]", str(value)))
    return " ".join(text.split())[:limit] or None


def _person(name, fallback):
    name = str(name or "").strip()
    if "@" in name:                      # Plex user names can be mail addresses
        name = name.split("@", 1)[0]
    return _safe_text(name, 80) or fallback


def _range_arg():
    value = (request.args.get("range") or DEFAULT_RANGE).strip().lower()
    if value not in RANGES:
        abort(_bad_request("range must be one of: " + ", ".join(RANGES)))
    return value


def _parse(value):
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00").replace(" ", "T", 1))
    except ValueError:
        return None
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)


def _last_sunday(year, month):
    day = date(year + (month == 12), month % 12 + 1, 1) - timedelta(days=1)
    return day - timedelta(days=(day.weekday() + 1) % 7)


def _berlin(utc_dt):
    """UTC datetime -> naive Europe/Berlin wall time (EU DST rules, no tz database needed)."""
    year = utc_dt.year
    start = datetime(year, 3, _last_sunday(year, 3).day, 1, tzinfo=timezone.utc)
    end = datetime(year, 10, _last_sunday(year, 10).day, 1, tzinfo=timezone.utc)
    return (utc_dt + timedelta(hours=2 if start <= utc_dt < end else 1)).replace(tzinfo=None)


def _berlin_midnight_utc(day):
    """UTC instant of local midnight of ``day`` in Europe/Berlin."""
    guess = datetime(day.year, day.month, day.day, tzinfo=timezone.utc) - timedelta(hours=1)
    for offset in (1, 2):
        candidate = datetime(day.year, day.month, day.day, tzinfo=timezone.utc) - timedelta(hours=offset)
        if _berlin(candidate) == datetime(day.year, day.month, day.day):
            return candidate
    return guess


def _sql_ts(utc_dt):
    return utc_dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _media_kind(media_type, series):
    media_type = str(media_type or "").strip().lower()
    if media_type == "track":
        return "music"
    if str(series or "").strip():
        return "series"
    if media_type in ("movie", "film", "video"):
        return "movie"
    return "other"


def _window(range_key, today, first_day):
    """(first local day, last local day, previous first, previous last) of a range."""
    days = RANGES[range_key]
    if days is None:
        return (first_day or today), today, None, None
    start = today - timedelta(days=days - 1)
    return start, today, start - timedelta(days=days), start - timedelta(days=1)


def _buckets(range_key, start, end):
    """Ordered bucket list [{key,label,start,end,partial}] covering start..end (local days)."""
    weekly = (RANGES[range_key] or 10 ** 6) >= WEEK_FROM_DAYS
    today = _berlin(_now()).date()
    out, cursor = [], start
    if weekly:
        cursor = start - timedelta(days=start.weekday())
    while cursor <= end:
        if weekly:
            last = cursor + timedelta(days=6)
            iso = cursor.isocalendar()
            first_partial = RANGES[range_key] is not None and cursor < start
            out.append({"key": f"{iso[0]}-W{iso[1]:02d}", "label": f"KW {iso[1]}", "start": cursor, "end": last,
                        "partial": first_partial or last >= today})
            cursor = last + timedelta(days=1)
        else:
            out.append({"key": cursor.isoformat(), "label": cursor.isoformat(), "start": cursor, "end": cursor,
                        "partial": cursor >= today})
            cursor += timedelta(days=1)
    return out


def _bucket_index(buckets):
    index = {}
    for position, bucket in enumerate(buckets):
        day = bucket["start"]
        while day <= bucket["end"]:
            index[day] = position
            day += timedelta(days=1)
    return index


# ------------------------------------------------------------------ data
# All statistics are aggregated by SQLite. The "plays" CTE below is the one definition of what a play is:
# one row per (server, user, media_key, start minute) -- the longest watch wins -- with watch_ms capped at
# duration_ms. ``started_at`` is a fixed-width UTC string ("YYYY-MM-DD HH:MM:SS"), so plain string
# comparisons on it are correct and can use the time index.
# every code point Python's str.strip() removes (all Unicode whitespace: NBSP, em space, line separator ...),
# so SQL TRIM and the former Python strip() classify identically (all of them lie in the BMP)
_WS = "char(" + ", ".join(str(c) for c in range(0x10000) if chr(c).isspace()) + ")"
_KIND_SQL = (f"CASE WHEN LOWER(TRIM(COALESCE(media_type, ''), {_WS})) = 'track' THEN 'music' "
             f"WHEN TRIM(COALESCE(grandparent_title, ''), {_WS}) <> '' THEN 'series' "
             f"WHEN LOWER(TRIM(COALESCE(media_type, ''), {_WS})) IN ('movie', 'film', 'video') THEN 'movie' "
             "ELSE 'other' END")


def _berlin_offset_sql(column, first_year, last_year):
    """SQL expression: the datetime() modifier that turns the UTC ``column`` into Europe/Berlin wall time."""
    parts = []
    for year in range(first_year, last_year + 1):
        begin = f"{year}-03-{_last_sunday(year, 3).day:02d} 01:00:00"
        finish = f"{year}-10-{_last_sunday(year, 10).day:02d} 01:00:00"
        parts.append(f"WHEN {column} >= '{begin}' AND {column} < '{finish}' THEN '+2 hours'")
    return "(CASE " + " ".join(parts) + " ELSE '+1 hours' END)"


def _plays_cte(start_utc, end_utc):
    """(SQL "WITH ... plays AS (...)", params); ``plays`` has one row per distinct play of the window.

    ``started_at`` is stored as fixed-width UTC text ('YYYY-MM-DD HH:MM:SS'), so the plain string comparison in
    the WHERE clause is exact and can use ``idx_msh_time``; rows with another format are not expected.
    """
    sql = f"""
        WITH base AS (
            SELECT h.id, h.server_id, s.name AS server_name, h.media_user_id, h.media_key, h.media_type, h.title,
                   h.grandparent_title, h.started_at, h.stopped_at, h.ip,
                   COALESCE(CASE WHEN vu.id IS NOT NULL THEN 'u' || vu.id END,
                            CASE WHEN mu.id IS NOT NULL THEN 'a' || mu.id END,
                            'x:' || COALESCE(h.external_user_id, '')) AS user_key,
                   COALESCE(NULLIF(TRIM(vu.username), ''), NULLIF(TRIM(mu.username), ''),
                            NULLIF(TRIM(h.external_user_id), '')) AS user_name,
                   CASE WHEN COALESCE(h.duration_ms, 0) > 0 AND COALESCE(h.watch_ms, 0) > h.duration_ms
                        THEN h.duration_ms ELSE COALESCE(h.watch_ms, 0) END AS watch
            FROM media_session_history h
            JOIN servers s ON s.id = h.server_id
            LEFT JOIN media_users mu ON mu.id = h.media_user_id
            LEFT JOIN vodum_users vu ON vu.id = mu.vodum_user_id
            WHERE h.started_at >= ? AND h.started_at < ?
        ), ranked AS (
            SELECT base.*, ROW_NUMBER() OVER (
                       PARTITION BY server_id, media_user_id, media_key, substr(started_at, 1, 16)
                       ORDER BY watch DESC, started_at, id) AS rn
            FROM base
        ), plays AS (SELECT * FROM ranked WHERE rn = 1)
    """
    return sql, [_sql_ts(start_utc), _sql_ts(end_utc)]


def _bucket_sql(range_key, start_utc, end_utc):
    """SQL expression: local (Berlin) day of ``started_at`` -- or the Monday of its week for week buckets."""
    offset = _berlin_offset_sql("started_at", start_utc.year, end_utc.year)
    if (RANGES[range_key] or 10 ** 6) >= WEEK_FROM_DAYS:
        return (f"date(started_at, {offset}, "
                f"'-' || ((CAST(strftime('%w', started_at, {offset}) AS INTEGER) + 6) % 7) || ' days')")
    return f"date(started_at, {offset})"


@isolated_read_operation
def _select(db, sql, params):
    return db.query(sql, params)


@isolated_read_operation
def _first_day(db):
    row = db.query_one("SELECT MIN(started_at) AS first FROM media_session_history")
    parsed = _parse(row["first"]) if row else None
    return _berlin(parsed).date() if parsed else None


def _period(range_key):
    """Window of a range: (window dict, start_utc, end_utc, previous start_utc or None)."""
    today = _berlin(_now()).date()
    first = _first_day(get_db()) if RANGES[range_key] is None else None
    start, end, prev_start, prev_end = _window(range_key, today, first)
    start_utc = _berlin_midnight_utc(start)
    end_utc = _berlin_midnight_utc(end + timedelta(days=1))
    prev_utc = _berlin_midnight_utc(prev_start) if prev_start is not None else None
    return ({"start": start, "end": end, "prev_start": prev_start, "prev_end": prev_end}, start_utc, end_utc,
            prev_utc)


def _sweep(spans, slot_of=None):
    """Highest number of overlapping plays (overall, and per bucket of the play start via ``slot_of``).

    ``spans`` are (start_ms, end_ms, bucket anchor) tuples; the end is already max(stop, start + watch).
    This is the one statistic SQL cannot express, so it runs here -- once per period.
    """
    # events are packed into one integer each (time, end-before-start, span index): sorting plain ints is
    # several times faster than sorting tuples, which matters for six-figure play counts
    count = len(spans)
    events = []
    for index, (started, ended, _anchor) in enumerate(spans):
        events.append(((started << 1 | 1) * count + index))
        events.append(((ended << 1) * count + index))
    events.sort()
    running, peak, per_bucket = 0, 0, {}
    for packed in events:
        moment, index = divmod(packed, count)
        if moment & 1:
            running += 1
            peak = max(peak, running)
            if slot_of is not None:
                slot = slot_of(spans[index][2])
                per_bucket[slot] = max(per_bucket.get(slot, 0), running)
        else:
            running -= 1
    return peak, per_bucket


def _spans(start_utc, end_utc, bucket=None):
    cte, params = _plays_cte(start_utc, end_utc)
    started = "CAST(strftime('%s', started_at) AS INTEGER) * 1000"
    stopped = "COALESCE(CAST(strftime('%s', stopped_at) AS INTEGER) * 1000, 0)"
    rows = _select(get_db(), cte + f"""
        SELECT {started} AS s, MAX({stopped}, {started} + watch) AS e, {bucket or 'NULL'} AS b FROM plays""", params)
    return [(r["s"], r["e"], r["b"]) for r in rows]


def _slot_lookup(buckets):
    index = _bucket_index(buckets)
    last = len(buckets) - 1
    cache = {}

    def slot_of(anchor):
        slot = cache.get(anchor)
        if slot is None:
            slot = cache[anchor] = index.get(date.fromisoformat(anchor), last)
        return slot
    return slot_of


def _metric_values(users, sessions, watch_ms, peak):
    return {"active_users": users, "sessions": sessions, "watch_hours": round(watch_ms / 3_600_000, 1),
            "avg_session_minutes": round(watch_ms / sessions / 60_000, 1) if sessions else 0.0,
            "peak_concurrent": peak}


def _totals(start_utc, end_utc):
    """Period totals without buckets (used for the previous period)."""
    cte, params = _plays_cte(start_utc, end_utc)
    row = _select(get_db(), cte + """
        SELECT COUNT(*) AS sessions, COUNT(DISTINCT user_key) AS users, COALESCE(SUM(watch), 0) AS ms
        FROM plays""", params)[0]
    peak, _ = _sweep(_spans(start_utc, end_utc))
    return _metric_values(row["users"], row["sessions"], row["ms"], peak)


def _change_pct(current, previous):
    if previous is None or not previous:
        return None
    return round((current - previous) / previous * 100, 1)


def _share(value, leader):
    return round(value / leader * 100) if leader else 0


# ------------------------------------------------------------------ overview
def _build_overview(range_key):
    win, start_utc, end_utc, prev_utc = _period(range_key)
    buckets = _buckets(range_key, win["start"], win["end"])
    slot_of = _slot_lookup(buckets)
    count = len(buckets)
    bucket = _bucket_sql(range_key, start_utc, end_utc)
    cte, params = _plays_cte(start_utc, end_utc)
    # one row per (bucket, user): distinct users and the sums follow from these rows
    rows = _select(get_db(), cte + f"""
        SELECT {bucket} AS b, user_key, COUNT(*) AS sessions, SUM(watch) AS ms FROM plays
        GROUP BY b, user_key""", params)
    users_in = [set() for _ in range(count)]
    sessions = [0] * count
    watch = [0] * count
    all_users = set()
    for row in rows:
        slot = slot_of(row["b"])
        users_in[slot].add(row["user_key"])
        all_users.add(row["user_key"])
        sessions[slot] += row["sessions"]
        watch[slot] += row["ms"]
    peak, per_bucket = _sweep(_spans(start_utc, end_utc, bucket), slot_of)
    now_metrics = _metric_values(len(all_users), sum(sessions), sum(watch), peak)
    spark = {name: [0] * count for name in now_metrics}
    for slot in range(count):
        if sessions[slot]:
            point = _metric_values(len(users_in[slot]), sessions[slot], watch[slot], per_bucket.get(slot, 0))
            for name in spark:
                spark[name][slot] = point[name]
    prev_metrics = _totals(prev_utc, start_utc) if prev_utc is not None else None
    metrics = {}
    for name, value in now_metrics.items():
        before = prev_metrics[name] if prev_metrics else None
        metrics[name] = {"value": value, "previous": before, "change_pct": _change_pct(value, before),
                         "sparkline": spark[name]}
    return {
        "range": range_key, "granularity": "week" if buckets and buckets[0]["key"][4:6] == "-W" else "day",
        "partial": any(b["partial"] for b in buckets),
        "period": {"from": win["start"].isoformat(), "to": win["end"].isoformat(),
                   "previous_from": win["prev_start"].isoformat() if win["prev_start"] else None,
                   "previous_to": win["prev_end"].isoformat() if win["prev_end"] else None},
        "sparkline_labels": [b["label"] for b in buckets],
        "metrics": metrics,
    }


@dashboard_api.get("/monitoring/overview")
def monitoring_overview():
    range_key = _range_arg()
    return _json(_cached(("overview", range_key), lambda: _build_overview(range_key), _ttl(range_key)))


# ------------------------------------------------------------------ activity
def _build_activity(range_key):
    win, start_utc, end_utc, _prev = _period(range_key)
    buckets = _buckets(range_key, win["start"], win["end"])
    slot_of = _slot_lookup(buckets)
    cte, params = _plays_cte(start_utc, end_utc)
    cells = _select(get_db(), cte + f"""
        SELECT {_bucket_sql(range_key, start_utc, end_utc)} AS b, server_name, {_KIND_SQL} AS kind,
               COUNT(*) AS sessions, SUM(watch) AS ms
        FROM plays GROUP BY b, server_name, kind""", params)
    rows = [{"key": b["key"], "label": b["label"], "start": b["start"].isoformat(),
             "partial": b["partial"], "sessions": 0, "watch_ms": 0, "by_server": {}, "by_media_type": {}}
            for b in buckets]
    servers, kinds = set(), set()
    for cell in cells:
        row = rows[slot_of(cell["b"])]
        row["sessions"] += cell["sessions"]
        row["watch_ms"] += cell["ms"]
        servers.add(cell["server_name"])
        kinds.add(cell["kind"])
        for group, name in (("by_server", cell["server_name"]), ("by_media_type", cell["kind"])):
            entry = row[group].setdefault(name, {"sessions": 0, "watch_ms": 0})
            entry["sessions"] += cell["sessions"]
            entry["watch_ms"] += cell["ms"]
    for row in rows:
        row["watch_hours"] = round(row.pop("watch_ms") / 3_600_000, 2)
        for group in ("by_server", "by_media_type"):
            row[group] = [{"name": name, "sessions": entry["sessions"],
                           "watch_hours": round(entry["watch_ms"] / 3_600_000, 2)}
                          for name, entry in sorted(row[group].items())]
    return {"range": range_key, "granularity": "week" if rows and "-W" in rows[0]["key"] else "day",
            "partial": any(r["partial"] for r in rows), "buckets": rows,
            "servers": sorted(servers), "media_types": sorted(kinds)}


@dashboard_api.get("/monitoring/activity")
def monitoring_activity():
    range_key = _range_arg()
    return _json(_cached(("activity", range_key), lambda: _build_activity(range_key), _ttl(range_key)))


# ------------------------------------------------------------------ heatmap
def _build_heatmap(range_key):
    _win, start_utc, end_utc, _prev = _period(range_key)
    cte, params = _plays_cte(start_utc, end_utc)
    local = f"datetime(started_at, {_berlin_offset_sql('started_at', start_utc.year, end_utc.year)})"
    rows = _select(get_db(), cte + f"""
        SELECT (CAST(strftime('%w', {local}) AS INTEGER) + 6) % 7 AS wd,
               CAST(strftime('%H', {local}) AS INTEGER) AS hr, COUNT(*) AS n
        FROM plays GROUP BY wd, hr""", params)
    grid = [[0] * 24 for _ in range(7)]
    for row in rows:
        grid[row["wd"]][row["hr"]] += row["n"]
    nonzero = sorted(v for row in grid for v in row if v)
    cells, best = [], None
    for weekday in range(7):
        for hour in range(24):
            count = grid[weekday][hour]
            if count:
                # quantile level 1..4 among the non-zero cells
                level = 1 + min(3, bisect.bisect_left(nonzero, count) * 4 // len(nonzero))
            else:
                level = 0
            cells.append({"weekday": weekday, "weekday_label": WEEKDAYS[weekday], "hour": hour,
                          "count": count, "level": level})
            if count and (best is None or count > best["count"]):
                best = {"weekday": weekday, "hour": hour, "count": count}
    return {"range": range_key, "timezone": "Europe/Berlin", "weekdays": list(WEEKDAYS), "cells": cells,
            "max_cell": best,
            "peak_label": f"Meist: {WEEKDAYS[best['weekday']]} {best['hour']} Uhr" if best else None}


@dashboard_api.get("/monitoring/heatmap")
def monitoring_heatmap():
    range_key = _range_arg()
    return _json(_cached(("heatmap", range_key), lambda: _build_heatmap(range_key), _ttl(range_key)))


# ------------------------------------------------------------------ top
_NEWEST = "MAX(started_at || printf('%012d', 999999999999 - id))"   # newest play, lowest id on ties
_TOP_SQL = {
    # kind: (WHERE on plays, GROUP BY key, display name, newest play)
    "users": ("1", "user_key", "MAX(user_name)", "NULL"),
    "series": (f"{_KIND_SQL} = 'series'", f"TRIM(grandparent_title, {_WS})", f"TRIM(grandparent_title, {_WS})",
               _NEWEST),
    "movies": (f"{_KIND_SQL} = 'movie'", "COALESCE(NULLIF(title, ''), '?')", "COALESCE(NULLIF(title, ''), '?')",
               _NEWEST),
}


def _build_top_groups(range_key, kind):
    """Every group of ``kind`` ranked; the endpoint cuts the list at ``limit``."""
    _win, start_utc, end_utc, _prev = _period(range_key)
    cte, params = _plays_cte(start_utc, end_utc)
    where, key, name, newest = _TOP_SQL[kind]
    rows = _select(get_db(), cte + f"""
        SELECT {name} AS name, COUNT(*) AS plays, SUM(watch) AS ms, COUNT(DISTINCT user_key) AS users,
               {newest} AS newest
        FROM plays WHERE {where} GROUP BY {key}""", params)
    groups = []
    for row in rows:
        label = _person(row["name"], "unbekannt") if kind == "users" else row["name"]
        image = f"h{999999999999 - int(row['newest'][-12:])}" if row["newest"] else None
        groups.append({"name": _safe_text(label) or "?", "plays": row["plays"], "ms": row["ms"],
                       "users": row["users"], "image": image})
    groups.sort(key=lambda g: (-g["ms"], -g["plays"], g["name"]))
    return {"groups": groups}


@dashboard_api.get("/monitoring/top")
def monitoring_top():
    range_key = _range_arg()
    kind = (request.args.get("kind") or "users").strip().lower()
    if kind not in TOP_KINDS:
        return _bad_request("kind must be one of: " + ", ".join(TOP_KINDS))
    limit = _int_arg("limit", 10, 1, 50)
    base = _cached(("top", range_key, kind), lambda: _build_top_groups(range_key, kind), _ttl(range_key))
    ranked = base["groups"][:limit]
    leader = ranked[0]["ms"] if ranked else 0
    items = [{"rank": position, "name": g["name"], "plays": g["plays"], "hours": round(g["ms"] / 3_600_000, 1),
              "users": g["users"], "share_pct": _share(g["ms"], leader), "image_id": g["image"]}
             for position, g in enumerate(ranked, 1)]
    return _json({"range": range_key, "kind": kind, "limit": limit, "items": items,
                  "computed_at": base["computed_at"]})


# ------------------------------------------------------------------ geo
def _geo_for(ips):
    from core.monitoring.ip_location import load_ip_coordinates, parse_stream_ip
    clean = {}
    for ip in ips:
        parsed = parse_stream_ip(ip) if ip else None
        if parsed is not None:
            clean[str(parsed)] = None
    return load_ip_coordinates(list(clean)) if clean else {}


def _city(geo):
    """(city, country code, lat, lon) of a geo tuple or None; coordinates rounded to 2 decimals."""
    if not geo:
        return None
    (latitude, longitude), _label, city, _region, code = geo
    if not city or not code:
        return None
    return str(city), str(code), round(float(latitude), 2), round(float(longitude), 2)


@isolated_read_operation
def _live_rows(db, cutoff):
    return [dict(r) for r in db.query(
        """
        SELECT ms.id, ms.server_id, s.name AS server_name, ms.provider, ms.media_type, ms.title,
               ms.grandparent_title, ms.state, ms.progress_ms, ms.duration_ms, ms.is_transcode,
               ms.client_name, ms.client_product, ms.device, ms.ip, ms.raw_json, ms.media_user_id,
               ms.external_user_id,
               COALESCE(NULLIF(TRIM(vu.username), ''), NULLIF(TRIM(mu.username), ''),
                        NULLIF(TRIM(ms.external_user_id), '')) AS user_name
        FROM media_sessions ms
        JOIN servers s ON s.id = ms.server_id
        LEFT JOIN media_users mu ON mu.id = ms.media_user_id
        LEFT JOIN vodum_users vu ON vu.id = mu.vodum_user_id
        WHERE datetime(ms.last_seen_at) >= datetime(?) AND COALESCE(ms.missing_count, 0) = 0
          AND LOWER(COALESCE(ms.state, '')) <> 'stopped'
        ORDER BY ms.last_seen_at DESC, ms.id DESC
        """, (_sql_ts(cutoff),))]


@isolated_read_operation
def _resources(db, server_ids):
    from core.monitoring.resource_stats import load_server_resource_stats
    return load_server_resource_stats(db, server_ids)


def _raw(value):
    try:
        data = json.loads(value) if value else {}
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _season_episode(row, raw):
    if row["provider"] == "plex":
        attrs = raw.get("VideoOrTrack") or {}
        season, episode = attrs.get("parentIndex"), attrs.get("index")
    else:
        item = raw.get("NowPlayingItem") or {}
        season, episode = item.get("ParentIndexNumber"), item.get("IndexNumber")
    try:
        season, episode = int(season), int(episode)
    except (TypeError, ValueError):
        return None
    return f"S{season:02d}E{episode:02d}"


def _transcode_reason(row, raw):
    if not row["is_transcode"]:
        return None
    if row["provider"] == "jellyfin":
        reasons = (raw.get("TranscodingInfo") or {}).get("TranscodeReasons")
        if isinstance(reasons, list) and reasons:
            return _safe_text(", ".join(str(r) for r in reasons), 120)
        if isinstance(reasons, str) and reasons:
            return _safe_text(reasons, 120)
    computed = raw.get("Computed") or {}
    parts = [name for name, key in (("video", "videoDecision"), ("audio", "audioDecision"))
             if str(computed.get(key) or "").lower() == "transcode"]
    return " + ".join(parts) + " transcode" if parts else "transcode"


@dashboard_api.get("/monitoring/live")
def monitoring_live():
    now = _now()
    db = get_db()
    rows = _live_rows(db, now - timedelta(seconds=LIVE_WINDOW_SECONDS))
    geo = _geo_for(r["ip"] for r in rows)
    from core.monitoring.ip_location import parse_stream_ip
    sessions, per_server = [], {}
    for row in rows:
        raw = _raw(row["raw_json"])
        parsed = parse_stream_ip(row["ip"]) if row["ip"] else None
        place = _city(geo.get(str(parsed))) if parsed is not None else None
        duration = int(row["duration_ms"] or 0)
        position = int(row["progress_ms"] or 0)
        kind = _media_kind(row["media_type"], row["grandparent_title"])
        series = (row["grandparent_title"] or "").strip() or None
        sessions.append({
            "server": row["server_name"], "user": _person(row["user_name"], "unbekannt"), "media_type": kind,
            "title": _safe_text(series if kind == "series" and series else row["title"]),
            "series": _safe_text(series) if kind == "series" else None,
            "se": _season_episode(row, raw) if kind == "series" else None,
            "episode_title": _safe_text(row["title"]) if kind == "series" else None,
            "state": (row["state"] or "unknown").lower(),
            "play_method": "transcode" if row["is_transcode"] else "direct",
            "transcode_reason": _transcode_reason(row, raw),
            "client": _safe_text(row["client_product"] or row["client_name"], 80),
            "device": _safe_text(row["device"], 80),
            "city": place[0] if place else None, "country": place[1] if place else None,
            "progress_pct": min(100, max(0, round(100 * position / duration))) if duration else None,
            "position_s": position // 1000, "duration_s": duration // 1000,
            "remaining_s": max(0, (duration - position) // 1000) if duration else None,
            "image_id": f"s{row['id']}",
        })
        entry = per_server.setdefault(row["server_id"], {"server": row["server_name"], "live": 0, "direct": 0,
                                                         "transcode": 0})
        entry["live"] += 1
        entry["transcode" if row["is_transcode"] else "direct"] += 1
    resources = _resources(db, list(per_server))
    servers = []
    for server_id, entry in per_server.items():
        stats = resources.get(server_id) or {}
        entry["cpu_pct"] = stats.get("server_cpu_pct")
        entry["ram_pct"] = stats.get("server_ram_pct")
        servers.append(entry)
    servers.sort(key=lambda e: e["server"])
    return _json({
        "computed_at": _iso(now),
        "totals": {"live": len(sessions), "direct": sum(1 for s in sessions if s["play_method"] == "direct"),
                   "transcode": sum(1 for s in sessions if s["play_method"] == "transcode")},
        "servers": servers, "sessions": sessions,
    })


# ------------------------------------------------------------------ locations
def _build_locations(range_key):
    _win, start_utc, end_utc, _prev = _period(range_key)
    cte, params = _plays_cte(start_utc, end_utc)
    rows = _select(get_db(), cte + """
        SELECT ip, user_key, COUNT(*) AS n FROM plays WHERE ip IS NOT NULL AND ip <> ''
        GROUP BY ip, user_key""", params)
    counts = {}
    for row in rows:
        counts[row["ip"]] = counts.get(row["ip"], 0) + row["n"]
    top_ips = [ip for ip, _n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:MAX_GEO_IPS]]
    geo = _geo_for(top_ips)
    from core.monitoring.ip_location import parse_stream_ip

    def place_of(ip):
        parsed = parse_stream_ip(ip) if ip else None
        return _city(geo.get(str(parsed))) if parsed is not None else None
    cities = {}
    places = {}
    for row in rows:
        if row["ip"] not in places:
            places[row["ip"]] = place_of(row["ip"])
        place = places[row["ip"]]
        if place is None:
            continue
        cell = cities.setdefault(place[:2], {"city": place[0], "country": place[1], "lat": place[2],
                                             "lon": place[3], "users": set(), "sessions": 0, "live": False})
        cell["users"].add(row["user_key"])
        cell["sessions"] += row["n"]
    return {"range": range_key, "cities": cities}


@dashboard_api.get("/monitoring/locations")
def monitoring_locations():
    range_key = _range_arg()
    now = _now()
    live_ips = {r["ip"] for r in _live_rows(get_db(), now - timedelta(seconds=LIVE_WINDOW_SECONDS)) if r["ip"]}
    base = _cached(("locations", range_key), lambda: _build_locations(range_key), _ttl(range_key))
    live_places = {p[:2] for p in (_city(g) for g in _geo_for(live_ips).values()) if p}
    items = [{"city": c["city"], "country": c["country"], "lat": c["lat"], "lon": c["lon"],
              "users": len(c["users"]), "sessions": c["sessions"],
              "live": (c["city"], c["country"]) in live_places}
             for c in base["cities"].values()]
    items.sort(key=lambda c: (-c["sessions"], c["city"]))
    return _json({"range": range_key, "computed_at": base["computed_at"], "locations": items})



# ------------------------------------------------------------------ usage risk
@dashboard_api.get("/monitoring/usage-risk")
def monitoring_usage_risk():
    range_key = (request.args.get("range") or "30d").strip().lower()
    if range_key not in RANGES:
        return _bad_request("range must be one of: " + ", ".join(RANGES))
    period = {"7d": 7, "30d": 30, "180d": 180, "365d": 365, "all": 365}[range_key]
    from core.monitoring.precomputed_tabs import load_tab_snapshot
    payload, meta = load_tab_snapshot(get_db(), "usage_risk", {"period_days": period})
    report = (payload or {}).get("usage_risk_report") or {}
    accounts = []
    for row in report.get("rows") or []:
        evidence = row.get("evidence") or {}
        ips = evidence.get("ips") or []
        devices = sum(len(evidence.get(k) or []) for k in ("fixed_devices", "mobile_devices", "browser_devices"))
        networks = {".".join(str(ip).split(".")[:3]) if "." in str(ip) else str(ip).rsplit(":", 2)[0] for ip in ips}
        reasons = row.get("reasons") or ([row["main_reason"]] if row.get("main_reason") else [])
        accounts.append({
            "name": _person(row.get("username"), f"user-{row.get('vodum_user_id')}"),
            "level": RISK_LEVELS.get(str(row.get("risk_level") or "").lower(), "niedrig"),
            "score": row.get("risk_score"),
            "reasons": [t for t in (_safe_text(r, 200) for r in reasons) if t],
            "places": len(networks), "devices": devices, "ips": len(ips),
        })
    accounts.sort(key=lambda a: (-(a["score"] or 0), a["name"]))
    return _json({"range": range_key, "period_days": period, "ready": bool(meta["ready"]),
                  "stale": bool(meta["stale"]), "computed_at": _iso(meta["computed_at"]),
                  "accounts": accounts})


# ------------------------------------------------------------------ events
@isolated_read_operation
def _load_events(db, since, limit_rows):
    return [dict(r) for r in db.query(
        """
        SELECT e.id, e.server_id, s.name AS server_name, e.event_type, e.ts, e.session_key, e.media_key,
               e.title,
               COALESCE(NULLIF(TRIM(vu.username), ''), NULLIF(TRIM(mu.username), ''),
                        NULLIF(TRIM(e.external_user_id), '')) AS user_name
        FROM media_events e
        JOIN servers s ON s.id = e.server_id
        LEFT JOIN media_users mu ON mu.id = e.media_user_id
        LEFT JOIN vodum_users vu ON vu.id = mu.vodum_user_id
        WHERE datetime(e.ts) >= datetime(?) AND e.session_key IS NOT NULL
        ORDER BY e.ts DESC, e.id DESC LIMIT ?
        """, (_sql_ts(since), limit_rows))]


@dashboard_api.get("/monitoring/events")
def monitoring_events():
    limit = _int_arg("limit", 50, 1, 200)

    def build():
        rows = _load_events(get_db(), _now() - timedelta(days=7), 2000)
        sessions = {}
        for row in reversed(rows):          # oldest first
            key = (row["server_id"], row["session_key"], row["media_key"])
            item = sessions.setdefault(key, {
                "server": row["server_name"], "user": _person(row["user_name"], "unbekannt"),
                "title": _safe_text(row["title"]), "start": None, "pause": None, "pause_count": 0, "end": None,
                "last": None, "status": "playing"})
            stamp, kind = _iso(row["ts"]), str(row["event_type"] or "").lower()
            item["last"] = stamp
            if kind == "start" and item["start"] is None:
                item["start"] = stamp
            elif kind == "pause":
                item["pause"], item["status"] = stamp, "paused"
                item["pause_count"] += 1
            elif kind in ("resume", "start", "update", "heartbeat", "state_change"):
                item["status"] = "playing" if item["end"] is None else item["status"]
            elif kind == "stop":
                item["end"], item["status"] = stamp, "ended"
            if item["start"] is None and item["status"] != "ended":
                item["start"] = stamp
        ordered = sorted(sessions.values(), key=lambda s: s["last"] or "", reverse=True)
        return {"events": ordered}

    base = _cached(("events",), build)
    return _json({"computed_at": base["computed_at"], "events": base["events"][:limit]})


# ------------------------------------------------------------------ artwork
@isolated_read_operation
def _artwork_row(db, table, row_id):
    return db.query_one(
        f"""SELECT t.id, t.server_id, t.provider, t.media_key, t.media_type, t.raw_json, t.poster_ref_json,
                   LOWER(TRIM(s.type)) AS type, s.url, s.local_url, s.public_url, s.token, s.settings_json
            FROM {table} t JOIN servers s ON s.id = t.server_id WHERE t.id = ?""", (row_id,))


@dashboard_api.get("/monitoring/artwork/<image_id>")
def monitoring_artwork(image_id):
    match = re.fullmatch(r"([hs])(\d{1,12})", image_id or "")
    if not match:
        abort(404)
    width = _int_arg("w", 160, 32, 1000)
    row = _artwork_row(get_db(), "media_session_history" if match.group(1) == "h" else "media_sessions",
                       int(match.group(2)))
    if not row:
        abort(404)
    from core.monitoring.artwork import _load_ref_json, _is_valid_ref, extract_artwork_refs
    from core.monitoring.artwork_proxy import ArtworkProxyError, fetch_monitoring_artwork
    row = dict(row)
    ref = _load_ref_json(row.get("poster_ref_json"))
    if not _is_valid_ref(ref):
        ref = extract_artwork_refs(row).get("poster_ref") or {}
    if str(ref.get("provider") or "").lower() == "plex" and ref.get("path"):
        query = {"path": str(ref["path"])}
    elif ref.get("item_id"):
        query = {"item_id": str(ref["item_id"]), "image_type": str(ref.get("image_type") or "Primary"),
                 "w": str(width), "q": "80"}
    else:
        abort(404)
    try:
        result = fetch_monitoring_artwork(row, query)
    except ArtworkProxyError as exc:
        abort(exc.status_code)
    if result["kind"] == "content":
        return Response(result["content"], mimetype=result["content_type"])
    from flask import send_file
    return send_file(result["path"], mimetype=result["content_type"], conditional=True)
