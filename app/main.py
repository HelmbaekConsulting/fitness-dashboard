# Web app: one page per area, every page filtered by the date range in the query string (?range=90d or ?from=&to=).
# Every request reads one person's database: yours at home, whoever Cloudflare Access logged in from outside (gate).
import base64
import hashlib
import html
import secrets
from contextlib import asynccontextmanager
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import urlencode

import requests
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from starlette.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import (activity, db, figure, garmin, hevy, icons, imports, insights, jobs, movement, muscles, performance, sleep, today,
               users, withings)
from . import queries as q
from .config import (CF_ACCESS_AUD, CF_ACCESS_TEAM, DASHBOARD_PASSWORD, HEVY_EVERY, IMPORT_DIR, OWNER_EMAIL, PUBLIC_URL,
                     SYNC_TIME, WITHINGS_REDIRECT_URI)

BASE = Path(__file__).parent
templates = Jinja2Templates(directory=BASE / 'templates')
templates.env.filters['dmy'] = lambda iso: f'{iso[8:10]}/{iso[5:7]}/{iso[:4]}' if iso else ''
templates.env.globals['icon'] = icons.icon
# Static links carry a hash of the files (?v=), so browsers fetch new styles and scripts after an update.
templates.env.globals['v'] = hashlib.sha1(b''.join(p.read_bytes() for p in sorted((BASE / 'static').iterdir()) if p.is_file())).hexdigest()[:10]

RANGES = [('30d', '30 days', 30), ('90d', '90 days', 90), ('6m', '6 months', 182), ('1y', '1 year', 365),
          ('3y', '3 years', 1095), ('all', 'All', None)]
# key, label, path, icon. Phones show the first four in the tab bar and the rest under More.
PAGES = [('today', 'Today', '/', 'sun'), ('body', 'Body', '/body', 'scale'), ('training', 'Training', '/training', 'flame'),
         ('recovery', 'Recovery', '/recovery', 'heart'), ('movement', 'Movement', '/movement', 'walk'),
         ('performance', 'Performance', '/performance', 'trophy'), ('muscles', 'Muscles', '/muscles', 'figure'),
         ('progress', 'Training vs body', '/progress', 'trend'), ('nutrition', 'Nutrition', '/nutrition', 'utensils'),
         ('strength', 'Strength', '/strength', 'dumbbell'), ('setup', 'Setup', '/setup', 'gear')]
# The sidebar, in groups with a little space between them: today, the body, what you do, how you recover and eat.
SIDEBAR = [['today'], ['body', 'muscles', 'progress'], ['movement', 'training', 'performance', 'strength'], ['recovery', 'nutrition']]
# The owner's admin page, after Setup in the menus.
ADMIN = ('admin', 'People', '/admin', 'users')
REFUSED = ('<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, '
           'initial-scale=1"><title>Fitness</title><link rel="stylesheet" href="/static/app.css"></head><body>'
           '<main class="content"><p class="flash">{}</p></main></body></html>')


@asynccontextmanager
async def lifespan(app):
    users.init()
    for user in users.everyone():
        with db.using(user.db_path):
            db.init()
            withings.reextract()
            garmin.reextract()
    sched = jobs.start_scheduler()
    yield
    sched.shutdown(wait=False)


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None)
app.mount('/static', StaticFiles(directory=BASE / 'static'), name='static')


def password_ok(request):
    auth = request.headers.get('authorization', '')
    if not auth.startswith('Basic '):
        return False
    try:
        _, _, pw = base64.b64decode(auth[6:]).decode().partition(':')
        return secrets.compare_digest(pw, DASHBOARD_PASSWORD)
    except Exception:
        return False


@app.middleware('http')
async def gate(request: Request, call_next):
    """Through Cloudflare: whoever Access logged in, checked by its signed token. At home: the owner, behind
    DASHBOARD_PASSWORD if set. The rest of the request then reads and writes that person's database."""
    if request.url.path.startswith('/static/'):
        return await call_next(request)
    outside = users.via_cloudflare(request.headers)
    if outside:
        user, why = await run_in_threadpool(users.from_access, request.headers, request.cookies)
        if not user:
            return HTMLResponse(REFUSED.format(html.escape(why)), 403)
    else:
        if DASHBOARD_PASSWORD and request.url.path != '/withings/callback' and not password_ok(request):
            return Response('Login required', 401, {'WWW-Authenticate': 'Basic realm="Fitness"'})
        user = users.OWNER
    request.state.user, request.state.outside = user, outside
    with db.using(user.db_path):
        return await call_next(request)


def parse_range(request):
    p = request.query_params
    today = date.today()
    try:
        if not p.get('range') and (p.get('from') or p.get('to')):
            start = date.fromisoformat(p['from']) if p.get('from') else q.first_day()
            end = date.fromisoformat(p['to']) if p.get('to') else today
            return 'custom', min(start, end), max(start, end)
    except ValueError:
        pass
    key = p.get('range', '90d')
    for k, _, days in RANGES:
        if k == key:
            return k, (q.first_day() if days is None else today - timedelta(days=days - 1)), today
    return '90d', today - timedelta(days=89), today


def series(label, data, slot=1, style='line'):
    return {'label': label, 'slot': slot, 'style': style, 'data': [[d, round(v, 2)] for d, v in data]}


def trend(label, data, slot=1):
    """Daily readings as faint dots plus their 7-day average as the line."""
    return [{**series(label, data, slot, 'dots'), 'legend': False}, series(f'{label}, 7-day avg', q.rolling(data), slot, 'line')]


