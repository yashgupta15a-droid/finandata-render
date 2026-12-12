FINANDATA EQUITY RESEARCH - RENDER 512 MB MEMORY FIX

Files in this package:
- web_ui.py
- static/customer.html

Root cause:
Render reported that instance wpnrs exceeded its 512 MB memory limit and was
terminated. The Equity Research scanner was concurrently fetching 48 stocks
with six worker threads. Its Upstox fallback also decompressed and parsed the
entire NSE instrument master into memory and retained every instrument row.

Changes:
1. Equity scan coverage reduced from 48 to 20 liquid coverage symbols per run.
2. Scan concurrency reduced from 6 worker threads to 2.
3. Upstox NSE instrument master is now read incrementally from the gzip stream.
   Only the symbols used by the Equity Research coverage set are retained.
4. Per-stock detail cache is capped at 12 recent entries.
5. Scan-result cache is capped at 6 entries.
6. Retains the earlier frontend diagnostic that detects HTML/text responses
   instead of throwing the unhelpful JSON parse error.

Deployment:
1. Extract this ZIP.
2. Replace the existing web service's web_ui.py.
3. Replace static/customer.html.
4. Commit and push, then redeploy the existing Render Web Service.
5. Do not replace main.py, Background Worker files, broker modules, or env vars.

Important:
- Scanner coverage is now 20 selected liquid NSE symbols per scan, not the full
  NSE listing. This is a deliberate memory/safety trade-off for the 512 MB plan.
- No live Render test or live Upstox provider test was possible here.
- The patch does not change order placement, broker authentication, risk checks,
  Upstox/Zerodha trading, or copy-trading logic.
