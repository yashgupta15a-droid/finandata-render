# Finandata Global Indices review build

This review package adds a ninth administrator tab, **Global Indices**, to the supplied Finandata source.

## Changes
- Adds `/api/global-indices` in `web_ui.py`.
- Downloads Upstox's compressed Global Instruments JSON master and caches it for six hours.
- Requests quotes using Upstox Full Market Quotes V3.
- Displays the provider's per-instrument refresh interval (20/120/900 seconds) rather than claiming every quote is tick-by-tick real-time.
- Displays global index quotes, Brent, WTI and USD/INR from Upstox where present.
- Reuses the existing `/api/global-macro-quotes` endpoint for US 10-Year yield. That endpoint currently tries Yahoo Finance `^TNX` first and falls back to FRED `DGS10` daily data; FRED is not intraday.
- Adds a Global Indices page and refreshes it every 20 seconds while open.

## Files
- `web_ui.py` — updated backend file.
- `static/index.html` — updated admin dashboard file.

## Apply locally (after backup)
From `~/Desktop/finandata-render`:

```bash
cp web_ui.py web_ui.py.before_global_indices
cp static/index.html static/index.html.before_global_indices
cp /path/to/review/web_ui.py ./web_ui.py
cp /path/to/review/static/index.html ./static/index.html
python -m py_compile web_ui.py
```

Do not deploy this build until local review and live API tests pass. It does not change trading/order routes, broker credentials, authentication, database schema, or execution logic.

## Important limitations
- Upstox instrument latency is the provider's refresh interval, not a guarantee of instantaneous exchange ticks.
- Brent and WTI appear only if present in the downloaded Upstox Global Instruments master and the quote endpoint returns a price.
- US 10-Year yield is not listed in Upstox Global Instruments. The existing endpoint uses Yahoo Finance `^TNX` first, with FRED `DGS10` daily fallback. The dashboard should label the actual source/frequency.
- Verify Upstox's licensing terms before showing data to customers or redistributing it.
