# Finandata Customer Workspace – read-only release

## What this release does
- Keeps customer registration, separate customer login, and administrator approval.
- Replaces the simple customer landing page with a Finandata-style research dashboard.
- Adds customer-only, authenticated, read-only endpoints for index ticker, option chain, and global indices.
- Includes market overview, NIFTY/BANK NIFTY charts and technicals, option chain, global indices, and market news.

## Customer restrictions
- No Order Desk, order preview, order submission, order modification, cancellation, positions, P&L, margins, account balances, account/copy controls, risk manager, broker-health, broker credentials, or owner account information are included in the customer UI.
- Customer API responses use explicit allowlists. Customer sessions are separate from administrator sessions.
- Existing private APIs continue to require the existing administrator authentication; customer cookies are not accepted by the administrator authentication dependency.
- Do not add customer dependencies to any order or owner-account endpoints.

## Files
- `web_ui.py` – customer-only read-only API additions on top of the signup/approval backend.
- `static/customer.html` – complete customer workspace.
- `static/customer_register.html`, `static/customer_login.html`, `static/admin_customers.html`, `static/login.html` – retained signup/approval pages.

## Apply
1. Back up your current repository and persistent database.
2. Replace root `web_ui.py` with this package's `web_ui.py`.
3. Copy all included `static/` files into your repository's existing `static/` directory. Keep your existing `static/index.html` unchanged; it remains the private administrator terminal.
4. Run `python -m py_compile web_ui.py`.
5. Test with a new customer: register, approve at `/admin/customers`, sign in at `/customer/login`, and verify the workspace.
6. Test that `/api/customer/market`, `/api/customer/chain`, `/api/customer/ticker`, `/api/customer/global-indices`, and `/api/customer/news` work after customer login. Verify customer session cannot access `/api/positions`, `/api/orders`, `/api/margins`, `/api/risk`, `/api/overview`, or any `/api/trades/*` endpoint.
7. Commit and deploy to Render only after local review. This package has not been deployed.

## Notes
- Market data availability and provider refresh intervals depend on Upstox. Customer access does not imply tick-by-tick data.
- Verify your market-data provider's terms and any exchange licensing requirements before redistributing live market data to customers.
- No changes are made to broker order routing, copy trading, trading risk logic, credentials, or Telegram worker.


## Premium customer UI update
- Refreshed the customer terminal visual system to align with the administrator terminal's institutional navy/gold design while preserving a separate customer shell.
- Grouped navigation into Market Monitor, Analysis & Portfolio, and Account.
- Added richer option-chain analytics: total call/put OI, PCR, estimated max pain, and near-spot strike filtering. Max pain is an indicative calculation from displayed OI, not an exchange-published value.
- Added paper and broker P&L summary cards and positive/negative visual treatment. Broker metrics use only the authenticated customer's linked account responses.
- Added client-side news search and impact/sentiment filtering.
- Added strategy quick presets for the existing single-leg expiry payoff calculator.
- No administrator pages or admin data APIs were added to the customer interface. No broker order API was added.
