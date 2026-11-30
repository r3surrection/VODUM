"""SQL aggregation of the monitoring endpoints must equal the former Python implementation.

Synthetic data only. Covers duplicate plays (same start minute), watch time above duration,
DST changes (Berlin), week buckets and several users/servers. Also tests TTL and key locks.
"""
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest

import test_dashboard_api as base
from test_dashboard_api import env, get  # noqa: F401
from api import dashboard_monitoring as mon
from core.monitoring import ip_location

import legacy_monitoring_reference as legacy

BERLIN = ((52.5234, 13.4112), "Berlin, DE", "Berlin", "Berlin", "DE")
MUNICH = ((48.1371, 11.5754), "Munich, DE", "Munich", "Bavaria", "DE")
GEO = {"203.0.113.5": BERLIN, "198.51.100.7": MUNICH}
NOW = base.dashboard._now


def _plays():
    """Deterministic pseudo-random plays over ~14 months, with edge cases."""
    now = NOW().astimezone(timezone.utc).replace(second=0, microsecond=0, tzinfo=None) \
        if NOW().tzinfo else NOW().replace(second=0, microsecond=0)
    rows = []
    seed = 7
    for i in range(420):
        seed = (seed * 1103515245 + 12345) % (2 ** 31)
        back = seed % (60 * 24 * 420)               # minutes back, up to 420 days
        started = now - timedelta(minutes=back)
        seed = (seed * 1103515245 + 12345) % (2 ** 31)
        dur = 600_000 + (seed % 7_000_000)
        watch = int(dur * ((seed >> 3) % 130) / 100)  # may exceed duration
        kind = ("movie", "episode", "episode")[i % 3]
        rows.append((1 + i % 2, 1 + i % 3, f"k{i % 40}", kind, f"Title {i % 25}",
                     f"Show {i % 6}" if kind == "episode" else None,
                     started.strftime("%Y-%m-%d %H:%M:%S"),
                     (started + timedelta(milliseconds=watch)).strftime("%Y-%m-%d %H:%M:%S"),
                     dur, watch, ("203.0.113.5", "198.51.100.7", None, "192.0.2.9")[i % 4]))
    # exact duplicates inside one start minute (different seconds, longer watch wins)
    for sec, w in ((5, 1_000_000), (40, 3_000_000), (41, 3_000_000)):
        rows.append((1, 1, "dup", "movie", "Dup", None, f"{now:%Y-%m-%d} 00:10:{sec:02d}",
                     f"{now:%Y-%m-%d} 00:50:00", 4_000_000, w, "203.0.113.5"))
    # Unicode whitespace around media type / series (Python strip() and SQL TRIM must classify alike)
    odd = (("track ", None), ("	track ", None), ("movie ", None), ("movie", "  	"),
           ("episode", "Spaced Show "), ("episode", " Spaced Show"), ("episode", "Spaced Show"),
           ("episode", " "), ("video", None), ("FILM　", None))
    for i, (mtype, series) in enumerate(odd):
        moment = now - timedelta(days=3, minutes=7 * i)
        rows.append((1, 1 + i % 3, f"ws{i}", mtype, f"Spacey {i % 3}", series, moment.strftime("%Y-%m-%d %H:%M:%S"),
                     (moment + timedelta(milliseconds=600_000)).strftime("%Y-%m-%d %H:%M:%S"), 900_000, 600_000,
                     "203.0.113.5"))
    # Berlin plays around both DST switches (UTC 01:00 on the last Sunday of March / October) and around
    # Berlin midnight, which moves between 22:00 and 23:00 UTC; stopped_at always matches watch_ms
    for year in (now.year - 1, now.year):
        for month in (3, 10):
            sunday = max(d for d in range(25, 32) if datetime(year, month, d).weekday() == 6)
            for offset in (-1, 0, 1):
                day = datetime(year, month, sunday) + timedelta(days=offset)
                for hour, minute in ((0, 30), (0, 59), (1, 0), (1, 1), (1, 30), (21, 59), (22, 0), (22, 59),
                                     (23, 0), (23, 30)):
                    moment = day.replace(hour=hour, minute=minute)
                    watch = 1_800_000 if (hour, minute) == (0, 59) else 500_000   # one play spans the switch
                    rows.append((1, 2, f"dst{moment:%Y%m%d%H%M}", "movie", f"DST {year}-{month}", None,
                                 f"{moment:%Y-%m-%d %H:%M:%S}",
                                 f"{moment + timedelta(milliseconds=watch):%Y-%m-%d %H:%M:%S}", 1_800_000, watch,
                                 "198.51.100.7"))
    return rows


