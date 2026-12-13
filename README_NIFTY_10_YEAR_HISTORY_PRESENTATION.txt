FINANDATA — NIFTY 10Y HISTORY PRESENTATION UPDATE

This update polishes the existing NIFTY/BANK NIFTY ten-year daily history view in both Admin Terminal and Customer Workspace.

Files in this package:
- web_ui.py: included unchanged from the existing ten-year history build; backend endpoints are not modified in this presentation-only update.
- static/index.html: Admin navigation now reads “NIFTY 10Y History”; daily market statistics have a redesigned, sticky, zebra-striped table, color-coded OHLC and percentage pills, and a clearer session-count header.
- static/customer.html: fixes the stale “six years” helper text and applies matching table presentation to the ten-year history section.

Metric definitions remain unchanged:
- Gap % = (Open / previous trading-day Close - 1) * 100
- Intraday movement % = (High - Low) / Open * 100
- Daily return % = (Close / previous trading-day Close - 1) * 100

Index volume values returned as zero are displayed as “—” in the UI because zero volume is not useful as a traded-volume figure for the index. The CSV output is unchanged and preserves source values.

Deployment:
1. Replace web_ui.py and static/index.html and static/customer.html with the files in this ZIP.
2. Commit and push to the connected repository.
3. Redeploy the Render Web Service.
4. Refresh the Admin Terminal; the sidebar should show “NIFTY 10Y History”.

This is a UI-only update; no broker, token, trading, copy-trading, risk, or market-data endpoint logic is changed. Live data is not validated by this package.
