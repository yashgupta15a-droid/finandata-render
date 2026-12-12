FINANDATA CUSTOMER OPTION CHAIN & OI ANALYTICS UPGRADE

Files in this package
- static/customer.html
  Redesigned Option Chain workspace with Indian number formatting, grouped CE/PE columns,
  LTP, bid/ask, IV, Delta, OI, OI change and volume; ATM highlighting; strike-range filter;
  PCR, total OI, estimated max pain, max call/put OI strikes, total volume; and Top 5 OI
  buildup / Top 5 OI unwinding panels.
- web_ui.py
  Extends the existing customer-only option-chain endpoint to persist shared market-data
  OI snapshots and calculate OI change versus the previous snapshot for the same symbol,
  expiry, strike, option side and trading date. This does not read customer broker positions.

Important OI methodology
- First chain load of the day establishes the baseline; OI change is not available until
  the next chain refresh.
- Subsequent OI changes are measured against the previous snapshot captured by Finandata.
  They are NOT the exchange-published change in OI from the prior trading session.
- Positive changes are listed as OI buildup; negative changes as OI unwinding.
- Top 5 lists rank all CE and PE strikes together by absolute OI change and show the option
  side so the user can distinguish calls from puts.
- The option-chain endpoint is customer-authenticated and uses the shared market-data feed.
  No broker order APIs, order execution, modification, cancellation or copy-trading logic
  were changed.

Deployment
1. Replace static/customer.html and web_ui.py in the Finandata repository.
2. Commit and push the changes.
3. Redeploy the Finandata web service on Render.
4. Open Customer Workspace > Option Chain, select NIFTY or BANK NIFTY and an expiry, then
   click Load / Refresh chain. Refresh again after new market data has arrived to calculate
   OI changes and populate the Top 5 panels.

Validation performed locally: Python compile, inline JavaScript syntax check and ZIP
integrity check. No live Render, broker or market-feed test was performed.
