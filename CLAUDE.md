# Fitness Dashboard

Personal health and fitness dashboard: FastAPI + Jinja + Chart.js, SQLite, one Docker container on Unraid. See
`README.md` for setup and sources.

- `app/garmin.py`, `app/withings.py`: daily sync; raw responses go to the `raw` table, extracted values to `metrics`
  (one value per day and metric). Re-extract from `raw` rather than calling the APIs again.
- `app/imports.py`: CSV watch folder (food and strength exports), recognised by column names.
- `app/hevy.py`: Hevy Pro API (`api-key` header). Workouts are kept whole in `hevy_workouts`; `rebuild()` rewrites that
  day's `sets` and `workouts` rows (`source = 'hevy'`, session id `hevy-<id>`) from there. First sync reads all workouts,
  then `/v1/workouts/events?since=` every `HEVY_EVERY` minutes. Only runs that changed something go into `sync_log`.
- `app/names.py`: exercise names across apps. Hevy and CSV sets are stored under the person's existing name for the
  lift: Setup choices (kv `exercise_names`), then `CURATED`, then the same words in any order.
- `app/queries.py`: basic reads. `app/insights.py`: derived numbers (sets per muscle, segments, workouts with Garmin
  calories, records, HR zones, trend weight, maintenance, readiness). `app/main.py`: pages; each chart is a spec
  rendered by `static/charts.js`.
- `app/today.py`: the Today page (readiness ring, body card, sparkline tiles, sessions, worth knowing, energy);
  `app/svg.py` builds its sparkline and ring paths, `app/icons.py` the line icons (`icon('name')` in templates).
  Layout: sidebar on desktop, bottom tab bar under 760 px (`templates/base.html`); new pages go in `PAGES` in `main.py`
  and in a `SIDEBAR` group.
- `app/movement.py` (Movement: goal rings, steps and streaks), `app/performance.py` (Performance: year so far,
  consistency, personal bests, training focus, power curve, efficiency), `app/activity.py` (`/activity/<id>`: one
  activity from its stored Garmin record), `app/sleep.py` (sleep schedule on Recovery). All read stored data only.
  New daily Garmin fields go in `garmin.extract_day`; raise `EXTRACT_VERSION` so `garmin.reextract()` re-reads `raw` at start.
- Look (`static/app.css`): cool grey page, flat white surfaces with a hairline, and one dark panel per page (readiness,
  `.ready`, which sets its own tokens). Text is Instrument Sans, titles and figures Bricolage Grotesque at 84% width
  (`--display`); both fonts and Chart.js are served from `static/fonts` and `static/vendor`, so nothing loads from outside.
  No text above titles, no capitals-only labels, commas rather than middle dots. `.tiles` is one surface cut into cells.
  The Theme button (Auto, Light, Dark) sets `data-theme` on `<html>` and fires `themechange`, which redraws the charts;
  the dark tokens are in `app.css` twice and must stay the same.
- Templates: `_head.html` is the title with the date range; `macros.html` has the readiness and KPI cards; pages with
  charts end with `{% include '_charts.html' %}`. The page
  context has a `range` variable, so templates can't call `range()`: build lists in Python. Static links carry `?v=`.
- `app/figure.py`: the SVG body figure (front/back, one shape per muscle, tagged with its Withings segment);
  `app/muscles.py`: exercise name → muscles. `static/timeline.js` plays the month frames on "Training vs body".
- Jefit backups replace all earlier Jefit sets (`source = 'jefit'`); exercises are grouped by Jefit's exercise id.
- Garmin uses the official Personal API (`personal.connectapi.garmin.com`, key → 24-hour bearer token). It has no
  published rate limit: keep `PAUSE` between calls and never loop live calls while testing. Never print the key or token.
- Never commit `.env` or `data/`. Test against a throwaway `DATA_DIR`, not the real database.
- Outside the home network: Cloudflare Tunnel (`tunnel` service in `docker-compose.yml`) behind Cloudflare Access
  (README, step 6). Access is the login: the `gate` middleware in `main.py` checks its signed token against
  `CF_ACCESS_TEAM`/`CF_ACCESS_AUD`, so never route a hostname without an Access application.
- People (`app/users.py`): the owner is `data/fitness.db` and everyone at home; friends invited on `/admin` get
  `data/users/<id>/` (own database, Garmin key in kv, upload folder). `gate` sets `db.using(user.db_path)` per request
  and jobs set it per person, so all queries hit that person's database. Never read one person's data in another's request.
- Charts: one y-axis per chart, series colours in the fixed `--s1`…`--s8` order from `static/app.css`, dates shown
  dd/mm/yyyy.
- Run locally: `.venv/bin/python -m uvicorn app.main:app --port 8080` (Windows: `.venv\Scripts\python`). Check pages at
  desktop and 375 px width.