def weight_trend(start, end):
    return [{**series('Weigh-ins', q.daily('weight_kg', start, end), 1, 'dots'), 'legend': False},
            series('Trend weight', insights.trend_weight(start, end), 1, 'line')]


def chart(cid, title, unit, ser, note='', kind='line', stacked=False, zero=False, span=None):
    """span=(start, end) pins the x axis, so charts stacked above each other line up."""
    c = {'id': cid, 'title': title, 'unit': unit, 'series': ser, 'note': note, 'kind': kind, 'stacked': stacked,
         'zero': zero, 'empty': not any(s['data'] for s in ser)}
    if span:
        c['xmin'], c['xmax'] = span[0].isoformat(), span[1].isoformat()
    return c


def tile(label, value, unit='', fmt='{:.1f}', delta=None, better=None, note=''):
    """better='up'/'down' colours the change; None leaves it neutral."""
    t = {'label': label, 'value': None if value is None else fmt.format(value), 'unit': unit, 'note': note}
    if delta is not None and value is not None:
        shown = fmt.format(abs(delta))
        zero = not any(ch in '123456789' for ch in shown)
        t['delta'] = ('±' if zero else '+' if delta > 0 else '−') + shown
        t['tone'] = '' if better is None or zero else ('good' if (delta > 0) == (better == 'up') else 'bad')
    return t


def change(metric, start, end):
    pts = q.daily(metric, start, end)
    if not pts:
        return None, None
    return pts[-1][1], (pts[-1][1] - pts[0][1] if len(pts) > 1 else None)


def avg_change(points_now, points_before):
    now, before = q.avg(points_now), q.avg(points_before)
    return now, (now - before if now is not None and before is not None else None)


def toggle(request, key, options, current):
    """Links that switch one query parameter and keep the rest (date range, exercise)."""
    out = []
    for value, label in options:
        params = dict(request.query_params)
        params[key] = value
        out.append({'label': label, 'href': '?' + urlencode(params), 'on': value == current})
    return {'key': key, 'value': current, 'options': out}


def sync_badge():
    """The sidebar's sync line: state, and when the newest run started."""
    s = q.last_sync()
    if not s:
        return {'state': 'none', 'title': 'Not synced yet', 'when': 'Connect Garmin and Withings in Setup'}
    when = s['started']
    day = 'today' if when[:10] == date.today().isoformat() else f'on {when[8:10]}/{when[5:7]}'
    title = {'running': 'Syncing…', 'ok': 'Up to date', 'error': 'Sync problem'}[s['state']]
    if s['state'] == 'ok' and when[:10] < (date.today() - timedelta(days=1)).isoformat():
        title, s['state'] = 'Not synced lately', 'error'
    return {'state': s['state'], 'title': title, 'when': f'Synced {day} at {when[11:16]}'}


def render(request, page, ctx, template='page.html'):
    rng, start, end = ctx.pop('_range')
    by_key = {p[0]: p for p in PAGES}
    return templates.TemplateResponse(request, template, {
        'page': page, 'pages': PAGES, 'sidebar': [[by_key[k] for k in group] for group in SIDEBAR],
        'ranges': RANGES, 'range': rng, 'start': start.isoformat(), 'end': end.isoformat(),
        'user': request.state.user, 'admin': ADMIN if request.state.user.is_owner else None,
        'query': urlencode([(k, v) for k, v in request.query_params.multi_items() if k not in ('msg', 'invited')]),
        'sync': sync_badge(), **ctx})


# ---- Figures ---------------------------------------------------------------------------------------------------

def muscle_panel(vol, mode, title, note=''):
    def paint(m, seg):
        if seg == 'head':
            return 'head', ''
        if not m:
            return '', ''
        v = vol[m]
        if mode == 'recency':
            when = 'never' if v['days_since'] is None else 'today' if v['days_since'] == 0 else f'{v["days_since"]} days ago'
            return insights.recency_class(v['days_since']), f'{v["label"]}: last trained {when}'
        return insights.volume_class(v['per_week']), f'{v["label"]}: {v["per_week"]:.1f} sets/week'
    legend = insights.RECENCY_LEGEND if mode == 'recency' else insights.VOLUME_LEGEND
    return {'title': title, 'note': note, 'svgs': [figure.svg('front', paint, title), figure.svg('back', paint, title)],
            'legend': legend, 'legend_title': 'Last trained' if mode == 'recency' else 'Sets per week'}


def segment_panel(seg, what, title, note=''):
    better_up = what == 'muscle'

    def paint(m, s):
        if s == 'head':
            return 'head', ''
        v = seg.get(s)
        if not v or v['latest'] is None:
            return '', f'{insights.SEG_LABEL.get(s, s)}: no Body Scan data'
        ch = f', {v["change"]:+.2f} kg' if v['change'] is not None else ''
        return insights.segment_change_class(v['pct'], better_up), f'{v["label"]}: {v["latest"]:.2f} kg{ch}'
    rows = [{'label': v['label'], 'value': v['latest'], 'change': v['change'], 'pct': v['pct'],
             'tone': '' if v['pct'] is None or abs(v['pct']) < 0.5 else ('good' if (v['pct'] > 0) == better_up else 'bad')}
            for v in seg.values()]
    return {'title': title, 'note': note, 'svgs': [figure.svg('front', paint, title)], 'rows': rows, 'diverging': True,
            'legend': [('dn3', ''), ('dn2', ''), ('dn1', ''), ('d0', 'no change'), ('dp1', ''), ('dp2', ''), ('dp3', '')],
            'legend_title': 'Worse ← → Better', 'empty': all(v['latest'] is None for v in seg.values())}


