FINANDATA — NIFTY 10Y HISTORY FILTER VISIBILITY FIX

Replace:
  web_ui.py
  static/index.html
  static/customer.html

This update makes the NIFTY 10Y History filter panel explicitly visible in both
Admin Terminal and Customer Workspace, and adds an explicit CSS rule so rows
hidden by the filter logic are actually removed from table layout even when
global table styles override the browser's default [hidden] behavior.

Filters:
- From date / To date
- Opening gap: all / gap up / gap down / near-flat
- Daily return: all / positive / negative / near-flat
- Minimum intraday move: any / 0.50% / 1.00% / 1.50% / 2.00%
- Apply filters / Reset
- Matching session count
- CSV export respects currently visible (filtered) rows

Deploy all three files together, commit and redeploy the Render Web Service.
After deployment, hard-refresh the browser (Cmd+Shift+R on Mac / Ctrl+Shift+R
on Windows). If the filters still do not appear, verify that the deployed
static files are served from the same repository path being replaced.
