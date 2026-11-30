"""Reference implementation of the monitoring statistics (the pre-SQL version).

Kept only for tests: it loads every play of the range into Python and computes
the metrics there, exactly like the fork's first implementation. The tests
compare its output with the SQL based endpoints.
"""
from __future__ import annotations

import bisect
from datetime import timedelta

from api.dashboard_monitoring import (
    MAX_GEO_IPS, RANGES, WEEKDAYS, _berlin, _berlin_midnight_utc, _bucket_index, _buckets, _city, _geo_for,
    _media_kind, _now, _parse, _person, _safe_text, _sql_ts, _window,
)
from db_manager import isolated_read_operation
from web.helpers import get_db


MAX_ROWS = 500_000


@isolated_read_operation
def _load_plays(db, start_utc, end_utc):
    """Distinct plays that started inside [start_utc, end_utc)."""
    rows = db.query(
        """
        SELECT h.id, h.server_id, s.name AS server_name, h.media_user_id, h.media_key, h.media_type,
               h.title, h.grandparent_title, h.started_at, h.stopped_at, h.watch_ms, h.duration_ms, h.ip,
               h.was_transcode,
               COALESCE(CASE WHEN vu.id IS NOT NULL THEN 'u' || vu.id END,
                        CASE WHEN mu.id IS NOT NULL THEN 'a' || mu.id END,
                        'x:' || COALESCE(h.external_user_id, '')) AS user_key,
               COALESCE(NULLIF(TRIM(vu.username), ''), NULLIF(TRIM(mu.username), ''),
                        NULLIF(TRIM(h.external_user_id), '')) AS user_name
        FROM media_session_history h
        JOIN servers s ON s.id = h.server_id
        LEFT JOIN media_users mu ON mu.id = h.media_user_id
        LEFT JOIN vodum_users vu ON vu.id = mu.vodum_user_id
        WHERE datetime(h.started_at) >= datetime(?) AND datetime(h.started_at) < datetime(?)
        ORDER BY h.started_at
        LIMIT ?
        """,
        (_sql_ts(start_utc), _sql_ts(end_utc), MAX_ROWS),
    )
    plays = {}
    for row in rows or []:
        started = _parse(row["started_at"])
        if started is None:
            continue
        stopped = _parse(row["stopped_at"]) or started
        watch = int(row["watch_ms"] or 0)
        duration = int(row["duration_ms"] or 0)
        if duration > 0:
            watch = min(watch, duration)
        key = (row["server_id"], row["media_user_id"], row["media_key"], started.strftime("%Y-%m-%d %H:%M"))
        play = {
            "id": row["id"], "server": row["server_name"], "user_key": row["user_key"],
            "user": _person(row["user_name"], "unbekannt"), "title": row["title"],
            "series": (row["grandparent_title"] or "").strip() or None,
            "kind": _media_kind(row["media_type"], row["grandparent_title"]),
            "started": started, "stopped": max(stopped, started), "watch_ms": watch,
            "ip": row["ip"], "media_key": row["media_key"], "server_id": row["server_id"],
        }
        if key not in plays or play["watch_ms"] > plays[key]["watch_ms"]:
            plays[key] = play
    return list(plays.values())


@isolated_read_operation
def _first_day(db):
    row = db.query_one("SELECT MIN(started_at) AS first FROM media_session_history")
    parsed = _parse(row["first"]) if row else None
    return _berlin(parsed).date() if parsed else None


def _period_plays(range_key):
    """(plays in the range, plays in the previous period or None, window dict)."""
    db = get_db()
    today = _berlin(_now()).date()
    first = _first_day(db) if RANGES[range_key] is None else None
    start, end, prev_start, prev_end = _window(range_key, today, first)
    start_utc = _berlin_midnight_utc(start)
    end_utc = _berlin_midnight_utc(end + timedelta(days=1))
    current = _load_plays(db, start_utc, end_utc)
    previous = None
    if prev_start is not None:
        previous = _load_plays(db, _berlin_midnight_utc(prev_start), start_utc)
    return current, previous, {"start": start, "end": end, "prev_start": prev_start, "prev_end": prev_end}


def _peak_concurrent(plays, buckets_of=None):
    """Highest number of overlapping plays (overall, or per bucket via ``buckets_of``)."""
    events = []
    for play in plays:
        end = max(play["stopped"], play["started"] + timedelta(milliseconds=play["watch_ms"]))
        events.append((play["started"], 1, play))
        events.append((end, -1, play))
    events.sort(key=lambda item: (item[0], item[1]))
    running, peak, per_bucket = 0, 0, {}
    for moment, delta, play in events:
        running += delta
        if delta == 1:
            peak = max(peak, running)
            if buckets_of is not None:
                slot = buckets_of(moment)
                per_bucket[slot] = max(per_bucket.get(slot, 0), running)
    return peak, per_bucket


