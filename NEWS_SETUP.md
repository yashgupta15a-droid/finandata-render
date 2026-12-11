# Finandata Hybrid News Upgrade

## Files
- `main.py` — hybrid news collection, timestamp normalization, stale-item rejection, provider throttling and source health.
- `web_ui.py` — freshness-window and India/global filters in `/api/news`, recent-only overview headlines.
- `static/index.html` — Market Intelligence freshness monitor, age/scope filters and 3-minute tab refresh. Preserves the existing VIX-based NIFTY expected-range panel and ticker order.

## Render environment variables
Add these in Render Environment (never place API keys in source code or HTML):

- `NEWS_SECONDS=180`
- `NEWS_TIMEOUT_SECONDS=8`
- `NEWS_RETRIES=1`
- `NEWS_MAX_AGE_HOURS=48`
- `NEWSDATA_API_KEY=<your NewsData.io API key>`
- `FMP_API_KEY=<your Financial Modeling Prep API key>`
- `FINNHUB_API_KEY=<your Finnhub API key>`

The three provider keys are optional individually. Without a key, that provider is marked `NOT_CONFIGURED`; official and public RSS feeds continue to run. Provider plan entitlements and rate limits vary, so verify that your chosen plan includes the relevant endpoint before subscribing.

## Provider polling
- RSS sources: each collector cycle (default 3 minutes).
- NewsData.io Market: no more than once every 5 minutes.
- Finnhub General News: no more than once every 5 minutes.
- FMP Stock Latest: no more than once every 15 minutes.
- GDELT: no more than once every 15 minutes to reduce rate-limit errors.

## Deploy
1. Replace the repository root `main.py` with this `main.py`.
2. Replace the repository root `web_ui.py` with this `web_ui.py`.
3. Replace `static/index.html` with the supplied `static/index.html`.
4. Commit and push the changes.
5. Redeploy both the Render web service and the background worker from the same commit, keeping the existing persistent database and all broker/trading environment variables unchanged.
6. Add provider API keys in Render Environment and redeploy after saving them.

## Expected behavior
- Headlines older than `NEWS_MAX_AGE_HOURS` are rejected at ingestion.
- Items without a verifiable publication timestamp are not shown in the latest feed.
- The Market Intelligence tab defaults to the last 24 hours and offers 1h, 6h, 24h and 48h windows, plus India-only and Global-only scopes.
- The Overview tab shows only timestamped headlines from the last 48 hours.
- Source health distinguishes `OK`, `EMPTY`, `ERROR` and `NOT_CONFIGURED`.
- No broker order, copy-trading, risk-limit or execution logic is changed.
