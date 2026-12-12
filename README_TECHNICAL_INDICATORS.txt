FINANDATA CUSTOMER - MARKET CHARTS & TECHNICALS UPGRADE

Files in this package:
- web_ui.py: updated backend market_data calculations and customer-safe response payload.
- static/customer.html: redesigned Technical Analysis Dashboard for the customer Market Charts & Technicals tab.

Indicator groups included:
1. Moving averages & price: SMA 20/50/200, EMA 9/20/50/200, VWAP.
2. Momentum: RSI 14, MACD, MACD signal/histogram, Stochastic %K/%D, CCI 20, Williams %R, ROC 12, MFI 14.
3. Trend strength: ADX 14, +DI, -DI, Supertrend (10,3) and direction.
4. Volatility: ATR 14, ATR %, Bollinger middle/upper/lower bands and band width.
5. Volume: latest volume, volume SMA 20, relative volume, OBV.
6. Daily support/resistance: existing previous-session pivot levels.

Data rules:
- Calculations use the OHLCV candles already retrieved by the existing market-data service.
- No third-party data feed or new credential is introduced.
- Indicators requiring more history remain unavailable (—) rather than being fabricated.
- Existing customer authentication and explicit response allowlist are retained.
- This is a read-only research view. No broker/order/trading logic is changed.

Deployment:
1. Back up the current web_ui.py and static/customer.html.
2. Replace web_ui.py with the supplied web_ui.py.
3. Replace static/customer.html with the supplied static/customer.html.
4. Commit and deploy on Render.
5. Open Customer > Market Charts & Technicals, select NIFTY or BANK NIFTY and an interval, then click Update chart.

Validation completed: Python compilation, JavaScript syntax check, duplicate HTML ID check and ZIP integrity check. Live Render/API validation has not been performed.
