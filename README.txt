FINANDATA — Closed / realised positions (today) fix

Files
- web_ui.py: adds closed_positions_by_account to GET /api/positions.
- copy_trading.py: current uploaded copy-trading module, included unchanged.
- static/index.html: current uploaded admin UI, included unchanged; it already renders closed_positions_by_account.

What changed
- The backend now fetches today's closed/partly closed position rows independently for the four configured accounts: Upstox master, Upstox follower 1, Upstox follower 2, and Zerodha.
- Upstox uses /v2/portfolio/short-term-positions for each configured Upstox token.
- Zerodha uses /portfolio/positions day rows and reconciles with /trades when needed. FIFO tradebook P&L is explicitly labelled as an estimate.
- Account failures are shown as account-level ERROR / NOT CONFIGURED rather than silently hiding the section.
- This is read-only. No order placement, modification, cancellation, copy-trading, or risk-gate logic was changed.

Deployment
1. Back up the currently deployed web_ui.py and static/index.html.
2. Replace the project-root web_ui.py with this package's web_ui.py.
3. Replace static/index.html with this package's static/index.html.
4. The included copy_trading.py is the exact file uploaded for compatibility review; it is included unchanged. Replace the deployed copy_trading.py only if it is the same project version you intend to deploy. Do not overwrite a newer file with an older one.
5. Commit and push, then redeploy the existing Render Web Service.
6. Open Positions and hard-refresh the page (Cmd+Shift+R on Mac).

Validation
- Python syntax compilation passed for web_ui.py and copy_trading.py.
- Frontend JavaScript syntax should be checked in deployment CI; this package has not been tested against live Upstox/Kite API responses or the live Render service.
- Broker permissions, credentials, and endpoint availability determine whether each account returns rows.

Additional correction — Today's Total P&L
- Adds the today_total_pnl object expected by the current frontend card. Previously the frontend looked for this key, but the backend only returned lifetime total_pnl, so the card always displayed Unavailable.
- Calculates today's total as today's realised P&L + current open-position unrealised P&L, only when both components are available.
- If the daily_pnl capture has no realised rows, uses the closed-position detail rows as a fallback; it does not add this fallback on top of daily_pnl rows, avoiding double counting.
- Reports completeness separately; partial broker coverage is not labelled complete.
