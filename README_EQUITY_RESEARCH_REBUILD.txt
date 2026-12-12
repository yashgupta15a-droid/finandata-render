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
5. Added individual stock research with a daily price chart and calculated
   technical indicators. Fundamentals now use the official Upstox Company
   Fundamentals API (ISIN-based) as the primary provider, with Yahoo Finance
   used only as a secondary fill-in/fallback source.
6. Upstox fundamentals include company profile/sector, key ratios, yearly
   consolidated income statement, balance sheet and cash-flow statements.
   Revenue, growth, operating/net margins, EPS, P/E, P/B, ROE, ROA, current
   ratio, debt/equity and free cash flow are populated where the source reports
   the required line items. Market cap is calculated only when share capital,
   face value and a current price are available.
7. Fundamentals UI now identifies the provider, financial reporting period,
   and endpoint/fallback errors. Financial statements display their period and
   reported INR-crore units. Missing fields are not fabricated.
8. Market history requests no longer depend on Yahoo's screener endpoints.
   Each symbol is fetched independently from Yahoo Finance chart history;
   the backend attempts Upstox historical daily candles as a fallback.
9. Added caching to reduce repeated provider calls. Manual scan refresh uses
   refresh=1 and stock profiles are cached for 15 minutes.
10. Equity routes are customer-authenticated:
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
- The primary fundamentals provider is Upstox Company Fundamentals API. It
  requires the existing Upstox access token configured for the web service and
  an NSE instrument/ISIN mapping. If Upstox returns partial data, Yahoo Finance
  may fill selected missing fields; if Upstox fails entirely, Yahoo is tried as
  fallback. Provider status and errors are surfaced in the UI.
- Upstox's documented key-ratios endpoint provides P/E, P/B, ROA, ROE, ROCE and
  EV/EBITDA. The selected endpoints do not provide forward P/E, beta, or
  dividend yield; gross margin may also be absent from reported line items.
  These remain unavailable unless a secondary provider supplies them.
- Upstox statement monetary values are returned in INR crore. The dashboard
  converts revenue/free cash flow to INR for its summary cards and labels
  statement periods/units in the Financials tab.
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
- Python syntax, frontend JavaScript syntax and a mocked Upstox response-to-UI
  mapping test passed. No live Upstox/Yahoo/NSE provider call or Render
  deployment was performed in this build environment. Validate provider access
  after deployment; Upstox fundamentals API access and token validity must be
  confirmed in the Render web-service logs.

Deployment
1. Back up the existing web_ui.py and static/customer.html.
2. Replace them with the files in this package.
3. Commit and push the changes to your existing repository.
4. Redeploy the existing Render Web Service.
5. Sign in as a customer, open Equity Research, run the scanner and test a
   stock profile. Check Render logs if both Yahoo and Upstox history fail.

No database migration or new environment variable is required if the existing
Render web service already has a valid UPSTOX_ACCESS_TOKEN available to the
market service. The new code uses the same server-side Upstox read-only GET
helper as the existing historical-candle fallback. It does not call broker
order, positions, holdings or copy-trading APIs.
Do not replace Background Worker files for this change.
