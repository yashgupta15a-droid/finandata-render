FINANDATA EQUITY RESEARCH — ADMIN LIVE SNAPSHOT + CUSTOMER MARKET-CAP FILTERS

FILES
- web_ui.py
- static/customer.html
- static/private_scanner.html

ADMIN / OWNER
- The existing admin terminal root injects a Private Equity Scanner link into the current static/index.html at response time. No static/index.html replacement is included.
- /private-scanner and /api/private-scanner/* remain protected by the existing owner _auth dependency.
- Each 10-stock batch now requests one Upstox Full Market Quotes snapshot for the batch. The owner page also refreshes LTP/change for already-scanned symbols every 60 seconds while the page is visible, and has a manual refresh button. This is repeated exchange quote snapshots, not a continuous WebSocket stream.
- Intraday technicals continue to use current-day 5-minute candles; positional technicals use daily candles.
- Market cap is derived only when ISIN, face value and latest reported paid-up equity share capital are available. It is calculated in ₹ crore as (share capital ₹ crore / face value) × latest quote. Missing inputs remain unavailable.
- Market-cap filter thresholds are scanner-defined: Large >= ₹20,000 Cr; Mid ₹5,000–20,000 Cr; Small < ₹5,000 Cr. These are not official AMFI categories.
- Sector/industry values are from the NIFTY 500 constituent file.
- The scanner is research-only and never places orders.

CUSTOMER
- Customer Equity Research remains in clearly labelled DEMO mode.
- Customer sector and market-cap filters are enabled using deterministic synthetic demo market-cap bands and values. No Upstox prices or private scan results are exposed.
- Demo market cap is synthetic and must not be interpreted as real company data.

DEPLOYMENT
1. Replace web_ui.py.
2. Replace static/customer.html.
3. Replace static/private_scanner.html.
4. Do not replace main.py, Background Worker files, copy_trading.py, option_desk.py, risk_engine.py, or static/index.html.
5. Commit, push and redeploy the existing Render Web Service.

No new environment variables or DB migration are required; new scanner tables are created lazily. Existing tables and trading/copy-trading flows are not modified.

VALIDATION
Python/JavaScript syntax, endpoint contract smoke checks and ZIP integrity should be run before deployment. Live Upstox requests and Render deployment are not tested in this package build.