# ---- Pages -----------------------------------------------------------------------------------------------------

@app.get('/', response_class=HTMLResponse)
def today_page(request: Request):
    rng, start, end = parse_range(request)
    t = today.build(start, end)
    b, tr = t['body'], t['training']
    charts = [
        {**chart('t-weight', 'Weight', 'kg', [series('Weigh-in', b['weighins'], 1, 'dots'), series('Trend weight', b['trend'], 1)],
                 span=(start, end)), 'legend': False, 'marks': b['trips']},
        {**chart('t-load', 'Fitness and fatigue', 'load', [series('Fitness', [(d, c) for d, c, _ in tr['load']], 1),
                                                           series('Fatigue', [(d, a) for d, _, a in tr['load']], 2)]), 'legend': False},
    ]
    return render(request, 'today', {'_range': (rng, start, end), 'title': 'Today', 'charts': charts, **t,
                                     'body_range': toggle(request, 'range', [('30d', '30 days'), ('90d', '90 days'), ('1y', '1 year')], rng),
                                     'msg': request.query_params.get('msg', '')}, 'today.html')


@app.get('/body', response_class=HTMLResponse)
def body(request: Request):
    rng, start, end = parse_range(request)
    what = 'fat' if request.query_params.get('show') == 'fat' else 'muscle'
    seg = insights.segments(start, end, what)
    asym = insights.asymmetry(insights.segments(start, end, 'muscle'))
    tiles = []
    for metric, label, unit, better in (('weight_kg', 'Weight', 'kg', None), ('fat_pct', 'Body fat', '%', 'down'),
                                        ('fat_mass_kg', 'Fat mass', 'kg', 'down'), ('muscle_kg', 'Muscle mass', 'kg', 'up'),
                                        ('visceral_fat', 'Visceral fat', '', 'down'), ('water_kg', 'Body water', 'kg', None),
                                        ('vascular_age', 'Vascular age', 'years', 'down'), ('bmr_kcal', 'Basal metabolic rate', 'kcal', None)):
        v, d = change(metric, start, end)
        tiles.append(tile(label, v, unit, '{:,.0f}' if metric == 'bmr_kcal' else '{:.1f}', d, better, 'change over the range'))
    for part, label in (('arm', 'Arm balance'), ('leg', 'Leg balance')):
        a = asym[part]
        tiles.append(tile(label, abs(a) if a is not None else None, '%', '{:.1f}',
                          note='' if a is None else f'{"right" if a > 0 else "left"} side has more muscle' if abs(a) >= 0.1 else 'even'))
    word = 'Muscle' if what == 'muscle' else 'Fat'
    panel = segment_panel(seg, what, f'{word} mass by body segment',
                          f'Colour shows the change over the range; {"more muscle" if what == "muscle" else "less fat"} is better.')
    seg_charts = []
    for part, label in (('arm', 'Arms'), ('leg', 'Legs')):
        seg_charts.append(chart(f'seg-{part}', f'{label}: {word.lower()} mass', 'kg', [
            series('Right', q.rolling(seg[f'right_{part}']['points'], 14), 1), series('Left', q.rolling(seg[f'left_{part}']['points'], 14), 2)],
            '14-day averages of the Body Scan readings.'))
    seg_charts.append(chart('seg-trunk', f'Trunk: {word.lower()} mass', 'kg', trend('Trunk', seg['trunk']['points'], 3)))
    charts = seg_charts + [
        chart('weight', 'Weight', 'kg', weight_trend(start, end)),
        chart('fat', 'Body fat', '%', trend('Body fat', q.daily('fat_pct', start, end))),
        chart('muscle', 'Muscle mass', 'kg', trend('Muscle mass', q.daily('muscle_kg', start, end), 3)),
        chart('fatmass', 'Fat mass', 'kg', trend('Fat mass', q.daily('fat_mass_kg', start, end), 2)),
        chart('visceral', 'Visceral fat index', '', [series('Visceral fat', q.daily('visceral_fat', start, end), 1, 'dots')]),
        chart('pwv', 'Pulse wave velocity', 'm/s', [series('Pulse wave velocity', q.daily('pwv', start, end), 1, 'dots')],
              'Arterial stiffness from the Body Scan; lower is better.'),
    ]
    other = insights.other_segment_metrics()
    return render(request, 'body', {'_range': (rng, start, end), 'title': 'Body', 'tiles': tiles, 'charts': charts, 'panels': [panel],
                                    'toggle': toggle(request, 'show', [('muscle', 'Muscle'), ('fat', 'Fat')], what),
                                    'notice': f'Unrecognised Body Scan segments: {", ".join(other)}' if other else '',
                                    'source': 'Withings Body Scan (segments measured by bioimpedance, so single readings vary; '
                                              'watch the trend); older weight and body fat typed into Jefit’s profile'})


