FINANDATA CUSTOMER EXECUTION WORKSPACE UPDATE

Files in this package:
- static/customer.html: replaces the customer Order Desk with an Execution Workspace ticket.
- web_ui.py: adds customer-scoped paper order ledger endpoints.

Behaviour and safety:
- Paper mode only. Paper acceptance stores customer-scoped simulation records in SQLite.
- The paper order endpoints never call a broker order API.
- Live mode is disabled in this customer workspace; the disabled selector is not an authorization mechanism.
- The backend rejects non-paper execution_mode and validates selected accounts against the authenticated customer's own broker connections (or the local Finandata Paper Ledger).
- Previewing is client-side only and never writes an order. Accepting creates PAPER_ACCEPTED_NOT_FILLED records, not exchange orders or fills.
- Existing admin order preview/confirm routes and broker/trading logic are not modified.
- Current customer option-chain endpoint supports NIFTY and BANKNIFTY. GOLDM is intentionally not offered because the customer option-chain API currently supports only those two underlyings.
- Lot-size metadata is not present in the customer chain allowlist; the UI explicitly states this and does not invent a contract multiplier.

Deployment:
Replace both files at the matching paths, commit and push, then redeploy the Finandata web service on Render. Keep your existing persistent disk / DB_PATH configuration.

Validation performed locally: Python syntax compile, inline JavaScript syntax check, route/markup assertions, and ZIP integrity. No live Render, broker, or market-feed test was performed.
