FINANDATA — MARKET REGIME SCORE + VWAP FIX

WHAT CHANGED
1. Added a composite NIFTY/BANK NIFTY Market Regime Score from -100 to +100.
   - Score >= +20: Bullish
   - Score <= -20: Bearish
   - Between -20 and +20: Sideways
   - Fewer than 20 available signal-weight points: Insufficient data
   Inputs include EMA20/50/200 structure, price vs EMA20, RSI, MACD histogram,
   ADX with +DI/-DI, price vs VWAP, Supertrend, and high relative-volume direction.
   The score is normalised only across signals available in the current data.
2. Fixed VWAP source handling for index instruments. NSE index candles commonly
   report volume=0, so a normal index VWAP cannot be calculated from those candles.
   The backend now fetches the configured matching index-futures candles, aligns
   their volume to index candles by timestamp, and weights NIFTY spot typical prices
   by those futures volumes. This is explicitly labelled as a futures-volume proxy.
3. Relative volume, OBV and other volume-based calculations use the aligned futures
   volume proxy when available. The API reports volume_source, vwap_source,
   vwap_position, futures_volume_candles and futures_instrument_configured.
4. If futures volume is missing, VWAP remains unavailable and the UI explains why;
   no synthetic or guessed volume is created.
5. Added the regime score and VWAP source/status to admin and customer dashboards.

RENDER ENVIRONMENT
- NIFTY_FUTURES_INSTRUMENT_KEY: Upstox instrument_key for the currently active
  NIFTY futures contract. The contract must be rolled when the active contract changes.
- BANKNIFTY_FUTURES_INSTRUMENT_KEY: optional matching Bank Nifty futures key.
The backend already reads these environment variables in main.py; this patch now
uses them in the technical indicator endpoint. Confirm the NIFTY key is populated
and current in the Render Web Service environment. Do not use a stale expired
contract key.

DEPLOY
Replace the project files from this ZIP, commit and push to the existing repository,
then redeploy the Render Web Service. The customer endpoint shares the same
market_data calculation, so the customer dashboard receives the same safe
technical indicators without broker-account data.

VALIDATION
- Python syntax checks passed for web_ui.py and main.py.
- Inline JavaScript syntax checks passed for index.html, customer.html and
  static/customer.html.
- Synthetic OHLCV tests passed for futures-volume VWAP, unavailable-volume fallback,
  and market-regime score generation.
- Live Upstox API and Render deployment were not tested from this environment.
