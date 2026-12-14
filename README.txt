FINANDATA — DAILY MTM + MANUAL ZERODHA REALISED P&L FIX

Files in this package
- web_ui.py
- static/index.html

What this patch changes
1. Adds the missing POST /api/positions/manual-realised endpoint. It saves today's Zerodha manual realised P&L in SQLite and replaces an earlier entry for the same date (no duplicate addition).
2. Returns the saved manual entry to the Positions page and includes it once in the daily/lifetime known realised P&L totals.
3. Extends GET /api/positions/payoff to fetch each underlying/expiry option chain once, attach the matching CE/PE IV to each open position, and return daily Black-Scholes MTM scenarios through expiry.
4. Supports the existing IV change (percentage points) control via the iv_shift query parameter. If a specific contract has no usable IV from the option chain, the response identifies the missing contract rather than silently inventing volatility.

Deployment
1. Back up the current Render application files.
2. Replace the project-root web_ui.py with the web_ui.py in this package.
3. Replace static/index.html with this package's static/index.html.
4. Keep all other files and Render environment variables unchanged.
5. Commit/push and redeploy the existing Render Web Service. Do not change the Background Worker start command for this UI-only patch.
6. After deploy, hard-refresh the browser (Cmd+Shift+R on Mac / Ctrl+Shift+R on Windows).

Validation performed
- Python syntax compilation passed for web_ui.py.
- JavaScript syntax checks passed for both inline script blocks in static/index.html.
- ZIP integrity check passed.

Important
- Daily MTM is an indicative Black-Scholes estimate, not broker MTM or a prediction. It holds each leg's fetched option-chain IV constant (plus the selected IV shift), uses the configured risk-free rate, and excludes fees, slippage, volatility-skew changes and market holidays.
- Daily MTM requires usable IVs for all legs in the selected portfolio/account/position. If Upstox does not return IV for a contract, the page now reports the affected symbol/strike.
- No broker order, copy-trading, risk-gate, account-token or live-trading code was intentionally changed.
- This package has not been deployed to or tested against your live Render service. Deployment must be completed from your repository.
