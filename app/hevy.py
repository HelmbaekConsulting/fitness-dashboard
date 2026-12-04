# Hevy sync via Hevy's public API (https://api.hevyapp.com/docs), which comes with Hevy Pro. The key is a per-account
# UUID sent as the "api-key" header. The owner's is HEVY_API_KEY in .env; friends paste theirs on the Setup page (kv
# 'hevy_api_key', which also wins over .env for the owner).
#
# Each workout is kept whole in hevy_workouts, the way raw API responses are kept for Garmin and Withings. Its sets and
# the session row are then rebuilt from there for the days it touches, so an edited or deleted workout in Hevy, or a
# changed exercise-name choice on Setup, never leaves stale rows behind. The first sync reads every workout; after that
# the change feed (/v1/workouts/events) returns only what was saved, edited or deleted since the last sync.
import json
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone

import requests

from . import db, names
from .config import DB_PATH, HEVY_API_KEY

BASE = 'https://api.hevyapp.com/v1'
PAUSE = 0.5  # seconds between calls; Hevy publishes no rate limit
PAGE = 10  # the largest page Hevy allows for workouts
OVERLAP = timedelta(minutes=10)  # the change feed is read from a little before the last sync, in case clocks differ


def api_key():
    return db.kv_get('hevy_api_key') or (HEVY_API_KEY if db.current.get() == DB_PATH else '')


def has_key():
    return bool(api_key())


def _get(key, path, params=None):
    r = requests.get(BASE + path, headers={'api-key': key, 'accept': 'application/json'}, params=params, timeout=60)
    time.sleep(PAUSE)
    if r.status_code in (401, 403):
        raise RuntimeError(f'Hevy refused the API key (HTTP {r.status_code}); check that Hevy Pro is active and the key is current')
    r.raise_for_status()
    return r.json()


def check_key(key):
    """One call, to tell a wrong key straight away when it's pasted on the Setup page."""
    r = requests.get(BASE + '/user/info', headers={'api-key': key, 'accept': 'application/json'}, timeout=30)
    return r.status_code == 200


def _ts(iso):
    if not iso:
        return None
    t = datetime.fromisoformat(str(iso).replace('Z', '+00:00'))
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def _day(w):
    """The workout's day in the container's time zone (TZ), like Jefit's and Garmin's days."""
    return _ts(w['start_time']).astimezone().date().isoformat()


def store(con, w):
    """Keeps one workout; returns the days whose sets need rebuilding (its old day too, if it moved)."""
    days = {_day(w)}
    old = con.execute('SELECT day FROM hevy_workouts WHERE id=?', (w['id'],)).fetchone()
    if old:
        days.add(old['day'])
    con.execute('INSERT OR REPLACE INTO hevy_workouts VALUES (?,?,?,?,?)',
                (w['id'], _day(w), int(_ts(w['start_time']).timestamp()), w.get('updated_at') or '', json.dumps(w)))
    return days


def forget(con, workout_id):
    old = con.execute('SELECT day FROM hevy_workouts WHERE id=?', (workout_id,)).fetchone()
    con.execute('DELETE FROM hevy_workouts WHERE id=?', (workout_id,))
    return {old['day']} if old else set()


def counted(s):
    """Sets that count: everything but warm-ups, with reps (timed and distance sets have none)."""
    return (s.get('type') or 'normal') != 'warmup' and s.get('reps') not in (None, 0)


def rebuild(con, days):
    """Rewrites the Hevy sets and sessions of these days from the stored workouts."""
    resolve = names.resolver(con)
    for day in sorted(d for d in days if d):
        con.execute("DELETE FROM sets WHERE source = 'hevy' AND day = ?", (day,))
        con.execute("DELETE FROM workouts WHERE source = 'hevy' AND day = ?", (day,))
        ws = [json.loads(r['json']) for r in con.execute('SELECT json FROM hevy_workouts WHERE day=? ORDER BY start_ts', (day,))]
        rows, sessions = [], []
        for w in ws:
            sid = f'hevy-{w["id"]}'
            start, end = _ts(w['start_time']), _ts(w.get('end_time'))
            volume, n_ex = 0.0, 0
            for i, e in enumerate(w.get('exercises') or []):
                sets = [s for s in (e.get('sets') or []) if counted(s)]
                if not sets:
                    continue
                n_ex += 1
                name = resolve(e.get('title'))
                for s in sets:
                    kg = float(s.get('weight_kg') or 0)
                    volume += kg * s['reps']
                    rows.append((day, name, round(kg, 2), int(s['reps']), e.get('exercise_template_id'), sid,
                                 int(start.timestamp()) + i))
            sessions.append((sid, day, int(start.timestamp()), int(end.timestamp()) if end else None,
                             (end - start).total_seconds() if end else None, round(volume, 1), n_ex))
        # The same lifts from a Hevy CSV imported earlier would count twice: Hevy's own data replaces them.
        for name in {r[1] for r in rows}:
            con.execute("DELETE FROM sets WHERE source = 'csv' AND day = ? AND exercise = ?", (day, name))
        # Set numbers carry on after any other app's sets of the same lift that day, so nothing is overwritten.
        nxt = {}
        for day_, name, kg, reps, eid, sid, log_ts in rows:
            if name not in nxt:
                nxt[name] = (con.execute('SELECT MAX(set_no) FROM sets WHERE day=? AND exercise=?', (day_, name)).fetchone()[0] or 0)
            nxt[name] += 1
            con.execute('INSERT INTO sets (day, exercise, set_no, weight_kg, reps, source_file, eid, session, log_ts, source) '
                        "VALUES (?,?,?,?,?,'Hevy',?,?,?,'hevy')", (day_, name, nxt[name], kg, reps, eid, sid, log_ts))
        con.executemany("INSERT OR REPLACE INTO workouts VALUES (?,?,?,?,?,?,?,'hevy')", sessions)


