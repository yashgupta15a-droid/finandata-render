Finandata customer overview update

Changes
1. Replaces the NIFTY close-price line with an OHLC candlestick chart in the customer Overview and Market Charts pages.
   - Green candles: close >= open
   - Red candles: close < open
   - Wicks show candle high/low
   - Uses the selected 1m / 5m / 15m interval returned by the existing market endpoint.
   - If the feed does not return OHLC fields, the chart clearly reports that OHLC candle data is unavailable; it does not fabricate candles.
2. USD/INR quote fallback:
   - Uses Upstox USDINR futures quote when a valid quote is available.
   - If Upstox is unavailable, the customer market-overview endpoint uses the existing Yahoo Finance USDINR=X snapshot helper.
   - Source and frequency/delay information are passed through to the customer card.

Files in this package
- web_ui.py: replace the deployed backend web_ui.py
- static/customer.html: replace the deployed static/customer.html

Apply safely
1. Back up both current files.
2. Replace only web_ui.py and static/customer.html with the files in this package.
3. Run: python -m py_compile web_ui.py
4. Commit and deploy through Render.
5. Sign in as a customer and verify the Overview chart at 1m, 5m and 15m. Verify USD/INR source label and quote.

No broker credentials, customer data access, trading logic, order routes, or order execution code was changed.

Notes
- Yahoo Finance quotes may be delayed and are not guaranteed tick-by-tick. The dashboard displays the provider source/frequency.
- Chart uses only OHLC data supplied by the existing authenticated market endpoint.
- JavaScript syntax and Python compilation checks passed. A live Render/browser test was not performed.