@app.get('/muscles', response_class=HTMLResponse)
def muscles_page(request: Request):
    rng, start, end = parse_range(request)
    mode = 'recency' if request.query_params.get('mode') == 'recency' else 'volume'
    vol, unmapped = insights.muscle_volume(start, end)
    bal = insights.balance(vol)
    trained = sum(1 for v in vol.values() if v['per_week'] >= 10)
    tiles = [
        tile('Muscles at 10+ sets', trained, f'of {len(vol)}', '{:.0f}', note='sets per week in the range'),
        tile('Push : pull', bal['push'] / bal['pull'] if bal['pull'] else None, '', '{:.2f}', note=f'{bal["push"]:.0f} vs {bal["pull"]:.0f} sets/week; about 1 is balanced'),
        tile('Upper : lower', bal['upper'] / bal['lower'] if bal['lower'] else None, '', '{:.2f}', note=f'{bal["upper"]:.0f} vs {bal["lower"]:.0f} sets/week'),
    ]
    rows = []
    for m, v in sorted(vol.items(), key=lambda kv: -kv[1]['per_week']):
        pw = v['per_week']
        status = ('good', '●', 'In range') if 10 <= pw <= 20 else ('warning', '▲', 'High') if pw > 20 else ('serious', '▽', 'Low') if pw > 0 else ('critical', '○', 'Not trained')
        rows.append({**v, 'status': status})
    panel = muscle_panel(vol, mode, 'Sets per week' if mode == 'volume' else 'Last trained',
                         'A set counts fully for the main muscles of an exercise and half for the helpers. '
                         'Around 10–20 hard sets per muscle per week is the common guideline for growth.' if mode == 'volume'
                         else 'Days since each muscle last worked, as a main or helping muscle, up to the end of the range.')
    weekly = insights.muscle_weekly_by_segment(start, end)
    charts = [chart('segsets', 'Sets per week by body area', 'sets',
                    [series(muscles.SEGMENTS[s], pts, i + 1, 'bar') for i, (s, pts) in enumerate(weekly.items())], kind='bar', stacked=True, zero=True)]
    return render(request, 'muscles', {'_range': (rng, start, end), 'title': 'Muscles', 'tiles': tiles, 'charts': charts,
                                       'panels': [panel], 'muscle_rows': rows, 'unmapped': unmapped,
                                       'toggle': toggle(request, 'mode', [('volume', 'Sets per week'), ('recency', 'Last trained')], mode),
                                       'source': 'Jefit and Hevy; muscles per exercise from the exercise name'})


@app.get('/progress', response_class=HTMLResponse)
def progress(request: Request):
    rng, start, end = parse_range(request)
    vol, _ = insights.muscle_volume(start, end)
    seg = insights.segments(start, end, 'muscle')
    weekly = insights.muscle_weekly_by_segment(start, end)
    frames = insights.monthly_timeline(start, end)
    panels = [muscle_panel(vol, 'volume', 'What you trained', 'Sets per week.'),
              segment_panel(seg, 'muscle', 'How your muscle changed', 'Body Scan muscle mass, change over the range.')]
    pairs = []
    for group, parts, label in (('arms', ['right_arm', 'left_arm'], 'Arms'), ('trunk', ['trunk'], 'Trunk'), ('legs', ['right_leg', 'left_leg'], 'Legs')):
        pw = sum(v for _, v in weekly[group]) / max(1, len(weekly[group]))
        ch = [seg[p]['change'] for p in parts if seg[p]['change'] is not None]
        pairs.append({'label': label, 'sets_week': pw, 'change': sum(ch) if ch else None, 'charts': [
            chart(f'{group}-sets', f'{label}: sets per week', 'sets', [series('Sets', weekly[group], 1, 'bar')], kind='bar', zero=True, span=(start, end)),
            chart(f'{group}-muscle', f'{label}: Body Scan muscle mass', 'kg',
                  [series(insights.SEG_LABEL[p], q.rolling(seg[p]['points'], 14), i + 1) for i, p in enumerate(parts)],
                  '14-day averages.', span=(start, end))]})
    return render(request, 'progress', {'_range': (rng, start, end), 'title': 'Training vs body', 'panels': panels, 'pairs': pairs,
                                        'charts': [c for p in pairs for c in p['charts']], 'frames': frames,
                                        'source': 'Jefit, Hevy and Withings Body Scan. Segment edges are approximate: shoulders and '
                                                  'back count as trunk, glutes as legs. Bioimpedance segments vary from scan to scan, '
                                                  'so look at months, not single weeks'})


