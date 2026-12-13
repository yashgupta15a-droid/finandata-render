FINANDATA — NIFTY 10-YEAR DAILY HISTORY & DAILY MOVEMENT METRICS

Replace these files in your repository:
- web_ui.py
- static/index.html
- static/customer.html

Included in Admin Terminal and Customer Workspace:
- 10 years of actual daily candles for NIFTY 50 and BANK NIFTY.
- Open, High, Low, Close and Volume.
- Gap % and intraday movement % for every trading session.
- Daily close-to-previous-close return %.
- KPI cards for trading sessions, latest close, 10-year high/low, latest gap, intraday range and daily return.
- Improved price-history chart, green/red performance values, and full CSV export.

Definitions:
- Gap % = (Today Open / Previous Trading Day Close - 1) * 100.
- Intraday movement % = (Today High - Today Low) / Today Open * 100. This measures the session's high-low range relative to its open; it is not the close-to-close return.
- Daily return % = (Today Close / Previous Trading Day Close - 1) * 100.
- For the first returned session, gap and daily return are blank because the preceding close is outside the requested range.

Data/account/security:
- Upstox V3 Historical Candle API, daily interval.
- Uses copy_trading.MASTER_TOKEN and existing market-service transport/tunnel.
- Customer page uses the authenticated customer endpoint as the owner’s personal workspace. Restrict customer approvals if this must remain private.
- No simulated prices. No changes to order placement, copy trading or risk controls.
- Six-hour server cache.

Deploy by replacing the three files, committing/pushing, and redeploying the Render Web Service. This package is syntax-checked locally; live Upstox/Render behaviour is not verified here.
