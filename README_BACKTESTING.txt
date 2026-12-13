FINANDATA STRATEGY BACKTESTING — ADMIN V1

Scope: NIFTY and BANK NIFTY options only; private admin terminal.
Historical source: Upstox expired option contracts and expired historical candles.
Upstox documents expired-instrument APIs as Upstox Plus subscription features.

Strategies:
- Short Strangle
- Iron Condor
- Short Straddle
- Long Strangle
- Long Straddle

Outputs:
Net/gross P&L, win rate, profit factor, max drawdown, average/best/worst trade,
monthly P&L, cumulative equity curve, expiry trade log, leg-level P&L and skipped cycles.

Assumptions and limitations:
- One completed trade per expiry cycle.
- Entry uses the underlying daily close on the last available session on or before the
  configured calendar-days-before-expiry target.
- Entry premiums use each option contract's daily close on the entry date.
- Exit uses intrinsic value from the underlying expiry-day daily close.
- No intraday stop, target, adjustment, roll or intraday execution simulation.
- Brokerage is charged per leg-side order at entry and exit; slippage points are applied
  per option unit on entry and exit.
- STT, exchange charges, GST, stamp duty and other statutory charges are not separately
  calculated.
- Daily OHLC does not model bid/ask spreads or exact fills.
- Missing data is skipped, never replaced with synthetic values.
- Expiry history is subject to Upstox API availability and subscription entitlement.

Files:
- web_ui.py
- static/index.html
- static/backtest.html

Deploy:
1. Replace project-root web_ui.py.
2. Replace static/index.html.
3. Add static/backtest.html.
4. Commit/push and redeploy Render Web Service.
5. Open Admin Terminal and click Strategy Backtesting.
6. Ensure the Upstox market-data token has Upstox Plus expired-instrument API access.

No live orders, broker positions, copy-trading logic, OAuth, customer permissions or
database schema are modified.
