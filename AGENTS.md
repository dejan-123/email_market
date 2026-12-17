# Project notes for agents

## Verification

- Install dependencies: `python -m pip install -r requirements.txt`
- Run tests: `python -m unittest discover -s tests -v`
- Compile check: `python -m py_compile app.py pipeline.py scheduler.py gmail_client.py sender.py importer.py drafts.py db.py config.py`

## Run commands

- Web dashboard with in-process scheduler: `python app.py`
- Standalone scheduler: `python scheduler.py`
- Import CSV: `python pipeline.py import leads.csv --generate-drafts --queue`
- Generate drafts: `python pipeline.py generate-drafts`
- Send due mail manually: `python pipeline.py send-due --force`
- Sync Gmail replies: `python pipeline.py sync-gmail`

## Architecture

- SQLite schema is created automatically in `data/leads.db` by `db.py`; `schema.sql` mirrors it for inspection.
- `EMAIL_MARKET_DB` overrides the database path.
- Gmail credentials come from `.env`; never commit `.env`.
- Automatic sending is disabled until enabled in Settings. Generated drafts remain `new`; only leads explicitly marked `draft_ready` by the user are sent automatically, plus previously failed `error` retries. The in-process scheduler checks every minute, while `/sender/tick` is available for external cron on a persistent server.
- Automatic sends trickle one email at a time: spacing = `send_every_hours * 3600 / send_batch_size` seconds between emails (minimum 60s). The clock (`last_auto_send_at`) is only consumed when an email is actually attempted. Automatic send activity is appended to `data/scheduler.log`. The app process must stay running for scheduled sends.
- Tracking links are only included when `PUBLIC_BASE` is a non-localhost public URL.
- LinkedIn avatars are retrieved best-effort through unavatar.io, cached in `data/avatars`, and fall back to initials. Anonymous unavatar lookups are rate-limited; `UNAVATAR_API_KEY` can be set in `.env`. Pages displaying avatars must retain the unavatar attribution link.

## Production deployment (Vercel + Neon Postgres)

- `DATABASE_URL` (or `POSTGRES_URL`/`POSTGRES_URL_NON_POOLING` from the Vercel Neon integration) switches the app from SQLite to PostgreSQL. All app SQL is SQLite-flavored; `db.py` translates placeholders (`?` → `%s`) and dialect differences.
- `api/index.py` is the Vercel serverless entry point; `vercel.json` rewrites all routes to it.
- The in-process scheduler never starts on serverless (it only runs under `__main__`). Hourly sending must be triggered by an external cron service (e.g. cron-job.org) hitting `/sender/tick` with `Authorization: Bearer CRON_SECRET`. Trickling still applies: each tick sends at most one email per spacing interval.
- Filesystem is ephemeral: avatars and scheduler.log go to `/tmp` automatically when `VERCEL` is set.
- `LEADPASS` is required in production — everything except login/tracking endpoints/sender_tick requires login.
- Data migration from local SQLite: `python migrate_to_pg.py <postgres-url>` (copies all tables including Gmail tokens, resets identity sequences).
- Local Postgres testing: `python run_pg_tests.py` spins up an embedded pgserver instance and runs the full suite against it.
- Add the production redirect URI `https://<your-app>.vercel.app/gmail/callback` in Google Cloud OAuth client settings.
