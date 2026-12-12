FINANDATA EQUITY RESEARCH — REBUILD

Files in this package
- web_ui.py
- static/customer.html

Baseline
- Backend: the latest uploaded web_ui(6).py
- Frontend: the latest uploaded customer.html

What changed
1. Added a customer-authenticated, read-only Equity Research tab.
2. Added NSE equity directory search using the NSE equity master CSV, with a
   fallback directory if the NSE archive is temporarily inaccessible.
3. Added next trading day, next week and next month scanner horizons.
4. Added sector filtering, scanner ranking, relative volume, RSI and trend.
5. Added individual stock research with a daily price chart, calculated
   technical indicators and Yahoo Finance fundamental/financial statement
   fields where the provider supplies them.
6. Market history requests no longer depend on Yahoo's screener endpoints.
   Each symbol is fetched independently from Yahoo Finance chart history;
   the backend attempts Upstox historical daily candles as a fallback.
7. Added caching to reduce repeated provider calls. Manual scan refresh uses
   refresh=1 and stock profiles are cached for 15 minutes.
8. Equity routes are customer-authenticated:
   /api/customer/equity/universe
   /api/customer/equity/scan
   /api/customer/equity/stock/{symbol}

Important coverage and data limitations
- The NSE directory is intended to search the exchange's equity master when
  that CSV is accessible.
- The automated scanner currently checks a diversified coverage basket of
  48 liquid NSE symbols per refresh; it does NOT calculate a ranking for every
  NSE-listed share. Directory search and scanner coverage are different.
- Sector tags are available for mapped symbols; other symbols can show
  Unclassified where the data provider does not supply a sector.
- Fundamental values and financial statements depend on Yahoo Finance
  quoteSummary coverage. Missing values are explicitly shown as unavailable.
- Yahoo Finance quotes may be delayed. Upstox history fallback requires the
  existing server-side market service credentials and NSE instrument master.
- Rankings are based on historical price returns and indicators. They are
  not forecasts, investment advice or guaranteed future performance.
- No broker order, copy-trading, position, or customer-account endpoints are
  called by Equity Research.

Validation performed
- Python syntax compilation passed.
- Frontend JavaScript syntax check passed with Node.js.
- New customer equity routes and page wiring were checked.
- Indicator calculations were exercised on synthetic OHLCV candles.
- No live Yahoo/NSE/Upstox provider calls or Render deployment were performed
  in this build environment. Validate provider access after deployment.

Deployment
1. Back up the existing web_ui.py and static/customer.html.
2. Replace them with the files in this package.
3. Commit and push the changes to your existing repository.
4. Redeploy the existing Render Web Service.
5. Sign in as a customer, open Equity Research, run the scanner and test a
   stock profile. Check Render logs if both Yahoo and Upstox history fail.

No database migration or new environment variable is required by this update.
Do not replace Background Worker files for this change.
