FINANDATA CONSOLIDATED CUSTOMER UPGRADE

This package combines the Equity Research upgrade with the latest customer Overview cleanup, Portfolio P&L presentation, Global Markets redesign, and USD/INR quote fallback.

Files to replace in your existing Render Web Service repository:
- web_ui.py
- static/customer.html

Included:
- Equity Research tab, NSE equity search, sector filter, next-day/week/month watchlists, company fundamentals, financial statements and technical indicators.
- Overview summary cards removed; Portfolio P&L shows combined, realised and unrealised values, update time, and unavailable/partial/data status.
- Global Markets macro cards for US 10Y, MCX CRUDEOIL FUT and USDINR FUT, plus region-filtered global indices. No WTI or Brent cards.
- Ticker order remains NIFTY 50, INDIA VIX, BANK NIFTY.
- USD/INR uses Upstox MCX USDINR futures when available, with a clearly labelled delayed Yahoo USD/INR spot fallback if the futures quote is unavailable.
- Customer market quote change fields are mapped consistently; index change can fall back to the prior daily close when the quote omits it.
- The customer Upstox standard OAuth token fix is preserved.

No broker order, copy-trading, risk, or admin trading logic was intentionally changed. Equity Research remains read-only. No new environment variables or database migrations are required.

Deployment: replace the two files, commit and push, then redeploy the existing Render Web Service. Do not replace the Background Worker files.

Limitations: Equity watchlists rank the provider's available screener candidate subset, not every NSE-listed stock on each refresh. Yahoo/NSE availability and fundamentals coverage vary by symbol. Validate live market feeds after deployment.