@app.get('/training', response_class=HTMLResponse)
def training(request: Request):
    rng, start, end = parse_range(request)
    acts = q.activities(start, end)
    load = q.training_load(start, end)
    by_type = q.weekly_hours_by_type(start, end)
    weeks = max(1, ((end - start).days + 1) / 7)
    zones = insights.hr_zones_weekly(start, end)
    z2 = sum(v for _, v in zones[2]) / weeks if zones[2] else None
    cal_start = max(start, end - timedelta(days=364))
    cal, active = insights.calendar(cal_start, end)
    rows = insights.activity_rows(start, end)
    mix = insights.activity_mix(rows)
    kind = request.query_params.get('type') or ''
    if kind not in {m['type'] for m in mix}:
        kind = ''
    shown = [r for r in rows if r['type'] == kind] if kind else rows
    type_chips = [{'label': 'All', 'href': '?' + urlencode({k: v for k, v in request.query_params.items() if k != 'type'}), 'on': not kind}]
    for m in mix:
        type_chips.append({'label': f'{m["label"]} {m["n"]}', 'href': '?' + urlencode({**dict(request.query_params), 'type': m['type']}),
                           'on': m['type'] == kind})
    tiles = [
        tile('Activities', len(acts), '', '{:.0f}', note='in the range'),
        tile('Hours per week', sum((a['duration_s'] or 0) for a in acts) / 3600 / weeks, 'h', note='average'),
        tile('Activity calories', sum((a['kcal'] or 0) for a in acts) / weeks, 'kcal', '{:,.0f}', note='per week, average'),
        tile('Zone 2', z2, 'min', '{:.0f}', note='per week, average'),
        tile('Distance', sum((a['distance_m'] or 0) for a in acts) / 1000, 'km', '{:,.0f}', note='in the range'),
        tile('Fitness', load[-1][1] if load else None, '', '{:.0f}', note='42-day load, today'),
        tile('Fatigue', load[-1][2] if load else None, '', '{:.0f}', note='7-day load, today'),
    ]
    zone_slots = ['l2', 'l3', 'l4', 'l5', 'l6']
    charts = [
        chart('hours', 'Training time per week', 'h', [series(t.capitalize(), pts, i + 1, 'bar') for i, (t, pts) in enumerate(by_type.items())],
              kind='bar', stacked=True, zero=True),
        chart('zones', 'Time in heart-rate zones per week', 'min', [series(f'Zone {z}', zones[z], zone_slots[z - 1], 'bar') for z in range(1, 6)],
              'Zones as set in Garmin Connect. Zone 2 is the easy, conversational pace most endurance plans build on.',
              kind='bar', stacked=True, zero=True),
        chart('load', 'Fitness and fatigue', 'load', [
            series('Fitness (42-day)', [(d, c) for d, c, _ in load], 1),
            series('Fatigue (7-day)', [(d, a) for d, _, a in load], 2)]),
        chart('form', 'Form (fitness minus fatigue)', 'load', [series('Form', [(d, c - a) for d, c, a in load], 1, 'bar')],
              'Below zero: carrying fatigue. Well above zero: rested, or losing fitness.', kind='bar'),
    ]
    return render(request, 'training', {'_range': (rng, start, end), 'title': 'Training', 'tiles': tiles, 'charts': charts,
                                        'calendar': cal, 'calendar_active': active, 'calendar_from': cal_start.isoformat(),
                                        'activity_rows': shown[:150], 'activity_count': len(shown), 'activity_mix': mix,
                                        'type_chips': type_chips, 'type_filter': kind,
                                        'source': 'Garmin Connect; Jefit and Hevy sessions without a watch recording'})


@app.get('/recovery', response_class=HTMLResponse)
def recovery(request: Request):
    rng, start, end = parse_range(request)
    week, prev = (end - timedelta(days=6), end), (end - timedelta(days=13), end - timedelta(days=7))
    tiles = []
    for metric, label, unit, fmt, better in (('resting_hr', 'Resting HR', 'bpm', '{:.0f}', 'down'), ('sleep_h', 'Sleep', 'h', '{:.1f}', 'up'),
                                             ('hrv_sleep', 'Overnight HRV', 'ms', '{:.0f}', 'up'), ('stress_avg', 'Stress', '', '{:.0f}', 'down'),
                                             ('body_battery_high', 'Body Battery peak', '', '{:.0f}', 'up')):
        v, d = avg_change(q.daily(metric, *week), q.daily(metric, *prev))
        tiles.append(tile(label, v, unit, fmt, d, better, 'last 7 days vs the 7 before'))
    stages = [('Deep', 'sleep_deep_h', 1), ('Light', 'sleep_light_h', 3), ('REM', 'sleep_rem_h', 7), ('Awake', 'sleep_awake_h', 4)]
    line, lo, hi = insights.hrv_band(start, end)
    charts = [
        chart('hrv', 'Overnight HRV and your normal range', 'ms', [
            {**series('Normal range low', lo, 1, 'band_lo'), 'legend': False}, series('Normal range', hi, 1, 'band_hi'),
            series('HRV, 7-day avg', line, 1)],
            'Normal range: your 60-day average ± one standard deviation. Below it often means stress, illness or too little recovery.'),
        chart('sleep', 'Sleep per night, weekly average', 'h', [series(lbl, q.weekly(q.daily(m, start, end)), slot, 'bar') for lbl, m, slot in stages],
              kind='bar', stacked=True, zero=True),
        chart('rhr', 'Resting heart rate', 'bpm', trend('Resting HR', q.daily('resting_hr', start, end))),
        chart('score', 'Sleep score', '', trend('Sleep score', q.daily('sleep_score', start, end))),
        chart('bb', 'Body Battery', '', [series('Peak', q.rolling(q.daily('body_battery_high', start, end)), 1),
                                         series('Low', q.rolling(q.daily('body_battery_low', start, end)), 2)], '7-day averages.'),
        chart('stress', 'Average stress', '', trend('Stress', q.daily('stress_avg', start, end))),
        chart('stress-time', 'Time at each stress level, daily average per week', 'h',
              [series(lbl, q.weekly(q.daily(m, start, end)), slot, 'bar') for lbl, m, slot in
               (('Rest', 'stress_rest_h', 1), ('Low', 'stress_low_h', 4), ('Medium', 'stress_med_h', 2), ('High', 'stress_high_h', 8))],
              'Garmin’s stress levels from heart-rate variability while you’re awake and still. Rest: 0–25, low: 26–50, '
              'medium: 51–75, high: 76–100.', kind='bar', stacked=True, zero=True),
        chart('spo2', 'Blood oxygen while asleep', '%', [
            series('Average, 7-day avg', q.rolling(q.daily('spo2_sleep', start, end)), 1),
            series('Lowest, 7-day avg', q.rolling(q.daily('spo2_low', start, end)), 2)],
            'Pulse oximetry from the watch. Healthy adults usually average 95–100% at night; wrist readings run a little low and '
            'vary with fit and movement. A guide, not a diagnosis.'),
        chart('resp', 'Breathing rate', 'per min', [
            series('Asleep, 7-day avg', q.rolling(q.daily('resp_sleep', start, end)), 1),
            series('Awake, 7-day avg', q.rolling(q.daily('resp_waking', start, end)), 3)],
            'Breaths per minute. A rise of a few breaths over your normal while asleep can come before illness.'),
    ]
    return render(request, 'recovery', {'_range': (rng, start, end), 'title': 'Recovery', 'tiles': tiles, 'charts': charts,
                                        'ready': today.readiness(end), 'schedule': sleep.schedule(end), 'source': 'Garmin Connect'})


