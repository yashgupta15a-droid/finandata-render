FINANDATA — NIFTY 6-YEAR DAILY HISTORY

Files to replace in your existing repository:
- web_ui.py
- static/index.html
- static/customer.html

What is added:
- New Admin Terminal page: NIFTY 6Y History.
- New six-year daily history panel in Customer Workspace > Charts & Technicals.
- NIFTY 50 and BANK NIFTY selector.
- Daily Open, High, Low, Close, Volume and daily close-to-previous-close return.
- Six-year closing-price line chart, summary metrics and full CSV export.
- Server-side six-hour cache to reduce repeated Upstox requests.

Data source and account:
- Upstox V3 Historical Candle API, daily interval.
- Uses copy_trading.MASTER_TOKEN explicitly (MASTER_UPSTOX_ACCESS_TOKEN).
- Uses the existing main.upstox_transport transport, preserving configured network/tunnel routing.
- Does not use simulated values and does not change order, copy-trading or risk logic.
- The customer endpoint requires an approved customer session. As requested, it exposes the owner's Master-account historical market data inside your personal customer workspace. Ensure no other customer accounts are approved if this workspace is intended only for you.

Calculation:
Daily return (%) = (current daily close / previous trading day's close - 1) * 100.
The first returned session has no prior close within the requested six-year range, so its return is blank.

Deploy:
1. Replace the three files above.
2. Commit and push to your Render-connected repository.
3. Redeploy the Finandata Web Service.
4. Admin: open NIFTY 6Y History. Customer: open Charts & Technicals.
5. Select NIFTY 50 or BANK NIFTY and load history.

The code has been syntax-checked locally but not tested against your live Upstox account or deployed to Render.