@pytest.fixture()
def client(env, monkeypatch):
    conn = sqlite3.connect(env.config["DATABASE"])
    for server, user, key, mtype, title, series, start, stop, dur, watch, ip in _plays():
        conn.execute(
            "INSERT INTO media_session_history(server_id,provider,session_key,media_key,media_user_id,media_type,title,"
            "grandparent_title,started_at,stopped_at,duration_ms,watch_ms,ip) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (server, "plex", f"s-{key}-{start}", key, user, mtype, title, series, start, stop, dur, watch, ip))
    conn.commit()
    conn.close()
    mon._cache.clear()
    monkeypatch.setattr(ip_location, "load_ip_coordinates", lambda ips: {ip: GEO[ip] for ip in ips if ip in GEO})
    monkeypatch.setattr(mon, "_now", NOW)
    return env


def _strip(value):
    if isinstance(value, dict):
        return {k: _strip(v) for k, v in value.items() if k not in ("computed_at", "generated_at")}
    if isinstance(value, list):
        return [_strip(v) for v in value]
    return value


def _call(client, path):
    response = get(client.test_client(), path)
    assert response.status_code == 200, response.get_data(as_text=True)
    return _strip(response.get_json())


RANGES = ["7d", "30d", "180d", "365d", "all"]


@pytest.mark.parametrize("range_key", RANGES)
def test_overview_equals_reference(client, range_key):
    with client.test_request_context():
        expected = legacy.overview(range_key)
    assert _call(client, f"/monitoring/overview?range={range_key}") == _strip(expected)


@pytest.mark.parametrize("range_key", RANGES)
def test_activity_equals_reference(client, range_key):
    with client.test_request_context():
        expected = legacy.activity(range_key)
    assert _call(client, f"/monitoring/activity?range={range_key}") == _strip(expected)


@pytest.mark.parametrize("range_key", RANGES)
def test_heatmap_equals_reference(client, range_key):
    with client.test_request_context():
        expected = legacy.heatmap(range_key)
    assert _call(client, f"/monitoring/heatmap?range={range_key}") == _strip(expected)


@pytest.mark.parametrize("kind", ["users", "series", "movies"])
@pytest.mark.parametrize("range_key", RANGES)
def test_top_equals_reference(client, range_key, kind):
    with client.test_request_context():
        expected = legacy.top(range_key, kind, 10)
    assert _call(client, f"/monitoring/top?range={range_key}&kind={kind}") == _strip(expected)


@pytest.mark.parametrize("range_key", RANGES)
def test_locations_equal_reference(client, range_key):
    with client.test_request_context():
        base_data = legacy.locations_base(range_key)
    expected = sorted(((c["city"], c["country"], len(c["users"]), c["sessions"])
                       for c in base_data["cities"].values()))
    got = _call(client, f"/monitoring/locations?range={range_key}")
    assert sorted((c["city"], c["country"], c["users"], c["sessions"]) for c in got["locations"]) == expected


def test_dst_and_whitespace_rows_are_really_in_the_data(client):
    """Guards the fixture: the edge cases must be inside the compared windows."""
    rows = sqlite3.connect(client.config["DATABASE"]).execute(
        "SELECT started_at, stopped_at, watch_ms FROM media_session_history WHERE media_key LIKE 'dst%'").fetchall()
    assert len(rows) >= 100
    for started, stopped, watch in rows:
        delta = datetime.fromisoformat(stopped) - datetime.fromisoformat(started)
        assert delta == timedelta(milliseconds=watch)
    in_all = _call(client, "/monitoring/activity?range=all")
    assert sum(b["sessions"] for b in in_all["buckets"]) >= len(rows)


def test_whitespace_kinds_match_reference(client):
    with client.test_request_context():
        expected = legacy.activity("30d")
    got = _call(client, "/monitoring/activity?range=30d")
    assert got["media_types"] == expected["media_types"] and "music" in got["media_types"]


# ------------------------------------------------------------------ cache behaviour

def test_long_ranges_get_long_ttl():
    assert mon._ttl("7d") == mon.CACHE_TTL
    assert mon._ttl("30d") == mon.CACHE_TTL
    for key in ("180d", "365d", "all"):
        assert mon._ttl(key) == mon.LONG_CACHE_TTL > mon.CACHE_TTL


def test_parallel_requests_build_once(client):
    calls = []

    def builder():
        calls.append(1)
        time.sleep(0.2)
        return {"v": 1}

    results = []
    threads = [threading.Thread(target=lambda: results.append(mon._cached(("t", "x"), builder, 60)))
               for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(calls) == 1 and len(results) == 6 and all(r["v"] == 1 for r in results)


def test_expired_entry_is_rebuilt(client):
    calls = []
    mon._cached(("t", "y"), lambda: calls.append(1) or {}, 0)
    mon._cached(("t", "y"), lambda: calls.append(1) or {}, 0)
    assert len(calls) == 2
