# Weekly knowledge refresh (keep Scout trained)

`refresh_knowledge.py` re-ingests the player pool, runs a SCOUT research pass,
collects the IPL's new media advisories and trains SCOUT, all
against the **already-running** web service, so Scout's vector store, players
table and the `stat_updates` change log stay current. Run it weekly.

It only triggers the service's admin endpoints over HTTP — it does not load the
models itself — so a cron run is cheap and fast (no cold model load).

## What one run does
1. `POST /api/v1/ingest` — rebuilds the pool and stamps every player's
   `updated_at` to the run time (set `REFRESH_INGEST=0` to skip).
2. `POST /api/v1/scout/research` — fetches fresh data, embeds it into
   `scout_research`, and writes a `stat_updates` row for each stat it changes.
3. `POST /api/v1/scout/news/collect` — reads up to 40 new advisories on
   iplt20.com and adds their trades, injuries and replacements to the news
   ledger (set `REFRESH_NEWS=0` to skip).
4. `POST /api/v1/scout/train` — trains SCOUT once on all of the above, and waits
   for it. The job fails if training does not finish.

All are admin-gated, so the job sends `X-Admin-Key: $ADMIN_API_KEY`.

## Environment
| Var | Purpose |
|-----|---------|
| `AUCTONIQ_URL` | Base URL of the running service, e.g. `https://auctoniq.up.railway.app`. Falls back to `RENDER_EXTERNAL_URL`, then `http://localhost:8001`. |
| `ADMIN_API_KEY` | Must match the web service's `ADMIN_API_KEY`. |
| `REFRESH_SEASONS` | `seasons_back` for research (default `3`). |
| `REFRESH_INGEST` | `1` (default) re-ingest first; `0` to skip. |

## Schedule it on Railway (weekly)
Railway runs a service's start command on a cron and then exits:

1. In your Railway project: **New → Empty Service** (or **+ → Cron**), from this repo.
2. **Settings → Cron Schedule:** `0 3 * * 0` (Sundays 03:00 UTC).
3. **Start command:** `python ipl_auction_rag_backend/scripts/refresh_knowledge.py`
4. **Variables:** set `AUCTONIQ_URL` to your web service's public URL and
   `ADMIN_API_KEY` to the same value the web service uses.

That is the one dashboard step that can't live in the repo (it's your Railway
project config). Everything the job does is in `refresh_knowledge.py`.

### Lighter alternative (no extra service)
Any external scheduler can do the research step (and the training after it) with one request — e.g. a GitHub Actions
workflow on a weekly `schedule:` trigger, or cron-job.org:

```bash
curl -fsS -X POST -H "X-Admin-Key: $ADMIN_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"seasons_back":3,"apply_to_players":true}' \
  "$AUCTONIQ_URL/api/v1/scout/research"
```

## Run it by hand
```bash
AUCTONIQ_URL=http://localhost:8001 ADMIN_API_KEY=... \
  python ipl_auction_rag_backend/scripts/refresh_knowledge.py
```
