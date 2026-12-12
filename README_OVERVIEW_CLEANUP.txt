Finandata Customer Overview cleanup

Files:
- static/customer.html

Changes:
1. Removed the four-card Overview summary row containing Access mode, broker connections, headline count and order execution status.
2. Redesigned Portfolio P&L into three clear metric cards with consistent spacing and responsive mobile layout.
3. When P&L data is unavailable, displays a neutral dash instead of a large "Unavailable" label, explains why data is missing, and directs the customer to Profile & Brokers / broker data connection.
4. Partial coverage is clearly identified; missing components are not estimated or silently treated as zero.
5. Removed now-unneeded profile and headline API calls from the Overview P&L refresh routine. P&L still uses only the signed-in customer's broker and paper-position endpoints.

Deployment:
Replace static/customer.html in the Finandata project and redeploy the Render web service.

No web_ui.py, broker authentication, trading, order execution, customer API authorization, or database logic was changed.

Validation performed:
- Extracted inline JavaScript passed `node --check`.
- Checked the removed summary row and stale DOM references are absent.
- No live Render/browser test has been performed.
