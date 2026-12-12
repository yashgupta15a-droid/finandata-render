FINANDATA PRIVATE NIFTY 500 SCANNER — OWNER-ONLY FIRST RELEASE

Files in this package:
- web_ui.py
- static/customer.html
- static/private_scanner.html

WHAT THIS BUILDS
- Owner-only scanner page: /private-scanner (requires the existing Finandata admin login).
- NIFTY 500 constituents loaded from the official Nifty Indices constituent CSV.
- Two separate research modes:
  1. Intraday: Upstox 5-minute candles, session VWAP, EMA 9/20/50, RSI, MACD histogram,
     relative 5-minute volume and 12-bar breakout/breakdown checks.
  2. Positional: Upstox daily candles, EMA trend, RSI, MACD, relative volume,
     1-week/1-month/3-month returns and 20-day breakout/breakdown checks.
- Batch processing is capped at 10 symbols with at most 2 concurrent workers.
- One background job at a time; the browser receives a job ID immediately and polls status.
- Results and batch cursors are persisted in the existing SQLite database at DB_PATH.
- Each mode rotates through the NIFTY 500 in batches of 10 (up to 50 batches per full cycle).
- No order placement, broker positions, risk engine, or copy-trading calls are made.

UPSTOX DATA / LICENSING BOUNDARY
- Upstox market data is used only by the owner-authenticated /private-scanner page and
  /api/private-scanner/* endpoints, protected by the existing _auth admin session.
- Existing customer-facing equity scan and stock-detail endpoints now return HTTP 503
  with a clear licensing message. The customer Equity Research page displays that notice.
- Customer accounts cannot access the private scanner APIs because they require _auth,
  not _customer_auth.
- Do not publish, share, or expose this private scanner page/results to customers.
- A customer-facing scanner must be built separately after an exchange-authorised data
  vendor contract permits display/redistribution to end users.

DATA / TECHNICAL NOTES
- Official constituent source: https://www.niftyindices.com/IndexConstituent/ind_nifty500list.csv
- Upstox intraday candle endpoint: /v3/historical-candle/intraday/{instrument_key}/minutes/5
- Upstox positional endpoint: /v3/historical-candle/{instrument_key}/days/1/{to_date}/{from_date}
- Intraday outside market hours falls back to recent historical 5-minute bars and is labelled.
- The scanner uses the existing main.up_get transport so the configured Upstox connection/tunnel
  is reused; the access token is not duplicated or copied into this package.
- Scanner jobs run in a daemon thread inside the existing FastAPI process. If Render restarts,
  completed results remain in SQLite; an interrupted batch can be run again.
- Only one batch runs at a time. Results are updated per symbol and survive process restarts.
- This release does not schedule automatic scanning. Click Run next 10 to process each batch.

DEPLOYMENT
1. Extract the ZIP into your project.
2. Replace web_ui.py.
3. Replace static/customer.html.
4. Add static/private_scanner.html.
5. Do not replace main.py, Background Worker files, trading.py, copy_trading.py,
   option_desk.py, risk_engine.py, or broker authentication files.
6. Commit and push; redeploy the existing Render Web Service.
7. Sign in to the owner/admin terminal and open https://YOUR-DOMAIN/private-scanner.
8. Run Intraday or Positional batches. Each click processes up to 10 names.

REQUIRED EXISTING SETTINGS
- Existing FINANDATA_WEB_USERNAME and FINANDATA_WEB_PASSWORD.
- Existing UPSTOX_ACCESS_TOKEN available to main.py.
- Existing DB_PATH / persistent Render disk.
- No new environment variables or database migration command required; tables are created lazily.

VALIDATION / LIMITATIONS
- Python syntax and frontend JavaScript syntax are checked in the build package.
- Synthetic indicator calculations and SQLite schema are tested locally.
- Live Upstox access, live Nifty Indices CSV access, and Render deployment cannot be tested here.
- NIFTY 500 membership is refreshed from the provider CSV at most once per day; stale cached
  constituents are used if the source temporarily fails after a successful prior fetch.
- 500 stocks require up to 50 batches per mode for a complete cycle. No claim is made that all
  500 stocks are rescanned on each click.
- Technical scores are screening rules, not predictions or investment recommendations.
