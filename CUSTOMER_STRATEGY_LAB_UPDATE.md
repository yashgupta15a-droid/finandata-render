# Finandata Customer Strategy Lab — Quantitative Upgrade

## What changed

The customer Strategy Lab has been upgraded from a manual single-leg payoff calculator to a market-data-driven, multi-leg quantitative research workspace.

### Supported strategy structures

- Defined-risk Iron Condor
- Naked Short Strangle
- Long Strangle
- Short Straddle
- Long Straddle
- Iron Butterfly
- Call Credit Spread
- Put Credit Spread
- Call Debit Spread
- Put Debit Spread
- Long Call / Long Put
- Short Call / Short Put
- Call Butterfly / Put Butterfly

### Quantitative outputs

- Automatically selected option legs using the chosen expiry and absolute-delta band.
- Liquidity screening using open interest, volume during the regular session, and bid/ask spread checks. Outside the regular session, the most recent available OI/quote snapshot is used.
- Indicative bid-side entry for sells and ask-side entry for buys; last traded price is used when a two-sided quote is unavailable.
- Expiry payoff curve, breakeven estimates, maximum profit/loss labels, net premium cashflow and net Delta/Theta/Vega.
- Daily modelled P&L timeline from the current snapshot through expiry, assuming spot remains unchanged.
- Profit heat map across spot shocks from -8% to +8% and 13 time checkpoints from now to expiry.

## Implied-volatility handling

A persistent SQLite table named `customer_strategy_iv_snapshots` is created in the existing `DB_PATH` database.

- During the regular weekday NSE session window, valid option-chain IV observations are saved by symbol, expiry, strike, option type and trading date.
- When the market is closed, the exact strike's most recent prior-session IV is preferred.
- If the exact strike is missing, the nearest saved strike's IV for the same underlying, expiry and option side may be used and is labelled as an approximation.
- If no saved value exists, a valid IV returned by the broker's last available option-chain snapshot may be used and is labelled accordingly.
- If neither cached nor provider IV is available, the system does not invent a volatility value; the preview returns an explanatory error. A first valid market-session preview seeds the cache for subsequent after-hours use.

The regular-session test uses weekdays and 09:15–15:30 IST; it does not contain an exchange holiday calendar. Provider quote timestamps and actual market availability should be checked when interpreting snapshots.

## Access and safety

- New route: `POST /api/customer/strategy/preview`.
- The route requires the authenticated customer session (`_customer_auth`).
- It uses the shared option-chain market-data feed and contract metadata only.
- It does not read the administrator's positions, margin, funds, P&L, orders or broker account details.
- It does not read customer broker positions either; Strategy Lab is a separate research calculator.
- It has no target-account selector and does not call broker order, modify, cancel or exit APIs.
- `preview_only=true` and `order_execution=false` are returned in the payload.

## Model limitations

The daily P&L and heat map are indicative Black–Scholes mark-to-model scenarios. Each selected leg's IV is held constant through the horizon; the configured risk-free rate is held constant and dividend yield is zero. The model does not forecast IV/skew changes, spot paths, market liquidity, bid/ask changes, execution prices, brokerage, taxes, slippage, margin or early-exercise effects. Naked short options can have very large or theoretically unlimited losses. These outputs are not investment advice or guaranteed returns.

The daily timeline is calculated for each day through expiry, with a 2,000-day safety horizon. The heat map uses 13 evenly spaced time checkpoints and nine spot-move rows.

## Files to deploy

Replace only these two files in the existing Render repository:

1. `web_ui.py`
2. `static/customer.html`

Do not replace `main.py`, `option_desk.py`, `copy_trading.py`, broker credentials, or any trading/risk modules for this update.

Then run:

```bash
python -m py_compile web_ui.py
```

Commit and deploy the changes through your existing Render workflow. The package has not been deployed to Render.

## Validation completed

- Python syntax compilation passed.
- Customer HTML parsing passed.
- Customer JavaScript syntax check (`node --check`) passed.
- Synthetic option-chain smoke tests passed for all 16 strategy structures.
- A synthetic last-session-IV cache test passed.
- Live Upstox chain data, live customer browser rendering, and production Render deployment have not been tested in this environment.

## Market-data permission

The customer page consumes the server's shared option-chain feed. Before making this feed available to customers, confirm that your broker/data-provider agreement permits redistribution or obtain a customer-facing market-data licence.


## Manual strike selection and closer heat map (12 Dec 2026)
- Optional manual CE, PE, centre, call-wing, put-wing, lower-wing and upper-wing strike overrides. Blank fields retain automatic delta-based selection.
- Manual strikes must exist in the selected expiry option chain with usable quote and IV data; invalid or wrong-side wing selections are rejected.
- Profit heat map now includes 0.25%, 0.50%, 0.75%, 1.00%, 1.50% and 2.00% spot moves in both directions, plus wider stress scenarios. Each row shows the implied underlying level.\n

## Customer overview styling and Strategy Lab lot quantity (12 Dec 2026)
- Customer Overview visual styling aligned more closely with the administrator terminal: matching dark navy/gold palette, card treatment, typography, spacing and market-snapshot hierarchy. Customer-specific read-only navigation and data remain unchanged.
- Strategy Lab lot quantity no longer has the hard-coded 20-lot ceiling in either the browser input or preview endpoint. It accepts positive whole-number lot quantities. This is a research-only calculation and does not enable order execution or change broker/risk limits elsewhere.
