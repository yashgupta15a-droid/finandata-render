FINANDATA CUSTOMER - MARKET CHARTS & TECHNICALS UPGRADE

Files in this package
---------------------
1. web_ui.py
   - Expands the read-only /api/market calculations.
   - Exposes the expanded indicator values through the existing customer-safe
     /api/customer/market endpoint. The customer endpoint continues to return
     only its explicit safe allowlist.
   - Retains the index ticker change/previous-close fallback from the preceding
     ticker repair patch.

2. static/customer.html
   - Replaces the four-field technical summary in Market Charts & Technicals
     with grouped indicator panels.
   - Keeps the existing Overview/P&L cleanup and customer workspace layout.
   - Supports both NIFTY 50 and BANK NIFTY and the existing 1, 5 and 15 minute
     interval selectors.

Indicators shown
----------------
Trend / moving averages:
  EMA 9, 20, 21, 50, 100, 200; SMA 20, 50, 100, 200; Supertrend (10, 3).
Momentum:
  RSI 14; MACD (12, 26, 9), signal and histogram; Stochastic %K/%D;
  CCI 20; Williams %R 14; ROC 12; MFI 14.
Volatility / directional strength:
  ADX 14; +DI/-DI; ATR 14 and ATR%; Bollinger Bands (20, 2), %B and width.
Volume / participation:
  Session VWAP; OBV; relative volume (20); latest candle volume.
Levels:
  Daily classic pivot, R1-R3 and S1-S3.

Data and calculation notes
--------------------------
- The backend combines recent historical minute candles with the current
  intraday feed when the provider returns both. It calculates indicators from
  the available combined history and returns only the latest 180 candles for
  chart rendering.
- Longer-lookback values such as EMA/SMA 200 require at least 200 candles.
  Values remain shown as an em dash when history is insufficient.
- VWAP, MFI, OBV and relative volume require usable volume data. Index feeds
  sometimes return zero volume; those volume-derived values are intentionally
  left unavailable rather than fabricated.
- The endpoint remains read-only. No broker order, portfolio, copy-trading,
  account-routing, authentication or database logic is changed by this upgrade.
- Existing NIFTY/BANK NIFTY candle source and Upstox quote source are retained.

Deployment
----------
1. Replace the project's web_ui.py with this package's web_ui.py.
2. Replace static/customer.html with this package's static/customer.html.
3. Commit and push the changes, then redeploy the Finandata web service on
   Render. The Background Worker does not need a change for this UI update.
4. Sign in to the customer workspace, open Charts & Technicals, select NIFTY
   50 or BANK NIFTY and an interval, then click Update chart.

Validation performed
--------------------
- Python compilation passed for web_ui.py.
- JavaScript syntax check passed for the inline customer script.
- Synthetic OHLCV calculation test passed, including EMA/SMA 200, RSI, MACD,
  ADX, Bollinger Bands, relative volume and Supertrend.
- Customer market endpoint allowlist remains in place.
- ZIP integrity checked before delivery.

No live Upstox or Render deployment test was performed in this environment.
