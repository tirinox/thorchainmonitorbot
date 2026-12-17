# Bot dashboard

Admin UI for the bot: a status page with health checks, overview (block scanner, fetchers, dedup, curve,
RUNE transfers, users), scheduled jobs (list / create / edit / run now / apply), achievements, scheduler logs,
an activity log of who changed what, and feature flags.

- Frontend: Vue 3 + PrimeVue 4 (MIT, pinned `<5`: PrimeVue 5 needs a commercial license key) + Vite, plain JS.
- Backend: FastAPI app in `app/dashboard/`, entry point `app/dashboard_api.py`. It serves `/api/*` and the built SPA.
- Production: `docker compose up dashboard` builds both (see `web/Dockerfile-dashboard`); nginx proxies
  `/dashboard/` with basic auth. API docs: `/dashboard/api/docs`.

## Local development

```bash
make dashboard-dev        # API on :8501 with auto-reload (needs Redis + config.yaml)
make dashboard-front-dev  # Vite on http://localhost:5173/dashboard/, proxies /dashboard/api to :8501
```

Use `DASHBOARD_API=http://localhost:8511 npm run dev` to point Vite at another API port.
`make dashboard-build` builds `dist/`, after which `dashboard_api.py` serves everything at
http://localhost:8501/dashboard/.

## API conventions

- Mutating requests (`POST/PUT/DELETE`) must send `X-Dashboard-Request: 1`, otherwise 403 (CSRF guard,
  since basic auth credentials are attached to cross-site requests too). `src/api.js` does it.
- Job changes are saved to Redis and marked dirty; the bot picks them up after "Apply"
  (`POST /api/scheduler/reload`).

## Schedules and time

- The bot evaluates cron and one-off schedules in its scheduler timezone (UTC in Docker). On start it stores
  that zone in Redis (`PublicScheduler:Timezone`); the dashboard reads it, so previews match the bot even
  when the dashboard runs on a machine in another zone.
- `app/dashboard/services/schedule.py` builds APScheduler triggers to describe schedules in plain English
  ("At 09:00 and 18:00, on weekdays"), to list the next runs, and to validate jobs on save (an invalid
  trigger would make the bot's Apply fail). `POST /api/schedule/preview` powers the live preview in the job
  form; `GET /api/jobs?tz=<IANA zone>` adds the viewer's local equivalents of fixed cron times.
- The UI shows absolute times in the browser's zone or in UTC (toggle in the sidebar, remembered per
  browser). Every relative time ("5 min ago") shows the exact moment on hover.

## Achievements

- `GET /api/achievements` lists every achievement of `jobs/achievement/ach_list.py`: its last milestone and
  whether it was posted, the value now, the progress to the next milestone, its cut-off (threshold) and
  milestone scale, plus the post limit (cooldown) and `stale_after` from the `achievements` config section.
  A per-pool achievement gets a row per pool it has data for.
- The dashboard only reads what the bot's `AchievementsTracker` saves: the records (`Achievements:<key>`,
  the value at the last milestone) and the last fed values (hash `AchievementsLive`, rewritten at most once
  a minute, also for metrics under their cut-off). A record's `silent` flag marks a milestone saved without a
  post (a catch-up after `stale_after`). Until the bot has fed a metric, "now" is the value at its milestone.
- Statuses (`app/dashboard/services/achievements.py`, `build_row` is pure): `tracking`, `pending` (past the
  next milestone, the post is held back by the cooldown), `stale` (the next milestone will be silent),
  `below_threshold`, `no_data`.
- `POST /api/achievements/stale` (`{key, specialization, stale}`) makes the tracker take a metric for stale
  or for fresh by rewriting the record's `last_seen_ts` (0 or now); it is audited. A fresh metric already
  past its next milestone is posted on the next feed. A feed that crosses nothing clears a stale mark.
- `POST /api/achievements/preview` builds the post for every public channel in the dashboard process itself
  (the alert presenter under `Broadcaster.capture`, the card from the renderer) and stores it like a job
  preview. Modes: `next` (the next milestone), `last` (the saved record), `value` (any value of the metric).
  Nothing is sent and the records are not touched.

## Network halts