def specs(items):
    """Series from the page modules (dicts with label, data, slot, style) as chart series."""
    return [series(s['label'], s['data'], s['slot'], s.get('style', 'line')) for s in items]


@app.get('/movement', response_class=HTMLResponse)
def movement_page(request: Request):
    rng, start, end = parse_range(request)
    ic = movement.intensity(start, end)
    steps = movement.steps_chart(start, end)
    charts = [chart('steps', 'Steps per day' if (end - start).days <= 120 else 'Steps per day, weekly average', 'steps',
                    specs(steps), kind='bar', stacked=True, zero=True)] if steps else []
    if ic:
        charts.append(chart('intensity', 'Intensity minutes per week', 'min', specs(ic['series']), kind='bar', zero=True))
    return render(request, 'movement', {
        '_range': (rng, start, end), 'title': 'Movement', 'rings': movement.rings(end), 'steps': movement.steps_card(start, end),
        'kpis': movement.kpis(start, end), 'intensity': ic, 'week': movement.weekday_pattern(start, end),
        'records': movement.records(end), 'charts': charts}, 'movement.html')


@app.get('/performance', response_class=HTMLResponse)
def performance_page(request: Request):
    rng, start, end = parse_range(request)
    every = performance.everything(end)
    focus = performance.training_focus(every, start, end)
    charts = []
    if focus:
        c = focus['chart']
        charts.append(chart(c['id'], c['title'], c['unit'], specs(c['series']), c['note'], kind='bar', stacked=True, zero=True))
    curve = performance.power_curve(every, start, end)
    if curve:
        charts.append({**chart(curve['id'], curve['title'], curve['unit'], specs(curve['series']), curve['note'], zero=True),
                       'xkind': 'seconds'})
    for c in performance.efficiency(every, start, end):
        charts.append({**chart(c['id'], c['title'], c['unit'], specs(c['series']), c['note']), 'spanGaps': True})
    return render(request, 'performance', {
        '_range': (rng, start, end), 'title': 'Performance', 'year': performance.year_so_far(every, date.today()),
        'consistency': performance.consistency(date.today()), 'bests': performance.personal_bests(every, start, end),
        'ftp': performance.ftp(end), 'focus': focus, 'charts': charts}, 'performance.html')


@app.get('/activity/{activity_id}', response_class=HTMLResponse)
def activity_page(request: Request, activity_id: str):
    a = activity.build(activity_id)
    if not a:
        raise HTTPException(404)
    t = date.today()
    return render(request, 'training', {'_range': ('90d', t - timedelta(days=89), t), 'title': a['name'], 'a': a}, 'activity.html')


@app.get('/nutrition', response_class=HTMLResponse)
def nutrition(request: Request):
    rng, start, end = parse_range(request)
    week = (end - timedelta(days=6), end)
    weight = q.latest('weight_kg', end, 60)
    protein = q.avg(q.daily('protein_g', *week))
    tdee = insights.expenditure(start, end)
    burned = q.avg(q.daily('total_kcal', end - timedelta(days=27), end))
    tiles = [
        tile('Measured maintenance', tdee[-1][1] if tdee else None, 'kcal', '{:,.0f}', note='from food and trend weight, last 28 days'),
        tile('Garmin’s estimate', burned, 'kcal', '{:,.0f}', note='calories burned, last 28 days'),
        tile('Calories eaten', q.avg(q.kcal_in(*week)), 'kcal', '{:,.0f}', note='daily, last 7 days'),
        tile('Protein', protein, 'g', '{:.0f}', note='daily, last 7 days'),
        tile('Protein per kg', protein / weight[1] if protein and weight else None, 'g/kg', '{:.1f}', note='1.6 g/kg is the usual target for muscle gain'),
        tile('Carbs', q.avg(q.daily('carbs_g', *week)), 'g', '{:.0f}', note='daily, last 7 days'),
        tile('Fat', q.avg(q.daily('fat_g', *week)), 'g', '{:.0f}', note='daily, last 7 days'),
    ]
    macros = [('Protein', 'protein_g', 4, 1), ('Carbs', 'carbs_g', 4, 4), ('Fat', 'fat_g', 9, 2)]
    charts = [
        chart('tdee', 'Maintenance calories: measured vs Garmin', 'kcal', [
            series('Measured maintenance', tdee, 3),
            series('Garmin’s estimate, 28-day avg', [p for p in q.rolling(q.daily('total_kcal', start - timedelta(days=28), end), 28)
                                                    if p[0] >= start.isoformat()], 2),
            series('Eaten, 7-day avg', q.rolling(q.kcal_in(start, end)), 1)],
            'Measured maintenance: average calories eaten minus 7,700 kcal per kg of trend weight change, over 28 days with at '
            'least 18 days logged. It assumes logged days are complete.'),
        chart('weight', 'Trend weight', 'kg', weight_trend(start, end)),
        chart('macros', 'Calories by macro, weekly daily average', 'kcal',
              [series(lbl, [(w, v * k) for w, v in q.weekly(q.daily(m, start, end))], slot, 'bar') for lbl, m, k, slot in macros],
              'Protein and carbs at 4 kcal per gram, fat at 9.', kind='bar', stacked=True, zero=True),
        chart('protein', 'Protein', 'g', trend('Protein', q.daily('protein_g', start, end))),
    ]
    return render(request, 'nutrition', {'_range': (rng, start, end), 'title': 'Nutrition', 'tiles': tiles, 'charts': charts,
                                         'source': 'MyFitnessPal (through Garmin Connect, or an export for macros), Withings weight'})