def _metrics(plays, buckets_of=None, n_buckets=0):
    users = {p["user_key"] for p in plays}
    watch_ms = sum(p["watch_ms"] for p in plays)
    peak, per_bucket = _peak_concurrent(plays, buckets_of)
    series = {name: [0] * n_buckets for name in ("active_users", "sessions", "watch_hours", "avg_session_minutes",
                                                  "peak_concurrent")}
    if buckets_of is not None:
        grouped = {}
        for play in plays:
            grouped.setdefault(buckets_of(play["started"]), []).append(play)
        for slot, items in grouped.items():
            ms = sum(p["watch_ms"] for p in items)
            series["active_users"][slot] = len({p["user_key"] for p in items})
            series["sessions"][slot] = len(items)
            series["watch_hours"][slot] = round(ms / 3_600_000, 1)
            series["avg_session_minutes"][slot] = round(ms / len(items) / 60_000, 1)
            series["peak_concurrent"][slot] = per_bucket.get(slot, 0)
    return {
        "active_users": len(users), "sessions": len(plays), "watch_hours": round(watch_ms / 3_600_000, 1),
        "avg_session_minutes": round(watch_ms / len(plays) / 60_000, 1) if plays else 0.0,
        "peak_concurrent": peak,
    }, series


def _change_pct(current, previous):
    if previous is None or not previous:
        return None
    return round((current - previous) / previous * 100, 1)


def _share(value, leader):
    return round(value / leader * 100) if leader else 0


def overview(range_key):
    current, previous, win = _period_plays(range_key)
    buckets = _buckets(range_key, win["start"], win["end"])
    index = _bucket_index(buckets)
    to_slot = lambda moment: index.get(_berlin(moment).date(), len(buckets) - 1)  # noqa: E731
    now_metrics, spark = _metrics(current, to_slot, len(buckets))
    prev_metrics = _metrics(previous)[0] if previous is not None else None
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


def activity(range_key):
    current, _previous, win = _period_plays(range_key)
    buckets = _buckets(range_key, win["start"], win["end"])
    index = _bucket_index(buckets)
    rows = [{"key": b["key"], "label": b["label"], "start": b["start"].isoformat(),
             "partial": b["partial"], "sessions": 0, "watch_hours": 0.0, "by_server": {}, "by_media_type": {}}
            for b in buckets]
    for play in current:
        row = rows[index.get(_berlin(play["started"]).date(), len(rows) - 1)]
        hours = play["watch_ms"] / 3_600_000
        row["sessions"] += 1
        row["watch_hours"] += hours
        for group, name in (("by_server", play["server"]), ("by_media_type", play["kind"])):
            cell = row[group].setdefault(name, {"sessions": 0, "watch_hours": 0.0})
            cell["sessions"] += 1
            cell["watch_hours"] += hours
    for row in rows:
        row["watch_hours"] = round(row["watch_hours"], 2)
        for group in ("by_server", "by_media_type"):
            row[group] = [{"name": name, "sessions": cell["sessions"], "watch_hours": round(cell["watch_hours"], 2)}
                          for name, cell in sorted(row[group].items())]
    return {"range": range_key, "granularity": "week" if rows and "-W" in rows[0]["key"] else "day",
            "partial": any(r["partial"] for r in rows), "buckets": rows,
            "servers": sorted({p["server"] for p in current}),
            "media_types": sorted({p["kind"] for p in current})}


def heatmap(range_key):
    current, _previous, _win = _period_plays(range_key)
    grid = [[0] * 24 for _ in range(7)]
    for play in current:
        local = _berlin(play["started"])
        grid[local.weekday()][local.hour] += 1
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


def top(range_key, kind, limit):
    current, _previous, _win = _period_plays(range_key)
    groups = {}
    for play in current:
        if kind == "users":
            name, key = play["user"], play["user_key"]
        elif kind == "series":
            if play["kind"] != "series":
                continue
            name = key = play["series"]
        else:
            if play["kind"] != "movie":
                continue
            name = key = play["title"] or "?"
        group = groups.setdefault(key, {"name": _safe_text(name) or "?", "plays": 0, "ms": 0, "users": set(),
                                        "image": None, "last": None})
        group["plays"] += 1
        group["ms"] += play["watch_ms"]
        group["users"].add(play["user_key"])
        if kind != "users" and (group["last"] is None or play["started"] > group["last"]):
            group["last"], group["image"] = play["started"], f"h{play['id']}"
    ranked = sorted(groups.values(), key=lambda g: (-g["ms"], -g["plays"], g["name"]))[:limit]
    leader = ranked[0]["ms"] if ranked else 0
    items = [{"rank": position, "name": g["name"], "plays": g["plays"], "hours": round(g["ms"] / 3_600_000, 1),
              "users": len(g["users"]), "share_pct": _share(g["ms"], leader), "image_id": g["image"]}
             for position, g in enumerate(ranked, 1)]
    return {"range": range_key, "kind": kind, "limit": limit, "items": items}


def locations_base(range_key):
    current, _previous, _win = _period_plays(range_key)
    counts = {}
    for play in current:
        if play["ip"]:
            counts[play["ip"]] = counts.get(play["ip"], 0) + 1
    top_ips = [ip for ip, _n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:MAX_GEO_IPS]]
    geo = _geo_for(top_ips)
    from core.monitoring.ip_location import parse_stream_ip

    def place_of(ip):
        parsed = parse_stream_ip(ip) if ip else None
        return _city(geo.get(str(parsed))) if parsed is not None else None
    cities = {}
    for play in current:
        place = place_of(play["ip"])
        if place is None:
            continue
        cell = cities.setdefault(place[:2], {"city": place[0], "country": place[1], "lat": place[2],
                                             "lon": place[3], "users": set(), "sessions": 0, "live": False})
        cell["users"].add(play["user_key"])
        cell["sessions"] += 1
    return {"range": range_key, "cities": cities}


