FINANDATA OPTION CHAIN ANALYTICS UPDATE

Changes in this revision:
- Removed the PUT/CALL OI ratio card.
- Removed the Total Call OI and Total Put OI cards.
- Added Top 5 Max Call OI Strikes and Top 5 Max Put OI Strikes for the selected underlying and expiry.
- Each ranking displays rank, strike, current OI, snapshot OI change (when available), and LTP.
- Rankings are sorted by current outstanding OI, highest first.
- Retained Estimated Max Pain, Total Option Volume, ATM Strike, OI buildup/unwinding, and the detailed option chain.

Deployment:
Replace static/customer.html and web_ui.py with the files in this package, then commit/push and redeploy the Finandata web service on Render.
web_ui.py is included unchanged from the preceding Option Chain Analytics package for version consistency.

Safety/data notes:
- Research-only display; no order or broker execution functionality is added.
- OI change is snapshot-to-snapshot based on available customer API data. A baseline must exist before change values are available.
- Top 5 rankings use the selected expiry's returned chain rows; they are not an intraday OI-change ranking.
- No live Render or broker-feed test was performed.
