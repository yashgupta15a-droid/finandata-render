# Finandata Global Indices — corrected review build

This package contains a focused correction to the Global Indices feed handling.

## What changed
- Rejects malformed Upstox instrument-master keys, including empty keys such as `GLOBAL_INDICATOR|`.
- Deduplicates instruments and verifies the key prefix matches the master segment.
- Queries Upstox V3 in batches of 20 to keep request URLs shorter.
- If a batch fails, retries each instrument separately so one invalid key cannot blank the entire global indices page.
- Shows per-instrument quote errors while retaining valid quotes from other instruments.
- Removes the Brent card; retains the WTI card and adds MCX CRUDEOIL FUT and USDINR FUT cards.
- Resolves the nearest unexpired MCX futures contract for each symbol from Upstox instrument master (optional environment overrides supported).
- Uses the MCX USDINR FUT quote instead of the Yahoo Finance USD/INR snapshot.
- Keeps international stock index cards and all trading/order/authentication routes unchanged.

## Install locally only
1. Back up your current `web_ui.py` and `static/index.html`.
2. Replace `web_ui.py` with this package's `web_ui.py`.
3. Replace `static/index.html` with this package's `static/index.html` so the Brent/WTI cards are replaced by MCX futures cards.
4. Run `python -m py_compile web_ui.py`.
5. Start the app locally and open Global Indices. Do not deploy to production until verified.

## Data notes
- Upstox Global Instruments provides the instrument master and provider refresh intervals.
- A quote can still be unavailable for a valid instrument if Upstox does not return a market quote for it.
- CRUDEOIL FUT and USDINR FUT resolve to the nearest unexpired MCX futures contract in the Upstox instrument master. Quotes require the Upstox account to have market-data access for those contracts.
- Optional overrides: `CRUDEOIL_INSTRUMENT_KEY` and `USDINR_INSTRUMENT_KEY`; optional matching `*_TRADING_SYMBOL` and `*_EXPIRY` values are supported.
- US 10-Year yield uses the existing Yahoo Finance `^TNX` snapshot with FRED `DGS10` daily fallback. FRED is not intraday.
- Provider refresh intervals do not mean tick-by-tick real-time data.

No broker credentials, trading logic, order routes, authentication, database schema, Telegram bot, or production deployment settings are changed.
