FINANDATA EQUITY RESEARCH - 10 STOCK / FUNDAMENTALS COVERAGE UPDATE

Files in this package:
- web_ui.py
- static/customer.html

Scanner / memory changes:
1. Equity Research now scans a maximum of 10 selected liquid NSE stocks per run.
2. Scan concurrency remains limited to 2 workers.
3. Upstox NSE instrument master is streamed incrementally; only selected symbols are retained.
4. Per-stock detail cache remains capped at 12 entries; scan cache at 6 entries.
5. Frontend displays the 10-stock scan scope and fundamental data coverage count.

Fundamentals improvements:
1. Upstox Company Fundamentals API remains the primary source for company profile,
   key ratios and consolidated income statement, balance sheet and cash-flow data.
2. Yahoo Finance remains a secondary field-level fallback for values not returned
   by Upstox (e.g. market cap, forward P/E, dividend yield and beta when available).
3. Revenue and earnings growth are calculated from consecutive reported periods
   when the provider's change percentage is absent.
4. ROE and ROA are derived from reported net profit and average balance-sheet values
   only when the Upstox key-ratio response does not supply them.
5. Gross margin is derived only when gross profit or cost-of-revenue line items are
   explicitly reported. It is not guessed from operating margin.
6. Debt/equity and current ratio use reported statement line items where available.
7. Missing fields are listed explicitly in the UI; values are never fabricated.
8. Official NSE corporate financial-results filings are the verification reference
   for reported company statements. Upstox and Yahoo are the automated data feeds.

Important data limitations:
- Forward P/E, dividend yield and beta are market-derived metrics, not financial
  statement line items; they may remain unavailable if Yahoo does not supply them.
- Gross margin may remain unavailable for service companies when gross profit or
  cost-of-revenue is not separately reported.
- Market cap may remain unavailable if Yahoo does not return it and the official
  instrument/statement data does not expose a usable paid-up share count.
- NSE publishes filings for verification; this patch does not scrape NSE's website
  or claim that every XBRL filing is automatically ingested.
- The scan covers 10 selected liquid symbols, not every NSE-listed company.

Deployment:
1. Extract this ZIP.
2. Replace the existing web service's web_ui.py.
3. Replace static/customer.html.
4. Commit and push, then redeploy the existing Render Web Service.
5. Do not replace main.py, Background Worker files, broker modules, or env vars.

No live Render or live provider API test was possible in this build environment.
No broker authentication, order placement, risk checks, Upstox/Zerodha trading,
or copy-trading code was intentionally changed.
