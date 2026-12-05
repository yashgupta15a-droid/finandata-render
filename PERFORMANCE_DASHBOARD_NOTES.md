# Finandata V7 Performance Dashboard

## Deployment

1. Replace the source in the existing private GitHub repository with the contents of this package, preserving the current Render service and persistent disk.
2. Commit and push the updated source.
3. Render will install the added `openpyxl` dependency from `requirements.txt` and redeploy the existing Background Worker.
4. Do not change any broker credentials, copy-trading mode, or live-trading switches for this read-only analytics update.
5. In the authorized Finandata Telegram chat, send `/start` if the bot has not been initialized, then `/pnlimport`.
6. Upload the six supplied broker XLSX reports one at a time. The bot replies with the detected account, segment, report period and net realised P&L for each upload.
7. Run `/performance`, `/optionspnl`, `/equitypnl`, `/monthlypnl`, `/deliverypnl`, `/intradaypnl`, and `/dashboard` to verify.

## Expected initial period-level totals for supplied reports

Period: 01-Apr-2026 to 30-Nov-2026.

- Rakesh Gupta / Upstox: Options net ₹919,914.57; Equity net ₹126,911.02.
- Yash Gupta / Upstox: Options net ₹486,382.21; Equity net ₹61,272.70.
- Manisha Gupta / Zerodha: Options net ₹827,810.31; Equity realised net ₹32,090.75.
- Combined options/F&O net: ₹2,234,107.09.
- Combined equity realised net: ₹220,274.47.
- Combined net realised P&L: ₹2,454,381.56.

These are expected verification totals, not seeded into the code. They appear only after the six reports are uploaded to the deployed bot. Unrealised equity holdings P&L is excluded.

## Important limits

- `/monthlypnl`, `/deliverypnl`, and `/intradaypnl` use dated trade rows present in the Upstox reports. Their trade P&L is gross before period-level charges.
- The uploaded Zerodha summary statements do not include dated individual trade rows. Manisha's account is included in period-level realised P&L, but not in monthly or delivery/intraday splits until a dated tradebook is provided and a parser for that export is added.
- `/dashboard` combines the historical report with the existing read-only positions report. Margin/funds aggregation is not added in this release.
- No new orders are placed, modified, or cancelled by the performance module.


## Automatic daily realised P&L capture (V7.1)

- After market close, the worker attempts daily capture from 15:45 IST and retries every 15 minutes until 19:00 on weekdays.
- Upstox master and follower: trade-wise realised P&L and daily charges are requested separately for EQ and FO. Daily rows are upserted by account/date/segment, so retries do not duplicate totals.
- Zerodha: the Kite positions endpoint's `day` rows are used only for its broker-reported `realised` field. Unrealised P&L is never added. Charges are not available through this endpoint. Delivery-equity realised P&L may not be fully represented; a daily Zerodha Console realised-P&L export is still required for a complete net equity figure.
- `/dailypnl` shows the latest day's captured values and coverage caveats. `/pnlstatus` shows recent capture status. `/performance` appends daily rows after the imported 30-Nov-2026 baseline.
- Zerodha's Kite access token must be valid for that trading day. The worker does not refresh or request credentials automatically.
- If a broker endpoint fails, that account/segment is marked missing in logs/status; the bot does not insert a fabricated zero.
- This feature is read-only and never places, modifies or cancels orders.