def rebuild_all():
    """After the exercise-name choices change on Setup."""
    with db.tx() as con:
        rebuild(con, {r['day'] for r in con.execute('SELECT DISTINCT day FROM hevy_workouts')})


def exercise_names():
    """Every Hevy exercise name seen, with the name its sets are stored under and how many sets: for Setup."""
    with db.connect() as con:
        resolve = names.resolver(con)
        seen = defaultdict(int)
        for r in con.execute('SELECT json FROM hevy_workouts'):
            for e in json.loads(r['json']).get('exercises') or []:
                seen[e.get('title') or ''] += sum(1 for s in e.get('sets') or [] if counted(s))
        others = [r['exercise'] for r in con.execute(
            "SELECT exercise FROM sets WHERE COALESCE(source, '') <> 'hevy' GROUP BY exercise ORDER BY COUNT(*) DESC")]
    return [{'title': t, 'stored_as': resolve(t), 'sets': n} for t, n in sorted(seen.items()) if t and n], others


def summary():
    with db.connect() as con:
        row = con.execute("SELECT COUNT(*) AS n, MAX(day) AS last FROM hevy_workouts").fetchone()
    return {'workouts': row['n'], 'last': row['last']}


def sync():
    """Only runs that changed something, the first one and failures go into the sync log: the 30-minute checks would
    otherwise push Garmin and Withings out of the recent runs on Setup. kv 'hevy_checked' holds the last check."""
    if not has_key():
        return
    key = api_key()
    started = datetime.now(timezone.utc)
    since = db.kv_get('hevy_since')
    try:
        days, n_saved, n_deleted = set(), 0, 0
        page = 1
        while True:
            if since:
                data = _get(key, '/workouts/events', {'page': page, 'pageSize': PAGE, 'since': since})
                items = data.get('events') or []
            else:
                data = _get(key, '/workouts', {'page': page, 'pageSize': PAGE})
                items = [{'type': 'updated', 'workout': w} for w in data.get('workouts') or []]
            with db.tx() as con:
                for ev in items:
                    if ev.get('type') == 'deleted':
                        days |= forget(con, ev.get('id'))
                        n_deleted += 1
                    elif ev.get('workout'):
                        days |= store(con, ev['workout'])
                        n_saved += 1
            if page >= (data.get('page_count') or 1) or not items:
                break
            page += 1
        if days:
            with db.tx() as con:
                rebuild(con, days)
    except Exception as e:
        # The same failure is logged again only after six hours, not on every 30-minute check.
        msg, now = f'{type(e).__name__}: {e}', datetime.now()
        prev = db.kv_get('hevy_error') or {}
        if prev.get('msg') != msg or prev.get('at', '') < (now - timedelta(hours=6)).isoformat():
            db.log_end(db.log_start('hevy'), 'error', msg)
            db.kv_set('hevy_error', {'msg': msg, 'at': now.isoformat(timespec='seconds')})
        raise
    db.kv_del('hevy_error')
    db.kv_set('hevy_since', (started - OVERLAP).isoformat().replace('+00:00', 'Z'))
    db.kv_set('hevy_checked', datetime.now().isoformat(timespec='seconds'))
    if not since or n_saved or n_deleted:
        what = 'all workouts' if not since else 'changes'
        db.log_end(db.log_start('hevy'), 'ok', f'{what}: {n_saved} saved, {n_deleted} deleted, {len(days)} days rebuilt')
