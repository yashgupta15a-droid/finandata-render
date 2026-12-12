Finandata – USD/INR latest-price fallback

Files in this package:
- static/customer.html: labels the USD/INR quote as “Latest available · delayed” when the Yahoo spot fallback is used, and displays the source, observation time and fallback note.
- web_ui.py: adds a Yahoo Finance USDINR=X daily-history fallback (5 days, daily interval) to the existing global macro endpoint. The customer market overview continues to prefer a valid Upstox MCX USDINR futures quote; when that is unavailable, it uses the latest available Yahoo Finance USD/INR spot observation and includes its timestamp and a clear delayed/non-real-time disclosure.

Deployment:
Replace both files at their matching paths, commit/push, and redeploy the Finandata web service on Render.

Notes:
- This is a read-only market-data fallback. It does not change broker connectivity, order placement, risk controls, or trading logic.
- The Yahoo Finance spot quote is not the same instrument as MCX USDINR futures and may be delayed. The UI identifies the source and quote timestamp.
- Validation performed locally: Python syntax compilation, customer HTML inline JavaScript syntax check, and ZIP integrity. No live Render/Yahoo/Upstox feed test was performed.