- `GET /api/halts?days=7` (up to 30) returns a row per halt mimir that was on in the period: its intervals, the
  number of halts, the time halted, the median and the longest halt, the median run between halts, and who changed
  it (a node address, or `auto` for the solvency checker and the slasher of THORChain).
- The history comes from the events of the RPC node (`app/dashboard/halts.py`), exact to the block. The first visit
  loads a month in the background: the answer has `syncing: true` until it is there. Then it is kept in Redis.
- The page: a timeline with a line per key (`HaltTimeline.vue`), halts per day, a table. Filters are in the URL.

## Status page and activity log

- `GET /api/summary` runs the health checks shown on the home page (`app/dashboard/services/summary.py`):
  scanner lag, stale / failing fetchers, failing or overdue jobs, unapplied config, scheduler errors in the
  last 24 h, disabled flags. Each check is a pure `evaluate_*` function with its thresholds as constants.
- Every change made through the dashboard is recorded in the `DashboardAudit` circular log (5000 entries,
  `app/dashboard/audit.py`) with the acting user and details (job edits store a field-by-field diff,
  flag changes store the old value). `GET /api/audit` reads it; the Activity page shows it.
- The user comes from nginx basic auth: nginx sets `X-Remote-User: $remote_user`. Without nginx the user is
  `local`.
- A deleted job can be restored from its Activity entry (`POST /api/jobs/restore` with the saved config); it
  is validated like a new job and needs Apply.
- The summary is polled once for the whole app, also in background tabs: the tab title shows the number of
  checks needing attention and the favicon gets a status dot.
- `GET /api/jobs` also returns each job's last 10 finished runs (from the scheduler log) and its own
  `is_dirty` flag (saved but not applied).
- Jobs and flags carry `last_change` (who changed them last through the dashboard and when, from the activity
  log; runs do not count). Flag changes can be reverted from Activity; that is a normal, audited change.
- `/jobs/new?from=<job id>` opens the job form pre-filled with a copy (it starts disabled).

## Calendar

- `GET /api/schedule/upcoming?days=7` (`app/dashboard/services/calendar.py`) lists every job's runs in the next
  days: cron and one-off jobs come from APScheduler triggers; interval jobs step from the bot's real next run
  (they count from Apply), or from "now" marked `approximate` when the job is not applied yet. Jobs firing more
  than 24 times a day are returned as `frequent` without individual runs.
- The Calendar page shows them as a week grid or a list in the display timezone and flags posts closer than a
  chosen window (5–60 min) to another job's post. Each job type has a colour and an emoji
  (`web/dashboard/src/jobTypes.js`, `JobTypeBadge.vue`), used across the dashboard.

## Alert preview and test channel

- Jobs can run in three modes (`app/lib/run_context.py`, carried in a ContextVar through the whole run):
  `normal` (a real post), `preview` (the Broadcaster captures the messages instead of sending; they are stored
  in Redis for an hour by `notify/alert_preview.py` and shown via `GET /api/previews/{run_id}`), and `test`
  (posts only to `broadcasting.test_channels`, bypassing gate flags and the startup delay).
- Previews and test sends never update job stats, run history or the "previous state" snapshots that the
  next real alert compares against (`PublicAlertJobExecutor._save_state`).
- `POST /api/jobs/{id}/run` and `POST /api/run-now` take `mode`; the Jobs page has Preview (eye icon) and
  "Send to test channel" (row menu); Run function defaults to Preview.

## Live updates

- `GET /api/events` is a Server-Sent Events stream. The bot publishes small JSON events to the Redis
  pub/sub channel `Dashboard:Events` (`app/lib/events.py`): `log` (scheduler log line), `scanner`,
  `fetchers`, `flags`, `run`. The dashboard holds one subscription and fans it out to browsers.
- Events are mostly "something changed" signals: views reload their data on them (`usePolling` with
  `refreshOn`), with a slow poll as a safety net. After a reconnect the client emits `resync` and every
  view reloads. Hidden tabs skip reloads and catch up when shown.
- "Run now" is asynchronous: `POST /api/jobs/{id}/run` and `POST /api/run-now` answer 202 with a run
  record; the dashboard waits for the bot's RPC answer in the background and publishes `run` events
  (`running` → `success` / `failed` / `timeout` / `error`). The bot tags that run's log lines with
  `run_id`. `GET /api/runs` lists recent runs.
