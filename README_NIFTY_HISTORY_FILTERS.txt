FINANDATA — NIFTY 10-YEAR HISTORY FILTERS

Updated files:
- web_ui.py (included unchanged from the existing 10-year history package)
- static/index.html (Admin Terminal filters)
- static/customer.html (Customer Workspace filters)

Filters added to both interfaces:
- From date / To date
- Opening gap: all, gap up, gap down, near-flat (within +/-0.10%)
- Daily return: all, positive, negative, near-flat (within +/-0.10%)
- Minimum intraday movement: any, >=0.50%, >=1.00%, >=1.50%, >=2.00%
- Apply and Reset controls
- Visible session count updates after filtering
- CSV download exports only the currently visible/filtered rows

Filtering is performed in the browser on the already-loaded ten-year candle history.
No API, broker token, market-data, order, risk, or copy-trading logic is changed.

Deployment:
Replace the three corresponding repository files with the files in this ZIP,
commit/push, and redeploy the Render Web Service.

Validation performed: inline JavaScript syntax checks and ZIP integrity check.
No live Upstox or Render deployment test was performed.