@app.get('/strength', response_class=HTMLResponse)
def strength(request: Request):
    rng, start, end = parse_range(request)
    lifts = q.exercises(start, end)
    names = [x['exercise'] for x in lifts]
    picked = request.query_params.get('exercise') or (names[0] if names else '')
    best, top, vol = q.strength(picked, start, end) if picked else ([], [], [])
    summary = q.strength_summary(start, end)
    ws = insights.workouts(start, end)
    with_kcal = [w for w in ws if w['kcal']]
    measured = sum(1 for w in ws if w['kcal_source'] == 'garmin')
    ex_kcal, ex_n, ex_measured = insights.exercise_kcal(picked, ws) if picked else (None, 0, 0)
    with db.connect() as con:
        sessions = con.execute('SELECT COUNT(DISTINCT day) FROM sets WHERE day BETWEEN ? AND ?', (start.isoformat(), end.isoformat())).fetchone()[0]
    weeks = max(1, ((end - start).days + 1) / 7)
    recs = insights.records(start, end)
    tiles = [
        tile('Sessions', sessions, '', '{:.0f}', note='in the range'),
        tile('Sessions per week', sessions / weeks, '', '{:.1f}', note='average'),
        tile('Calories per session', q.avg([(0, w['kcal']) for w in with_kcal]), 'kcal', '{:.0f}',
             note=f'{measured} of {len(with_kcal)} measured by Garmin, the rest estimated'),
        tile('Records', len(recs), '', '{:.0f}', note='new best estimated 1RM in the range'),
        tile(f'{picked or "Exercise"}: calories', ex_kcal, 'kcal', '{:.0f}',
             note=f'per session, {ex_n} sessions ({ex_measured} measured)' if ex_n else 'no sessions in the range'),
    ]
    charts = [
        chart('e1rm', f'{picked}: estimated 1RM' if picked else 'Estimated 1RM', 'kg',
              [series('Estimated 1RM', best, 1, 'line'), series('Heaviest set', top, 2, 'dots')],
              'Best set of each session, Epley formula; sets above 12 reps are left out.'),
        chart('volume', f'{picked}: volume per session' if picked else 'Volume per session', 'kg', [series('Volume', vol, 1, 'bar')],
              'Weight × reps, summed over the session.', kind='bar', zero=True),
        chart('weekvol', 'Total volume per week, all exercises', 'kg', [series('Volume', q.weekly_volume(start, end), 3, 'bar')], kind='bar', zero=True),
    ]
    return render(request, 'strength', {'_range': (rng, start, end), 'title': 'Strength', 'tiles': tiles, 'charts': charts,
                                        'lifts': names, 'picked': picked, 'summary': summary, 'workouts': ws[:40], 'records': recs,
                                        'source': 'Jefit and Hevy; calories and heart rate from Garmin where the watch recorded the session'})


def back(msg, path='/setup'):
    return RedirectResponse(path + '?' + urlencode({'msg': msg}), 303)


@app.get('/setup', response_class=HTMLResponse)
def setup(request: Request):
    user = request.state.user
    last, recent, counts, imports = q.sync_status()
    return render(request, 'setup', {
        '_range': parse_range(request), 'title': 'Setup', 'last': last, 'recent': recent, 'counts': counts, 'imports': imports,
        'garmin_ready': garmin.has_key(), 'garmin_saved': bool(db.kv_get('garmin_api_key')),
        'withings_configured': withings.configured(), 'withings_connected': withings.connected(),
        'hevy_ready': hevy.has_key(), 'hevy_saved': bool(db.kv_get('hevy_api_key')), 'hevy': hevy.summary(),
        'hevy_checked': db.kv_get('hevy_checked'), 'hevy_every': HEVY_EVERY, 'hevy_names': hevy.exercise_names(),
        'running': jobs.is_running(user), 'import_dir': str(IMPORT_DIR), 'sync_time': SYNC_TIME,
        'withings_fields': q.withings_fields(), 'msg': request.query_params.get('msg', '')}, 'setup.html')


@app.post('/sync')
def sync_now(request: Request, next: str = Form('/setup')):
    jobs.start_in_background(request.state.user)
    target = next if next.startswith('/') and not next.startswith('//') else '/setup'
    return RedirectResponse(target + ('&' if '?' in target else '?') + 'msg=Sync+started', 303)


@app.post('/garmin/key')
def garmin_key(request: Request, key: str = Form('')):
    key = key.strip()
    if not key:
        return back('Paste the key from Garmin Connect first.')
    try:
        accepted = garmin.check_key(key)
    except requests.RequestException:
        return back('Garmin couldn’t be reached. Try again in a minute.')
    if not accepted:
        return back('Garmin didn’t accept that key. Check that it was copied whole and hasn’t expired.')
    db.kv_set('garmin_api_key', key)
    jobs.start_in_background(request.state.user)
    return back('Garmin key saved. The first sync has started; older history comes in over the next nights.')


@app.post('/garmin/key/remove')
def garmin_key_remove():
    db.kv_del('garmin_api_key')
    return back('Garmin key removed.' + (' The one in .env is used again.' if garmin.has_key() else ''))


