FINANDATA STRATEGY BACKTESTING — API RESPONSE + MASTER TOKEN FIX

Replace these files in your repository:
1. web_ui.py
2. static/index.html
3. static/backtest.html

This update fixes two issues in the expired-instrument API integration:
- Upstox's expiry/contract endpoints return `data` as a list. The previous
  wrapper expected a dictionary and rejected valid responses.
- Backtesting now explicitly uses copy_trading.MASTER_TOKEN, rather than the
  general market service token, so the Plus-enabled Master account is used.

The request still uses the existing upstox_transport and main.UP base URL.
No broker order, copy-trading, risk, or live-trading functions were changed.

Render checks:
- Confirm MASTER_UPSTOX_ACCESS_TOKEN is configured in the environment used by
  copy_trading.py (do not paste the token into chat).
- Redeploy the Web Service.
- Open Admin Terminal > Strategy Backtesting > Check data availability.

If the Master token is missing, the endpoint now reports that explicitly.
If Upstox rejects the token or endpoint, the provider's HTTP/API error is
returned rather than the old generic "unexpected response" message.