@app.post('/hevy/key')
def hevy_key(request: Request, key: str = Form('')):
    key = key.strip()
    if not key:
        return back('Paste the key from Hevy first.')
    try:
        accepted = hevy.check_key(key)
    except requests.RequestException:
        return back('Hevy couldn’t be reached. Try again in a minute.')
    if not accepted:
        return back('Hevy didn’t accept that key. Check that it was copied whole and that Hevy Pro is active.')
    db.kv_set('hevy_api_key', key)
    db.kv_del('hevy_since')  # a new account may have other workouts: read them all again
    jobs.start_in_background(request.state.user)
    return back('Hevy key saved. The first sync has started.')


@app.post('/hevy/key/remove')
def hevy_key_remove():
    db.kv_del('hevy_api_key')
    return back('Hevy key removed. Workouts already fetched stay.' + (' The key in .env is used again.' if hevy.has_key() else ''))


@app.post('/hevy/names')
async def hevy_names(request: Request):
    """The exercise-name choices from Setup: each Hevy name counted as one of the person's existing lifts, or as itself."""
    form = await request.form()
    chosen = {t: v for t, v in zip(form.getlist('title'), form.getlist('as')) if t}
    db.kv_set('exercise_names', chosen)
    await run_in_threadpool(hevy.rebuild_all)
    return back('Exercise names saved; Hevy sets regrouped.')


@app.post('/upload')
async def upload(request: Request, files: list[UploadFile] = File(...)):
    folder = request.state.user.import_dir
    errors = []
    for f in files:
        data = await f.read(imports.MAX_UPLOAD + 1)
        try:
            if len(data) > imports.MAX_UPLOAD:
                raise ValueError(f'{f.filename}: larger than 50 MB')
            imports.save_upload(folder, f.filename, data)
        except ValueError as e:
            errors.append(str(e))
    msgs = errors + (await run_in_threadpool(imports.scan, folder) or [])
    return back('; '.join(msgs)[:600] or 'Nothing to import.')


def withings_callback_url(request):
    """Withings sends people back to where they started: the outside address when they came through Cloudflare."""
    if request.state.outside:
        return (PUBLIC_URL or f'https://{request.url.hostname}') + '/withings/callback'
    return WITHINGS_REDIRECT_URI


@app.get('/withings/connect')
def withings_connect(request: Request):
    return RedirectResponse(withings.auth_url(withings_callback_url(request)), 302)


@app.get('/withings/callback')
def withings_callback(request: Request, code: str = '', state: str = ''):
    try:
        withings.exchange_code(code, state)
    except Exception as e:
        return back(f'Withings failed: {str(e)[:150]}')
    jobs.start_in_background(request.state.user)
    return back('Withings connected. First sync started.')


# ---- Admin: the friends you share the dashboard with -------------------------------------------------------------

def owner_only(request):
    if not request.state.user.is_owner:
        raise HTTPException(404)


def settings_checks():
    """What the outside login needs in .env, for the admin page."""
    return [
        (bool(CF_ACCESS_TEAM), f'Cloudflare team: {CF_ACCESS_TEAM}' if CF_ACCESS_TEAM else
         'CF_ACCESS_TEAM is missing, so nobody gets in from outside, you included.'),
        (bool(CF_ACCESS_AUD), 'Cloudflare application tag (CF_ACCESS_AUD) set.' if CF_ACCESS_AUD else
         'CF_ACCESS_AUD is missing: logins to any application in your Cloudflare team are accepted.'),
        (bool(OWNER_EMAIL), f'Your login: {OWNER_EMAIL}' if OWNER_EMAIL else
         'OWNER_EMAIL is missing, so from outside you’d be turned away like a stranger.'),
        (bool(PUBLIC_URL), f'Outside address: {PUBLIC_URL}' if PUBLIC_URL else
         'PUBLIC_URL is missing, so the invite message has no address in it.'),
    ]


@app.get('/admin', response_class=HTMLResponse)
def admin(request: Request):
    owner_only(request)
    people = []
    for u in users.friends():
        with db.using(u.db_path):
            people.append({'user': u, 'garmin': garmin.has_key(), 'withings': withings.connected(), 'hevy': hevy.has_key(),
                           'sync': q.last_sync()})
    invited = users.get(request.query_params.get('invited', ''))
    return render(request, 'admin', {
        '_range': parse_range(request), 'title': 'People', 'people': people, 'invited': invited if invited and not invited.is_owner else None,
        'public_url': PUBLIC_URL or ('https://' + (request.url.hostname or '') if request.state.outside else ''),
        'checks': settings_checks(), 'callback': (PUBLIC_URL or 'https://<outside address>') + '/withings/callback',
        'msg': request.query_params.get('msg', '')}, 'admin.html')


@app.post('/admin/invite')
def admin_invite(request: Request, email: str = Form(''), name: str = Form('')):
    owner_only(request)
    try:
        user = users.invite(email, name)
    except ValueError as e:
        return back(str(e), '/admin')
    return RedirectResponse('/admin?' + urlencode({'invited': user.id}), 303)


@app.post('/admin/remove')
def admin_remove(request: Request, id: str = Form('')):
    owner_only(request)
    try:
        user = users.remove(id)
    except OSError as e:
        return back(f'Their folder couldn’t be deleted, so they’re still on the list: {e}', '/admin')
    if not user:
        return back('That person isn’t on the list any more.', '/admin')
    return back(f'{user.name} removed, with all their data. Take {user.email} off the Cloudflare policy too.', '/admin')
