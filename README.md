# Finandata V9.9 — Render cloud deployment

This package runs a Python Telegram market-monitoring worker on Render. It is designed to run independently of your laptop/Jupyter session.

## Included
- `main.py`: long-running Telegram bot + market/news scheduler
- `requirements.txt`: Python dependencies
- `render.yaml`: Render Background Worker Blueprint with a persistent disk
- `.env.example`: configuration reference
- `.gitignore`: keeps secrets and local databases out of Git

## Important scope note
This is the Finandata cloud application with Telegram monitoring, hybrid news collection, Upstox market data, SQLite persistence, scheduled monitoring, portfolio/copy-trading modules, and an authenticated web terminal. The web Order Desk supports expiring previews and explicit confirmation. Paper confirmations are stored in a local simulation ledger and never call broker order APIs; live order submission remains fail-closed behind independent environment gates and account-specific preflight checks. Validate instrument keys and API response compatibility before relying on outputs.

## 1. Create Telegram bot
1. In Telegram, open `@BotFather`.
2. Run `/newbot` and follow the prompts.
3. Copy the bot token. Keep it private.
4. Open your bot and send `/start` after deployment.

To restrict access, obtain your numeric Telegram chat ID (for example, from a trusted bot such as `@userinfobot`) and set `TELEGRAM_ALLOWED_CHAT_IDS` in Render. Use comma-separated IDs for multiple users. If this variable is blank, any user who sends `/start` can use the bot; do not leave it blank for a private production bot.

## 2. Prepare Upstox access
1. Generate a current Upstox access token through your Upstox developer app.
2. Ensure the app has the market quote/historical candle/option contract/option chain permissions required by your account.
3. Confirm the exact instrument keys from the current Upstox instrument master. The defaults for NIFTY spot and BANK NIFTY spot are provided as a starting point; verify them. Futures keys are optional and must be current contract keys, not guessed values.
4. Access tokens may expire or require renewal. When a token expires, update `UPSTOX_ACCESS_TOKEN` in Render and redeploy/restart. This package does not automate OAuth renewal.

## 3. Push this folder to a private GitHub repository
From this folder:

```bash
git init
git add .
git commit -m "Initial Finandata Render deployment"
git branch -M main
git remote add origin https://github.com/YOUR_ACCOUNT/finandata-render.git
git push -u origin main
```

Create the private repository on GitHub first and replace the remote URL with your own.

## 4. Deploy on Render
1. Sign in at https://dashboard.render.com/.
2. Choose **New +** → **Blueprint**.
3. Connect GitHub and select your private `finandata-render` repository.
4. Render reads `render.yaml` and proposes a Background Worker named `finandata-telegram-bot`.
5. Review the plan and persistent disk. The disk is mounted at `/var/data`; SQLite is stored at `/var/data/finandata_v4.db`.
6. Supply the secret values when prompted, or open the worker's **Environment** page after creation and add them there.
7. Deploy.

The Blueprint sets the build command to `pip install -r requirements.txt` and start command to `python -u main.py`.

## 5. Render environment variables

| Variable | Required | Description |
|---|---:|---|
| `TELEGRAM_BOT_TOKEN` | Yes | Token from BotFather |
| `UPSTOX_ACCESS_TOKEN` | For market data | Current Upstox access token |
| `TELEGRAM_ALLOWED_CHAT_IDS` | Strongly recommended | Comma-separated numeric Telegram chat IDs |
| `OPENAI_API_KEY` | No | Enables AI headline summary; otherwise headlines are listed |
| `OPENAI_MODEL` | No | Defaults to `gpt-4.1-mini` |
| `NIFTY_INSTRUMENT_KEY` | Yes for NIFTY data | Defaults to `NSE_INDEX|Nifty 50`; verify |
| `BANKNIFTY_INSTRUMENT_KEY` | Yes for BANK NIFTY data | Defaults to `NSE_INDEX|Nifty Bank`; verify |
| `NIFTY_FUTURES_INSTRUMENT_KEY` | No | Current NIFTY futures key; enables futures VWAP/OI |
| `BANKNIFTY_FUTURES_INSTRUMENT_KEY` | No | Current BANK NIFTY futures key |
| `DB_PATH` | No | Must remain `/var/data/finandata_v4.db` for this disk setup |
| `POLL_SECONDS` | No | Market polling cadence; default 60 |
| `NEWS_SECONDS` | No | News polling cadence; default 300 |
| `OPTION_SECONDS` | No | Option-chain cadence; default 300 |
| `MARKET_OPEN` / `MARKET_CLOSE` | No | IST schedule, defaults 09:15 and 15:30 |

Do not add real secrets to GitHub, `render.yaml`, screenshots, or chat messages. Enter them only in Render's Environment page.

## 6. Verify in Telegram
Send `/start`, then:
- `/help`
- `/status`
- `/market`
- `/options`
- `/bankoptions`
- `/news`
- `/summary`
- `/technicals` — NIFTY daily technical analysis with next-session classic pivot support/resistance
- `/confirm`

Check Render → worker → **Logs** if any command fails.

## 7. Persistent database
The Render disk mount is `/var/data`. The app writes its SQLite file to `/var/data/finandata_v4.db`. Only files under the mount path persist across restarts and deploys. Keep one worker instance when using this SQLite disk; do not scale it horizontally.

## 8. Hybrid news architecture

The worker now collects news from independent sources:

1. **NSE official RSS** — online announcements and circulars.
2. **RBI official RSS** — press releases and notifications.
3. **GDELT DOC 2.0** — global macro and India-market article discovery, queried with a one-day window.
4. **Google News RSS** — retained as a tertiary fallback, not the only source.

Temporary HTTP errors (including 429/5xx) use bounded retries and `Retry-After` when supplied. Headlines are deduplicated by title in the existing SQLite `news` table, so existing news history and AI summaries remain intact. Use `/newsstatus` to inspect the latest provider checks.

### TrueData production connection

TrueData publicly documents a Live Market News API with ticker tagging, sector classification, sentiment and WebSocket/webhook delivery. However, the public product page does not disclose the actual production connection URL, authentication handshake or complete subscription schema; those are provided during API onboarding. The code therefore includes `ingest_truedata_news(payload)` to normalize the documented event shape into the existing news database, but it does **not** invent a URL or open a fake connection. After TrueData approves the API subscription and supplies the official connection details, wire its stream callback to this function and test it in observation mode. The TrueData production stream is **not connected by this ZIP alone**. Confirm licensing for internal/proprietary use and any Telegram distribution before enabling it: TrueData's published terms restrict redistribution and third-party access unless the required approvals/licensing are obtained.

Useful vendor links: [TrueData News/API information](https://www.truedata.in/products/marketdataapi) · [TrueData API pricing and approval notes](https://www.truedata.in/information/pricing) · [NSE RSS feed directory](https://www.nseindia.in/static/rss-feed) · [RBI RSS directory](https://rbi.org.in/Scripts/rss.aspx).

## 9. Operational notes
- The worker is intended to run continuously; your computer can be off.
- Render Background Workers do not expose a public website URL.
- A persistent disk is required for SQLite data to survive deploys/restarts.
- The bot does not place trades.
- Market-hours logic uses weekdays and IST clock times, but does not include an exchange holiday calendar.
- News RSS collection continues every five minutes after market hours; weekday broadcasts are scheduled for 4:00 PM and 7:00 PM IST.
- NIFTY post-market technical report is broadcast at 3:40 PM IST. It uses daily candles and calculates next-session classic pivot support/resistance from the previous trading day's OHLC. Use `/technicals` to request it manually.
- Daily pivot levels are reference zones, not guaranteed support/resistance or trading signals.
- News uses a hybrid stack: official NSE announcement/circular RSS, official RBI press-release/notification RSS, GDELT DOC 2.0 for global and India news discovery, and Google News RSS as a tertiary fallback. These sources are not a guaranteed complete or exchange-certified real-time news terminal. `/newsstatus` reports the last health check for each source. GDELT is rate-limited and is used as a discovery/backup source, not a tick-level event feed.
- Sentiment is a simple keyword score, not a calibrated prediction.
- Option-chain endpoints and response schemas can change; confirm current Upstox documentation and inspect logs.
- The India VIX command is intentionally not wired to a guessed instrument key in this package.
- If the Upstox token expires, market/option calls stop until you replace it.
- Back up important SQLite data periodically. Render disk snapshots/backup behavior depends on your service plan and current Render offering.

## 10. Updating the bot
Edit `main.py`, commit and push to `main`. Render auto-deploys when enabled. Since a persistent disk is attached, Render stops the old instance before starting the replacement to protect disk data.

## 11. Troubleshooting
- **Worker exits immediately**: inspect logs; missing `TELEGRAM_BOT_TOKEN` is fatal.
- **Telegram 401**: check bot token.
- **Upstox 401**: renew access token and update Render environment.
- **No candles**: verify instrument key, token scopes, and market session.
- **Option chain empty**: verify underlying key, expiry availability, and API entitlement.
- **No news**: run `/newsstatus` and check Render logs for the individual NSE, RBI and GDELT source results.
- **Bot says access denied**: add the numeric chat ID to `TELEGRAM_ALLOWED_CHAT_IDS`.


### News collection troubleshooting
- `/news` and `/summary` trigger an immediate RSS refresh before responding.
- RSS requests use an explicit user-agent and timeout; logs report feed failures, parse warnings, fetched entries and newly inserted headlines.
- If no headlines appear, inspect Render Logs and `/newsstatus`. Individual sources can be temporarily unavailable; the other providers should continue independently.


### NIFTY candle fallback
- `/nifty` and `/market` first request current-session 5-minute intraday candles.
- If Upstox returns an empty intraday candle array, the bot now retries the V3 historical-candle endpoint for the latest seven calendar days, so the most recent trading session can still be analysed after market hours and across weekends/holidays.
- If both endpoints return no candles, check `NIFTY_INSTRUMENT_KEY`, the current Upstox access token, API permissions and Render Logs. The bot does not fabricate market prices.

---

# Finandata V5 — NIFTY Iron Condor and Upstox order workflow

V5 preserves the V4 market/news worker and adds live position/order views plus a manually confirmed, defined-risk NIFTY Iron Condor workflow.

## New Telegram commands

| Command | Purpose |
|---|---|
| `/positions` | Reads Upstox short-term positions, quantities, average price, LTP and reported P&L |
| `/orders` | Shows recent Upstox order statuses |
| `/suggest` | Builds a current option-chain Iron Condor preview; broker acceptance remains subject to broker/exchange session rules |
| `/confirm PREVIEW_ID` | Submits only the exact preview, while it is still valid |
| `/cancel ORDER_ID` | Sends a cancel request for a pending Upstox order |
| `/kill` | Blocks new order submissions immediately |
| `/unkill` | Turns off the local kill switch; the live environment gate still applies |
| `/confirmnews` | Preserves the old news + price context report |

## How the Iron Condor preview works

- Uses the current-week NIFTY option-contract list and option-chain endpoint.
- Selects short call/put candidates near the configured absolute delta target, within a hard 0.10–0.25 delta band.
- Selects protective wings at or beyond the configured strike width.
- Requires nonzero reported volume, usable bid/ask prices, and a maximum bid/ask spread threshold.
- Calculates indicative credit, max profit, estimated max loss and quantity-adjusted net delta from the option-chain snapshot.
- Rejects the preview if the estimated max loss or absolute net delta exceeds configured limits.
- Preview expires after 90 seconds by default. The user must send `/confirm PREVIEW_ID` to submit the exact displayed legs.

The preview is a snapshot, not a guarantee of execution. It does not include brokerage, taxes, slippage, margin blocked, or gap risk. It is not a recommendation or a promise of profitability.

## Order sequencing and safeguards

- The four legs are LIMIT orders, not market orders.
- The protective put and call wings are submitted first.
- The bot checks Upstox's order book and submits the corresponding short legs only after both protective wings are reported fully filled.
- If a wing is not confirmed fully filled within the configured wait window, the bot stops and does not submit the short legs. Check `/orders` and handle any pending protective order manually.
- If an API response is uncertain or a leg fails, the bot does not automatically retry; this avoids duplicate orders.
- The confirmation is single-use and bound to the Telegram chat that created the preview.
- The kill switch blocks new submissions. It does not cancel existing orders or close positions.
- Every preview, confirmation, cancellation request and kill-switch change is written to the SQLite audit table.
- Live trading is additionally blocked unless `TELEGRAM_ALLOWED_CHAT_IDS` is explicitly configured. The first-chat registration fallback is not accepted for trading.

## Live trading environment variables

The Render Blueprint intentionally deploys with `LIVE_TRADING_ENABLED=false`. This prevents a code deployment from unexpectedly placing live orders. After reviewing and testing the workflow, the account owner must explicitly change the following in Render → Environment:

| Variable | Default | Meaning |
|---|---:|---|
| `TRADING_MODE` | `live` | Must be `live` for live order workflow |
| `LIVE_TRADING_ENABLED` | `false` | Explicit live-order master switch; leave false until testing is complete |
| `TELEGRAM_ALLOWED_CHAT_IDS` | empty | Must contain your numeric Telegram chat ID(s) for trading |
| `MAX_LOTS` | `1` | Maximum lots in each proposed condor |
| `MAX_CONDOR_RISK_INR` | `10000` | Rejects a preview whose estimated max loss exceeds this amount |
| `IRON_WING_WIDTH_POINTS` | `100` | Minimum protective-wing strike distance |
| `IRON_SHORT_DELTA` | `0.18` | Target absolute delta for short options |
| `MAX_ABS_CONDOR_DELTA` | `20` | Rejects a preview whose quantity-adjusted net delta exceeds this value |
| `MAX_OPTION_SPREAD_PCT` | `0.20` | Maximum allowed bid/ask spread as a fraction of ask price |
| `TRADE_CONFIRM_SECONDS` | `90` | Preview validity window |
| `UPSTOX_PRODUCT` | `D` | Upstox product code used for orders |
| `UPSTOX_ORDER_ACCESS_TOKEN` | falls back to `UPSTOX_ACCESS_TOKEN` | Optional separate order API token; useful when validating order endpoints independently |

Do not put the Upstox token, Telegram token, or any other secret in GitHub, this README, or a Telegram message. Keep the current token in Render's secret environment variable. Confirm that your Upstox app/account is permitted to use portfolio and order APIs; account restrictions may prevent order operations.

## Mandatory rollout sequence

1. Deploy this package with `LIVE_TRADING_ENABLED=false`.
2. Set `TELEGRAM_ALLOWED_CHAT_IDS` to the intended private chat ID(s), then restart the worker.
3. Check `/status`, `/positions` and `/orders`. Confirm the positions and order-book data correspond to your Upstox account.
4. Upstox sandbox tokens are only for sandbox orders, not live transactions. Keep your live `UPSTOX_ACCESS_TOKEN` for market data and set `UPSTOX_ORDER_ACCESS_TOKEN` to the sandbox token for sandbox order calls. Keep `UPSTOX_ORDER_URL` at the documented V3 order host unless the current Upstox Sandbox instructions specify another host. The bot also needs an order-book response to verify protective-wing fills; if the order-book endpoint is unavailable for sandbox orders, the bot will fail closed and will not submit short legs. Do not treat a successful order-acceptance response as a fill.
5. Verify the instrument keys, option expiry, lot size, bid/ask, Greeks, quantities, risk limits and actual order status responses.
6. Only if you intentionally choose to proceed after those tests, change `LIVE_TRADING_ENABLED=true` in Render. This is an explicit live-account setting and is not enabled by this package automatically.
7. Start with `/suggest`. Read every line. Only then send `/confirm PREVIEW_ID` if you personally approve the displayed legs and risk.

**Important:** This is a high-risk derivatives execution tool. An Iron Condor has defined payoff risk only if all intended protective legs are actually filled in the correct quantities. The bot waits for the two wings to fill before sending the short legs, but exchange conditions, order-book delays, API outages and partial fills remain possible. Monitor `/orders` and `/positions` directly after every submission. The bot does not manage exits, stop-losses, adjustments, expiry settlement or automatic recovery. `/kill` does not close positions or cancel exchange orders.

## Upstox API references used

- [Option Contracts API](https://upstox.com/developer/api-documentation/get-option-contracts/)
- [Put/Call Option Chain API and Greeks schema](https://upstox.com/developer/api-documentation/get-pc-option-chain/)
- [Get Positions API](https://upstox.com/developer/api-documentation/get-positions/)
- [Place Order V3 API](https://upstox.com/developer/api-documentation/v3/place-order/)
- [Cancel Order V3 API](https://upstox.com/developer/api-documentation/v3/cancel-order/)
- [Upstox Sandbox overview](https://upstox.com/developer/api-documentation/)

This package is not certified by Upstox. API schemas, account permissions, exchange rules and lot sizes can change. Validate the complete workflow with the current Upstox documentation and your own account before enabling live orders.



# V7 — Three-account historical performance dashboard

V7 adds a read-only historical P&L module without replacing the existing market monitor, Iron Condor workflow, four-account positions view, or NIFTY-options copy engine.

## Historical performance commands

- `/dashboard` — current four-account positions followed by the latest imported historical performance report.
- `/performance` — combined realised net P&L for the latest common imported report period.
- `/optionspnl` — options/F&O net P&L by account and combined.
- `/equitypnl` — equity realised net P&L by account and combined. Unrealised holdings P&L is excluded.
- `/monthlypnl` — monthly gross trade P&L from dated Upstox realized-P&L details.
- `/deliverypnl` — Upstox equity trade P&L classified as delivery where holding days are greater than zero.
- `/intradaypnl` — Upstox equity trade P&L classified as intraday where holding days are zero.
- `/pnlimport` — instructions for uploading historical broker reports.

## Import the initial historical reports

The performance module uses the persistent SQLite database on `/var/data`. After deploying V7, open the private Finandata Telegram chat and upload the six broker XLSX reports, one at a time. The bot reads account ID, segment and period from the workbook, validates the format, and stores only the parsed P&L summary and trade rows in SQLite; it does not retain the uploaded workbook on disk.

For the supplied report set (01-Apr-2026 to 30-Nov-2026):

1. Upstox Rakesh Gupta (`53CXHB`) — Equity realized P&L XLSX.
2. Upstox Rakesh Gupta (`53CXHB`) — F&O realized P&L XLSX.
3. Upstox Yash Gupta (`743256`) — Equity realized P&L XLSX.
4. Upstox Yash Gupta (`743256`) — F&O realized P&L XLSX.
5. Zerodha Manisha Gupta (`ES1839`) — Equity P&L statement XLSX.
6. Zerodha Manisha Gupta (`ES1839`) — F&O P&L statement XLSX.

The account labels can be changed with `PERF_UPSTOX_MASTER_LABEL`, `PERF_UPSTOX_FOLLOWER_LABEL`, and `PERF_ZERODHA_LABEL`. Defaults are Rakesh Gupta, Yash Gupta, and Manisha Gupta.

## P&L methodology and coverage limits

- Upstox `Net P&L` is taken directly from the broker report; charges are not deducted a second time.
- Zerodha historical realised net P&L is calculated as `Realized P&L - Charges + Other Credit & Debit` from the statement summary.
- Unrealised holdings P&L is deliberately excluded from historical realised P&L. It is not added to equity or combined net P&L.
- Monthly Upstox trade-level values are gross P&L before charges because the uploaded reports provide charges as period totals, not per-trade/month allocations. The bot does not invent a monthly net allocation.
- Upstox equity `Days = 0` is classified as intraday; `Days > 0` as delivery. These style reports are gross before period-level charges.
- The supplied Zerodha P&L statements contain period summaries and holdings/instrument summaries, not dated trade rows. Therefore the current Zerodha import contributes to period-level account/segment net P&L but not monthly or delivery/intraday splits. To include Manisha's detailed monthly/style results, upload a dated Zerodha tradebook/contract-note export in a supported format in a future import extension.
- The supplied report period is 01-Apr-2026 to 30-Nov-2026 (eight months). The dashboard displays the report's actual dates and does not relabel it as six months.
- Duplicate re-uploads replace the same account/segment/report-period record; reports from other periods remain separate.

## Upload security

Only Telegram chats authorized by `TELEGRAM_ALLOWED_CHAT_IDS` (or the existing first-chat owner registration when no allow-list is configured) can import reports. XLSX uploads are limited to 15 MB. Files are parsed in memory and not written to the worker filesystem. Do not upload API tokens, passwords, OTPs, or unrelated personal documents.

---

# V6 — Three-account NIFTY options copy engine

V6 adds a separate copy-trading subsystem while preserving the existing V5 market/news and Iron Condor features.

## Account roles

- **Master:** Upstox Account 1. Orders are detected from the Upstox Portfolio Stream Feed, including orders placed through the Upstox app/web.
- **Follower 1:** Upstox Account 2, using its own access token.
- **Follower 2:** Additional Upstox account, using `FOLLOWER2_UPSTOX_ACCESS_TOKEN`.
- **Follower 3:** Zerodha account, using its own Kite Connect API key and daily access token.
- **Scope:** NIFTY options only. Other symbols, BANKNIFTY, equities, futures and unsupported varieties are ignored/rejected.

## Telegram commands

- `/copyon` — connect to the Upstox master order stream.
- `/copyoff` — stop monitoring; does not cancel orders or close positions.
- `/copyqty MASTER_ORDER_ID UPSTOX_QTY ZERODHA_QTY` — manually set each follower quantity. Use `0` to skip one follower.
- `/copyresize MASTER_ORDER_ID UPSTOX_QTY ZERODHA_QTY` — after a master quantity change, manually set new total quantities for still-pending follower orders. Use `0` to request cancellation of a follower's pending remainder.
- `/copystatus` — show monitor, gate, credentials-present flags and mapping counts.
- `/copyorders` — show captured master orders and follower mappings.
- `/copytest` — read-only broker profile/order-book connectivity checks; it never places, modifies or cancels orders.
- `/copykill` — stop monitoring and request cancellation of mapped pending follower orders. It does not close filled positions.
- `/copyunkill` — clear the copy kill switch; monitoring remains off until `/copyon`.

The bot prompts for quantities for all three follower accounts when it detects a new eligible master order. It does not assume a multiplier. A quantity update on the master does not infer follower quantities; it prompts for `/copyresize`. If the master order is already filled before you enter follower quantities, the follower order is necessarily delayed and may execute at a different price. Live MARKET copies are blocked by default.

## Environment variables

Configure in the Render **Background Worker** environment. Do not put credentials in GitHub.

- `MASTER_UPSTOX_ACCESS_TOKEN` — Upstox Account 1 token. If blank, `UPSTOX_ACCESS_TOKEN` is used.
- `FOLLOWER_UPSTOX_ACCESS_TOKEN` — separate Upstox Account 2 token.
- `ZERODHA_API_KEY` — Zerodha Account 3 Kite Connect API key.
- `ZERODHA_ACCESS_TOKEN` — Zerodha daily access token.
- `COPY_MODE=paper` — default; creates simulated follower mappings only.
- `COPY_LIVE_ENABLED=false` — default; hard live-order gate.
- `ZERODHA_STATIC_IP_CONFIRMED=false` — must remain false until the exact dedicated Render outbound IP has been whitelisted in Zerodha.
- `COPY_UPSTOX_PRODUCT=D` and `COPY_ZERODHA_PRODUCT=NRML` — default product mapping; review against your account and intended holding period.

## Required deployment dependencies and infrastructure

`websocket-client` is added to requirements for the Upstox master portfolio stream. Keep the existing Render Background Worker and its persistent disk. The copy engine stores order snapshots, mappings, and event audit records in the existing SQLite database at `DB_PATH`.

Zerodha requires a registered static IP for Kite API order placement. Render shared outbound IP ranges are not the same as a dedicated static outbound IP. Render's current dedicated outbound IP feature requires a Pro workspace or higher and is an additional $100/month per IP set (each set contains three IPs). Alternatively, host the worker behind another broker-acceptable static egress IP. Register the exact egress IP in Zerodha's developer settings, then set `ZERODHA_STATIC_IP_CONFIRMED=true` only after verifying the route.

The Zerodha Personal API plan is sufficient for REST order placement and portfolio/order-book reads; this engine does not depend on Zerodha market-data WebSockets. It uses the Upstox master order stream and REST order-book reconciliation for followers.

## Safety and known limitations

- Copy engine starts in PAPER mode and live execution is disabled by default.
- Live copy execution additionally requires `COPY_MODE=live` and `COPY_LIVE_ENABLED=true`. Each selected follower is attempted independently; missing credentials, contract metadata or Zerodha static-IP confirmation are recorded as that follower's failure without suppressing attempts for other followers.
- Access tokens are broker-issued, expire, and must be refreshed according to each broker's session rules. This package does not automate broker login or token renewal.
- Upstox master event symbol must be parseable as a NIFTY option. Zerodha contract mapping uses the daily NFO instruments dump and fails closed if expiry/strike/type do not resolve to exactly one contract.
- The master order's price/type/validity changes are sent to pending follower orders. Master quantity changes require manual follower quantities via `/copyresize`.
- Master cancellation/rejection requests cancellation only for pending follower orders. Filled follower quantities remain positions; the engine does not automatically reverse or close them.
- Application-level NSE weekday/session-hour checks have been removed from manual orders, Iron Condor confirmation and live copy execution. Broker/exchange session rules still apply; regular LIMIT orders with AMO disabled may be rejected outside the regular session. AMO master orders remain unsupported in this release.
- A broker timeout after order submission is marked uncertain and is not retried automatically, to avoid duplicate orders. Verify both broker order books manually.
- Copy orders are independent broker orders. Fill prices, partial fills, rejects, RMS/margin checks, and exchange outcomes can differ across accounts.
- The current engine does not implement automatic exits, stop-loss creation, position netting, expiry handling, or guaranteed recovery from a prolonged network outage. Reconcile all three broker accounts manually before live use.
- This is an account-owner tool, not a multi-client copy-trading service. Confirm applicable broker/API permissions and SEBI/exchange requirements before enabling live automation.

## Safe rollout

1. Deploy V6 with `COPY_MODE=paper` and `COPY_LIVE_ENABLED=false`.
2. Confirm `/copystatus` reports live gate OFF. Run `/copytest` to check read-only API access; it does not place, modify or cancel orders.
3. Start `/copyon` and place a small NIFTY option order in the master account only when ready to test monitoring; broker/exchange session rules still determine whether the order is accepted.
4. Enter paper quantities with `/copyqty`; verify the mappings and event history.
5. Test master price changes, quantity changes (`/copyresize`), cancellations, rejected orders, duplicate stream events, and reconnects in paper mode.
6. Do not turn on live routing until broker access, static IP, product mapping, lot-size mapping, risk limits, and regulatory/broker permissions have been independently verified.

**No live order testing was performed while building this package.**


## Zerodha authentication callback service

The `zerodha_callback.py` file and `ZERODHA_CALLBACK_SETUP.md` are included for the separate Render Web Service named `finandata-zerodha-auth`. Deploy that service separately using its own start command from the setup guide. The main Background Worker continues to run `python -u main.py`; do not change its service type. After generating a daily Zerodha access token, add `ZERODHA_API_KEY` and `ZERODHA_ACCESS_TOKEN` to the main worker Environment as well. The worker does not need the API secret to call Kite endpoints; keep the API secret only in the authentication service.

## Important account configuration still required

- `MASTER_UPSTOX_ACCESS_TOKEN` (or the existing `UPSTOX_ACCESS_TOKEN`) must belong to Upstox Account 1.
- `FOLLOWER_UPSTOX_ACCESS_TOKEN` must be a separate token for Upstox Account 2. Do not reuse Account 1's token.
- `ZERODHA_API_KEY` and `ZERODHA_ACCESS_TOKEN` must belong to Zerodha Account 3.
- Keep `COPY_MODE=paper` and `COPY_LIVE_ENABLED=false`. A successful `/copytest` confirms read-only API access only; it does not validate order placement, static-IP whitelisting, contract mapping or live execution.


### Daily realised P&L capture
The worker automatically attempts a read-only daily realised P&L sync after 15:45 IST on weekdays, retrying every 15 minutes until 19:00. Use `/dailypnl` for the latest daily snapshot and `/pnlstatus` for capture health. Upstox EQ/FO records include charges from the Upstox P&L APIs. Zerodha uses broker-reported realised position values only; Kite Connect does not expose its full historical back-office P&L/charges, and delivery equity may require a daily Console report upload. Unrealised P&L is excluded.

## News presentation upgrade (V9.0.1)

- `/news` presents an institutional-style brief with a generated timestamp, positive/negative/neutral story counts, an executive overview, and clustered story cards.
- Each story displays a concise summary, market-impact area, directional interpretation, editorial importance, publication time, why-it-matters note, publisher name, and summary basis.
- `/news positive`, `/news negative`, and `/news neutral` show one sentiment cluster.
- `/news important`, `/news nifty`, `/news sectors`, and `/news events` filter high-importance, NIFTY-relevant, sector-related, and event-related stories.
- Google News tracking URLs are not printed; only the publication/source name is shown.
- Article text is extracted where accessible. If the full article is unavailable, the summary is explicitly based on RSS/headline text and must not infer missing details.
- News classification and executive overview use `AI_API_KEY` / `AI_MODEL`, falling back to `OPENAI_API_KEY` / `OPENAI_MODEL`. The executive overview is cached for 15 minutes per news set to limit repeat API calls.
- If no AI key is configured or the API is unavailable, conservative local fallback tagging and an RSS/headline-based summary are used. Importance and market-impact labels are editorial triage, not predictions or trade signals.
- Existing databases are upgraded automatically with nullable news metadata columns. Existing market, AI research, risk, historical P&L, Iron Condor, copy-trading and broker authentication modules are retained.

# Finandata V8 — Risk Management Engine

V8 adds a persistent four-account risk-control foundation without replacing the existing market/news, historical P&L, Iron Condor, or copy-trading modules.

## Initial policy
- Combined portfolio drawdown threshold: 5%.
- Combined daily loss limit: intentionally unconfigured until the owner sets it.
- Per-account daily loss limit: intentionally unconfigured until the owner sets it.
- Emergency response: persistent risk lock, block new Iron Condor/copy orders, request cancellation of identifiable pending master and mapped follower orders, and require manual approval before closing filled positions.
- Monitoring is enabled by default and runs on the existing worker scheduler.

## Telegram risk commands
- `/risk` — account-wise and combined risk dashboard.
- `/risk on` — enable monitoring.
- `/risk off` — disable only while live order execution gates are OFF.
- `/riskdaily COMBINED 10000` — example to set combined daily loss limit.
- `/riskdaily ACCOUNT 5000` — example to set a common daily loss limit for each individual account.
- `/riskcapital COMBINED 1000000` — set combined capital baseline for the 5% drawdown calculation.
- `/riskcapital MASTER 400000` — set an individual account baseline; use `UPSTOX` or `ZERODHA` for the other accounts.
- `/riskresume` — clear the risk lock only after a fresh complete-data check confirms no active breach. Copy monitoring remains OFF after resume.

Capital amounts above are examples only; enter the actual capital values. Baseline dates are saved when configured. Drawdown is calculated from complete daily realised P&L records since the baseline date plus current open-position P&L. It is not a broker-marked account-equity high-water-mark calculation.

## Risk data coverage and limitations
- Upstox daily realised P&L is read from the existing trade P&L and charges workflow.
- During market hours, realised P&L is refreshed every five minutes for configured daily-loss monitoring; the after-close sync continues. A record older than 15 minutes is treated as stale/UNKNOWN.
- The existing Zerodha daily sync is marked PARTIAL because Kite positions do not provide complete delivery-equity back-office P&L and charges. Therefore a complete combined daily P&L/drawdown cannot be asserted until the relevant Zerodha reporting coverage is supplied through the existing import workflow or an approved data source.
- Missing accounts, missing daily records, ambiguous `pnl` fields, and incomplete charges are reported as UNKNOWN; they are never treated as zero.
- The current build does not yet calculate portfolio Greeks or broker margin utilisation. Those are follow-on modules and must not be assumed available in `/risk`.
- Emergency protection cancels only identifiable pending master orders and pending follower orders mapped by the copy engine. It does not close filled positions. Broker cancellation requests are not proof of cancellation; verify order books.
- The engine records risk snapshots and events in the existing persistent SQLite database. Keep a single Render worker instance for this SQLite deployment.

## Rollout
The engine starts in monitoring mode. Configure the actual capital baselines and daily loss limits after reviewing account data. Test with paper mode and live order gates OFF first. Automatic protection should not be considered fully production-validated until broker-specific order cancellation, P&L coverage, and failure scenarios have been tested against the actual accounts.


## V9 — AI Quant Trading Assistant (NIFTY only)

V9 adds an on-demand AI research assistant on top of the existing V8 worker. It uses the existing Upstox NIFTY candle and option-chain functions, stored news summaries, four-account position report and V8 risk snapshot as read-only context. It does not add broker tools to the AI model and does not permit the model to place, modify or cancel orders.

### Render environment variables

| Variable | Purpose | Default / fallback |
|---|---|---|
| `AI_API_KEY` | V9 AI provider key | Falls back to existing `OPENAI_API_KEY` |
| `AI_MODEL` | Model identifier | Falls back to `OPENAI_MODEL`, then `gpt-4.1-mini` |
| `AI_MAX_OUTPUT_TOKENS` | Maximum generated answer length | `1200` (bounded 256–4000) |

Keep API keys only in Render Environment. Do not commit them to GitHub. Existing `OPENAI_API_KEY` and `OPENAI_MODEL` continue to support the existing article-summary feature.

### V9 Telegram commands

- `/ai` — on-demand NIFTY market intelligence report.
- `/ai QUESTION` or `/ask QUESTION` — ask a natural-language NIFTY research question.
- `/aipreview QUESTION` — generate and save a non-executable NIFTY trade research preview (15-minute acknowledgement window).
- `/aiconfirm PREVIEW_ID` — record that the owner has acknowledged the preview for manual review. This command does **not** place, modify, or cancel any broker order.

AI context includes NIFTY candles/indicators, NIFTY option-chain aggregates, latest collected news, available four-account positions and V8 risk status. If a source is unavailable or incomplete, it is labelled as such; missing values are not filled with zero. The model is instructed not to invent premiums, Greeks, probabilities, margin, or market facts.

### Trade execution boundary

AI-generated trade previews are research artifacts only. Acknowledging one with `/aiconfirm` does not authorize or trigger execution. Existing `/suggest` and `/confirm PREVIEW_ID` remain a separate, pre-existing NIFTY Iron Condor order workflow with its own live-trading gates and V8 risk checks. No V9 AI-generated trade idea is automatically converted into broker orders. Always refresh live quotes, review all legs and quantities, and check `/risk` before any separate execution decision.

### Scope and schedule

V9 AI analysis is NIFTY-only and on-demand. Existing market polling, news collection, scheduled legacy news digests, P&L capture, risk monitoring, copy-trading monitoring and broker authentication services are retained unchanged. The V9 assistant does not create scheduled AI reports.

## Copy-trading late/partial fill safety update

The copy engine now separates unfilled, partially filled, and completed master orders:

- `OPEN` master orders may enter the normal `AWAITING_QTY` workflow.
- `PARTIAL` master orders enter `PARTIAL_RECONCILIATION_REQUIRED`; ordinary `/copyqty` is blocked.
- `COMPLETE` master orders enter `LATE_COPY_REVIEW_REQUIRED`; ordinary `/copyqty` is blocked.
- `/copylatepreview MASTER_ORDER_ID` displays the captured master order details only. It is read-only and does not place follower orders.
- Existing database rows with `status=COMPLETE` or `status=PARTIAL` and `copy_state=AWAITING_QTY` are migrated automatically when the worker starts.

Before considering a completed master order for any manual late copy, verify the master account's current net position, all same-day trades and exits, and both follower accounts' current positions directly with the brokers. This release intentionally does not provide automatic late-copy execution.


## V9.2 — Flexible follower targeting and portfolio Greeks

### Copy quantity commands

Follower quantities are **exchange units**, not lots. For live orders, quantities must be valid multiples of the current contract lot size and remain subject to the existing live gate, copy kill switch, risk lock, market-hours check, duplicate protection and broker-specific checks.

- `/copyqty MASTER_ID UPSTOX 75` — target Upstox follower 1 only.
- `/copyqty MASTER_ID UPSTOX2 75` — target Upstox follower 2 only.
- `/copyqty MASTER_ID ZERODHA 75` — target Zerodha only.
- `/copyqty MASTER_ID ALL 75` — same quantity on all three followers.
- `/copyqty MASTER_ID ALL 75 150 75` — separate quantities for Upstox 1, Upstox 2 and Zerodha (exchange units).
- `/copyqty MASTER_ID ALL 75 50` — use 75 Upstox units and 50 Zerodha units.
- `/copyqty MASTER_ID 75 50` — legacy syntax retained (Upstox, Zerodha).
- `/copytargets` — show configured follower credentials and live gates.

`/copyresize` supports the same targeting syntax for existing pending follower orders, including `UPSTOX2`. Selecting one follower preserves the other follower's currently recorded requested quantity. A resize does not create a missing follower mapping.

Only eligible OPEN master orders can enter ordinary `/copyqty`. COMPLETE orders still require read-only late-copy review; PARTIAL orders require reconciliation.

### Positions and Greeks

- `/positions` or `/positions ALL` — all four accounts, open positions, P&L and position-level Greeks.
- `/positions MASTER` — Upstox master.
- `/positions UPSTOX` — first Upstox follower.
- `/positions UPSTOX2` — second Upstox follower.
- `/positions ZERODHA` — Zerodha follower.
- `/greeks [ALL|MASTER|UPSTOX|UPSTOX2|ZERODHA]` — account and portfolio Delta, Gamma, Vega and Theta.
- `/stress` — Greek-based NIFTY ±200-point, implied-volatility ±2.0-vol-point and one-day Theta scenarios.

Greeks are signed net quantity multiplied by per-contract option Greeks. Vega is displayed per one implied-volatility percentage point and Theta per day. The report uses available position Greeks first and otherwise maps positions to Upstox NIFTY option-chain Greeks. Missing data is shown as UNKNOWN/PARTIAL, never as zero. Equity positions have no option Greeks. If non-NIFTY options or unsupported expiries cannot be mapped, the relevant portfolio Greek is incomplete.

Stress results are local Greek approximations, not full repricing. The India VIX percentage move is not assumed to equal the same implied-volatility point move; the report uses an explicit ±2.0 vol-point scenario instead. Results exclude higher-order effects, volatility skew changes, changing Greeks, execution costs and slippage.

No new broker execution route is introduced by V9.2. `/positions`, `/greeks`, `/stress` and `/copytargets` are read-only. All existing V9.1 copy safety gates remain in force.


## Upstox static-egress SSH tunnel (Render → Lightsail)

V9.2 can route Upstox REST requests and the Upstox portfolio WebSocket through a restricted SSH SOCKS5 tunnel. Telegram, news providers (including Google News and GDELT), OpenAI, Zerodha/Kite and other non-Upstox traffic continue to use Render's normal network. When the tunnel is enabled, the code fails closed: it will not silently send Upstox requests directly if the SSH process exits.

### Render environment variables

Set these on the `finandata-telegram-bot` worker only after the Lightsail SSH endpoint and host key have been verified:

- `UPSTOX_SSH_TUNNEL_ENABLED=true`
- `UPSTOX_SSH_HOST=54.191.31.96` (the Lightsail static IP)
- `UPSTOX_SSH_USER=finandata-proxy`
- `UPSTOX_SSH_PORT=22`
- `UPSTOX_SSH_LOCAL_PORT=1080`
- `UPSTOX_SSH_PRIVATE_KEY_B64` = base64 encoding of the dedicated OpenSSH private key; never commit it
- `UPSTOX_SSH_KNOWN_HOSTS` = verified known_hosts line for `54.191.31.96`, not an unverified `ssh-keyscan` result

The Render build command installs `openssh-client`; `requests[socks]` installs PySocks for SOCKS support. On startup, Finandata verifies the SSH process, both permitted Upstox hostnames, and TLS/HTTP connectivity before starting worker threads.

### Generate the Render secret values safely

On the Mac that holds the private key, encode it without printing the private key itself:

```bash
base64 < ~/.ssh/finandata_lightsail | tr -d '\n'
```

Copy that output directly into the Render secret `UPSTOX_SSH_PRIVATE_KEY_B64`. Do not paste it into chat, GitHub, or this README.

To prepare a host-key pin, first get the server's ED25519 host-key fingerprint in the Lightsail browser SSH terminal:

```bash
sudo ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub
```

Then, on the Mac, obtain the candidate known_hosts line:

```bash
ssh-keyscan -t ed25519 54.191.31.96
```

Compare the fingerprint from `ssh-keyscan` with the fingerprint shown by `ssh-keygen`. Only after they match, put the complete `ssh-keyscan` line into Render's `UPSTOX_SSH_KNOWN_HOSTS` secret. This prevents accepting an unverified server key.

### SSH server restrictions

The dedicated `finandata-proxy` account should remain restricted to local TCP forwarding and the Upstox destinations on port 443. Its SSH `Match User` configuration should retain `AllowTcpForwarding local`, `PermitOpen api.upstox.com:443 api-hft.upstox.com:443`, `AllowAgentForwarding no`, `X11Forwarding no`, `PermitTTY no`, `PasswordAuthentication no`, and preferably `ForceCommand /usr/sbin/nologin` so this key is for forwarding only (the `ssh -N` tunnel does not request a shell). Do not enable unrestricted forwarding or open a public SOCKS port.

### Safety and rollout

Keep `COPY_LIVE_ENABLED=false`, `LIVE_TRADING_ENABLED=false`, and the copy kill switch ON while deploying and validating. The tunnel's successful `/` HTTP 404 checks prove network/TLS reachability only; they do not prove Upstox account authorization, IP registration, order permissions, or successful order placement. Verify broker IP registration and account-specific access separately before any live order test.


## V9.3 — Fourth account / second Upstox follower

Adds an independent second Upstox follower token (`FOLLOWER2_UPSTOX_ACCESS_TOKEN`) while retaining the original Upstox follower and Zerodha follower. The new account supports read-only profile/positions checks, pending-order status reconciliation, cancellation/modification, copy order submission, risk position snapshots and `/copytargets` visibility.

Telegram quantity syntax (exchange units):
- `/copyqty MASTER_ID UPSTOX QTY` — first Upstox follower.
- `/copyqty MASTER_ID UPSTOX2 QTY` — second Upstox follower.
- `/copyqty MASTER_ID ZERODHA QTY` — Zerodha follower.
- `/copyqty MASTER_ID ALL UPSTOX1_QTY UPSTOX2_QTY ZERODHA_QTY` — set each follower independently.

The old two-follower syntax remains supported for existing workflows. The new follower starts unconfigured and cannot receive live orders until its own access token is configured and its connection is verified. Historical daily realised-P&L ingestion for this fourth account is not yet included; risk coverage will therefore report incomplete data rather than treating missing P&L as zero. Keep `COPY_MODE=paper` and `COPY_LIVE_ENABLED=false` until all accounts are individually reconciled.


## V9.5 Telegram option chain and manual multi-account order desk

New Telegram commands:

- `/expiries NIFTY` or `/expiries BANKNIFTY` lists live contract expiries.
- `/chain NIFTY YYYY-MM-DD` selects the expiry for this Telegram chat and prints the complete returned chain (CE/PE bid, ask, LTP, OI, delta and IV).
- `/delta NIFTY YYYY-MM-DD 1` builds a defined-risk, four-leg delta-neutral iron-condor preview using live Greeks and bid/ask. It places no orders until `/tradeconfirm PREVIEW_ID`.
- Natural-language `BUY NIFTY 25400 PE 1 LOT` or `SELL NIFTY 25400 PE 1 LOT` creates a single-leg multi-account limit-order preview. A single-leg short option is blocked by default; do not enable `ALLOW_NAKED_OPTION_SELLS` without independent margin and risk controls. If no underlying is written, NIFTY is assumed.
- `/tradeconfirm PREVIEW_ID` confirms a still-valid preview. The default targets are Rakesh (master Upstox), Upstox follower 1, Upstox follower 2 and Manisha (Zerodha).
- `/tradecontinue PREVIEW_ID` submits the two short legs of a delta-neutral condor only after the bot independently verifies that both protective wings are fully filled in every target account.

Safety defaults: `MANUAL_TRADE_LIVE_ENABLED=false`, `LIVE_TRADING_ENABLED=false`, `COPY_LIVE_ENABLED=false`, `MANUAL_TRADE_MAX_LOTS=1`, and `ALLOW_NAKED_OPTION_SELLS=false`. Every preview is a LIMIT order, expires quickly, is tied to the originating Telegram chat, and can be confirmed only once. All broker orders are submitted sequentially; if a leg fails for an account, later legs for that account are stopped. A failed/unknown result must be reconciled in the broker order book before any retry. A submission acknowledgement is not a fill.

For Zerodha static-IP routing, the Lightsail SSH restricted forwarding rule must include `api.kite.trade:443`. In `/etc/ssh/sshd_config.d/finandata-proxy.conf`, the `PermitOpen` line should include all of:

```text
PermitOpen api-hft.upstox.com:443 api.upstox.com:443 wsportfolioupdate-api.upstox.com:443 api.kite.trade:443
```

Validate with `sudo sshd -t` and reload SSH. Do not enable unrestricted forwarding. Set `ZERODHA_STATIC_IP_CONFIRMED=true` only after the Zerodha developer profile shows the Lightsail static IP whitelisted. Zerodha Kite API calls are routed through the same SOCKS transport when the tunnel is enabled.

Live order confirmation requires all of: `MANUAL_TRADE_LIVE_ENABLED=true`, `TRADING_MODE=live`, `LIVE_TRADING_ENABLED=true`, `UPSTOX_SSH_TUNNEL_ENABLED=true`, explicit `TELEGRAM_ALLOWED_CHAT_IDS`, no trading/risk kill switch, and credentials for every target account. Keep live gates OFF until each account has been separately verified and broker/exchange algo permissions are confirmed.

## Private Finandata Web Terminal (V9.6)

The Render service now runs as a **Web Service** while retaining the existing Telegram bot, scheduler, broker connections, persistent SQLite database, option desk, risk engine and copy-trading background worker in the same process.

### Render configuration

1. Change/deploy the service as a Render **Web Service** using the updated `render.yaml`.
2. Set `FINANDATA_WEB_USERNAME` and `FINANDATA_WEB_PASSWORD` in Render Environment. Use a long unique password. Do not put broker credentials in the browser.
3. Keep the existing broker credentials, SSH tunnel settings, Telegram token and persistent disk configuration unchanged.
4. Open the Render service URL in Chrome. The browser will request the web username/password using HTTP Basic authentication.
5. Render's `PORT` environment variable is used automatically; `/healthz` is the health-check endpoint.

### Web terminal features

- Overview of the four configured accounts, trading gates, copy-trading status and recent news.
- Full CE/PE option-chain table for NIFTY and BANK NIFTY, using the existing Upstox master market-data connection and selected expiry.
- Natural-language manual-order preview and explicit confirmation using the existing option desk and its broker/risk/market-hours/static-IP checks.
- Delta-neutral Iron Condor preview with the existing protective-wing-first staged execution flow.
- Read-only positions/P&L view, hybrid news feed and source-health view.
- Emergency stop that sets the copy kill switch and risk lock. It does not cancel broker orders or close positions.

### Important deployment/safety notes

- This UI uses the existing SQLite DB and broker client modules; do not create a second worker with a separate database for the same strategy state.
- Option-chain data is a REST snapshot and is refreshed on demand; this version does not claim a streaming WebSocket option chain.
- The UI labels credential configuration separately from a verified live broker connection.
- Manual execution remains fail-closed. `TRADING_MODE=paper`, `LIVE_TRADING_ENABLED=false`, `MANUAL_TRADE_LIVE_ENABLED=false`, `COPY_MODE=paper`, and `COPY_LIVE_ENABLED=false` are the defaults.
- Keep `FINANDATA_WEB_PASSWORD` private. Never put broker tokens/API secrets in frontend files or browser local storage.
- The emergency stop is a new-order interlock only; it does not cancel open/pending broker orders or flatten positions.

### Existing Render Background Worker migration warning

The current deployment is a Render Background Worker with a persistent SQLite disk. A Background Worker has no public inbound URL, so the browser terminal requires a Render Web Service. Do **not** create and run a second copy of the full bot against a new empty disk while the old worker is still running: that can create two Telegram pollers/schedulers/copy monitors and split order state. Render documents that a persistent disk is accessible to only one service instance and cannot be shared with another service. Before changing service type or creating a replacement service, take a verified SQLite backup of `/var/data/finandata_v4.db` and plan a controlled migration to the Web Service's disk. Keep the existing worker available until the backup is verified; do not delete the old service or disk during the first deployment attempt.

## 10. Private web-terminal gateway through Lightsail (optional)

The web terminal runs inside the existing worker process and uses the same SQLite database. A Background Worker has no public URL. To publish the terminal without creating a second worker, the existing SSH connection can optionally carry a restricted reverse forward to Lightsail. This requires the Lightsail SSH account to allow `PermitListen 127.0.0.1:18080` and Nginx to proxy to `http://127.0.0.1:18080`. Keep `GatewayPorts no`; do not bind the reverse port to `0.0.0.0`.

Set these Render variables only after the Lightsail SSH restriction and Nginx configuration are in place:

- `FINANDATA_WEB_REVERSE_TUNNEL_ENABLED=true`
- `FINANDATA_WEB_REVERSE_REMOTE_PORT=18080`
- `FINANDATA_WEB_REVERSE_LOCAL_PORT=10000` (or the actual `PORT` used by Uvicorn)

The reverse forward is added to the existing SSH process, preserving the local SOCKS5 broker tunnel. It does not create another bot, database, scheduler, or copy-trading process. Keep web authentication enabled with `FINANDATA_WEB_USERNAME` and `FINANDATA_WEB_PASSWORD`. Do not expose the dashboard over plain HTTP: first restrict Nginx to a health-only test, then configure HTTPS before allowing login or dashboard routes.


## V9.9 broker diagnostics update (December 2026)

- Upstox and Zerodha HTTP errors now retain the HTTP status, endpoint, broker/account label, broker request ID (when supplied), and a bounded sanitized response body.
- Response-body logging redacts common credential fields and bearer strings; request headers and submitted order payloads are never logged.
- HTTP failures remain failures. The application does not automatically retry an order after a broker rejection or uncertain response.
- This update does not change live-trading gates, broker endpoints, or execution permissions.

## V9.8 web Order Desk update (December 2026)

This release adds a separate paper-order confirmation path to the authenticated web Order Desk and corrects Upstox order-book reads to use the regular API hostname. It is additive to the V9.7 Lightsail reverse-gateway deployment.

- Web Order Desk defaults to **Paper** mode. The user must explicitly select one or more target accounts; no account is preselected.
- Paper confirmation writes `PAPER_ACCEPTED` records to the additive `manual_paper_orders` SQLite table. It never calls Upstox or Zerodha order-placement APIs. A paper acceptance is not a fill and is not represented as a broker order.
- Paper previews expire, are single-use, require fresh quote validation, and are blocked by the emergency/risk lock.
- Live mode remains disabled unless all independent live gates are enabled. Existing live order preflight and duplicate-submission protections remain in force. This release does not enable live trading.
- Upstox `GET /v2/order/retrieve-all` reads now use `https://api.upstox.com`; order placement, modification and cancellation retain the configured HFT hostname.
- The UI's account checkboxes start unchecked to prevent accidental submission to all accounts.
- `/api/paper/orders` exposes the local paper ledger behind the existing web authentication.

Deployment note: deploy this package to the existing Render Background Worker service, not as a second service. The SQLite change is additive (`CREATE TABLE IF NOT EXISTS`) and does not delete or rewrite existing tables. Keep all live-trading environment gates OFF while testing.


### GOLDM (MCX Gold Mini) manual web terminal

The manual web terminal includes GOLDM in the underlying selector. Its MCX chain is assembled from Upstox MCX option-contract metadata and full market quotes because Upstox documents that its put/call option-chain endpoint is not available for MCX. MCX Greeks are shown as unavailable where the quote API does not provide them.

- `MANUAL_UPSTOX_MCX_PRODUCT=I` (default; use `D` only if that is the product configured and permitted for your account)
- `MANUAL_ZERODHA_MCX_PRODUCT=NRML` (default and required for GOLDM; Zerodha blocks MIS for non-energy commodity options)
- GOLDM live orders are restricted by the application to weekdays 09:00–23:30 IST. MCX holidays, seasonal exchange timings, broker permissions, available margin and broker-side validations still apply.
- Upstox commodity order quantity is sent as number of lots; Zerodha quantity is sent in contract units after validating the broker's own MCX lot size.
- Contract instrument keys, expiry, tick size and lot size are resolved dynamically; none are hard-coded.


## Dashboard intelligence and consolidated P&L upgrade

The web terminal now includes:
- `/api/market`: authenticated NIFTY/BANK NIFTY 1/5/15-minute candles, Upstox LTP quote, EMA 20/50, RSI 14, session VWAP and previous-session pivot levels. If the live LTP endpoint is unavailable, the response labels the last candle close as the fallback rather than claiming it is a live quote.
- `/api/performance`: captured daily realised net P&L by account and imported historical broker reports. The daily-capture total is not a lifetime figure unless the historical period has also been imported and reconciled.
- `/api/risk`: fresh read-only risk snapshot and existing risk-limit evaluation. Displayed drawdown is relative to the configured capital baseline; peak-to-trough maximum drawdown requires a complete historical equity curve.
- `/api/positions`: individual account open P&L, combined open P&L only when all four accounts return usable data, and realised P&L coverage notes.
- `/api/news`: cached article-grounded summaries, sentiment, importance, market impact and publisher links. The latest headlines are still displayed if article extraction or summarisation is unavailable.

The second Upstox follower is now included in the daily realised P&L sync. Configure `FOLLOWER2_UPSTOX_ACCOUNT_ID` to the stable account identifier used by your deployment (default `UPSTOX2`) and `FOLLOWER2_UPSTOX_LABEL` for its display label. Zerodha's current daily capture still has incomplete charge/delivery coverage, so the dashboard deliberately labels the four-account net realised total as partial until complete broker records are available.

The chart and live quote require active Upstox market-data access for the configured NIFTY/BANK NIFTY instrument keys. Market polling is read-only and does not place or modify orders.


## Strategy Lab payoff analysis (read-only)

The web Strategy Lab supports NIFTY and BANKNIFTY candidate screening with editable minimum/maximum absolute option-delta limits, lots per account, expiry and explicit target-account selection. It supports a defined-risk Iron Condor, a naked short strangle, or a **single short leg** where the user selects PE (short put) or CE (short call). Single-leg and naked short-option previews show unlimited theoretical loss and can require substantial margin.

The Strategy Lab calls `POST /api/strategy/preview`, which calculates candidate legs and an expiry payoff curve without creating a trade-preview record or calling any broker order endpoint. It also provides selectable time-decay scenario curves at selected days elapsed before expiry using Black-Scholes repricing, with the option-chain implied volatility held constant and the configured `STRATEGY_RISK_FREE_RATE` (default 6%). These are indicative model estimates, not live MTM forecasts; scenarios are omitted when valid IV is unavailable. The strategy payoff chart scales the per-account lot size across the selected accounts and shows the combined selected-account payoff, with per-account and combined risk figures reported separately. The former `/api/delta/preview` route is retired. The Strategy Lab no longer offers protective-wing submission or short-leg continuation controls. The separate Order Desk and existing copy-trading workflow are unchanged.

The Positions page includes `GET /api/positions/payoff`, which groups identifiable open NIFTY/BANKNIFTY option positions by underlying and expiry and estimates expiry P&L from net quantity and average entry price. Positions whose option symbol/expiry cannot be parsed, plus non-option instruments, are listed as unmatched or excluded. The curve is an expiry intrinsic-value estimate before charges, slippage, exercise costs and early exits; it is not a live mark-to-market forecast. Reported in-chart extrema are only extrema across the displayed price range, not guaranteed maximum profit/loss.

### Open option payoff and portfolio Greeks symbol compatibility

The Positions expiry-payoff parser now recognizes compact NSE option symbols such as
`NIFTY26D1524500PE` (15-Dec-2026, 24500 PE), in addition to spaced and ISO-date
formats. This allows current Zerodha-style compact symbols to be grouped into the
correct NIFTY expiry payoff chart. The NIFTY Greeks lookup also derives the exact
expiry/strike/side identity from compact symbols and requests that expiry's Upstox
option chain, allowing cross-broker symbol formats to match on contract identity.
When an account is unavailable, known Greek subtotals remain visible but are marked
partial; unavailable accounts and symbols missing Greek data are identified. Such
partial subtotals must not be interpreted as complete portfolio Greeks.


## Per-account funds, cash and margin dashboard

The Positions & P&L page includes a read-only **Funds, margin & cash by account** panel for MASTER, UPSTOX, UPSTOX2 and ZERODHA. It shows broker-reported margin available, margin used and cash available separately, with pledged collateral where the broker exposes it.

- Upstox accounts use `GET /v3/user/get-funds-and-margin` (unified cash and pledged-margin availability).
- Zerodha uses Kite Connect `GET /user/margins`, aggregating enabled equity and commodity segments and retaining the segment-level figures in the API response.
- Existing account tokens are reused: `MASTER_UPSTOX_ACCESS_TOKEN` (or `UPSTOX_ACCESS_TOKEN` fallback), `FOLLOWER_UPSTOX_ACCESS_TOKEN`, `FOLLOWER2_UPSTOX_ACCESS_TOKEN`, and `ZERODHA_API_KEY` + `ZERODHA_ACCESS_TOKEN`. No new credentials are required if these are already configured.
- Each account reports independently. An unavailable token or broker API error is shown on that account only; missing values are never substituted with zero.
- Values are broker-reported snapshots and may change during the session. Upstox documents the funds service maintenance window as 00:00–05:30 IST.

The endpoint is `GET /api/margins`. It is read-only and does not submit, modify or cancel orders.

### Candlestick chart

The Overview market chart supports NIFTY 50 and BANK NIFTY, 1/5/15-minute intervals, OHLC candlesticks with volume bars, and an optional close-price line view. Candles are read-only market data from the configured Upstox market-data connection; no orders are sent.

### Interactive chart controls

The Overview candlestick chart supports mouse-wheel and button zoom, drag-to-pan, reset view, horizontal price-line and trendline annotations, undo-last-drawing, and clear-drawings controls. These annotations are browser-session chart overlays and do not alter market data or place orders.

### Open-position payoff and Greeks

The Positions page provides a payoff selector for portfolio-by-underlying/expiry, account-by-underlying/expiry, and each identifiable individual NIFTY/BANKNIFTY option position. The expiry chart marks interpolated breakeven levels and the zero-P&L line. Individual position Greeks are signed net quantity multiplied by available per-contract broker/option-chain Greeks. Delta and Gamma are quantity-adjusted contract Greeks; Vega is per one implied-volatility percentage point and Theta is per day, subject to the broker feed's units. Missing Greeks remain unavailable rather than being treated as zero. Payoff excludes charges, slippage, early exit and exercise costs.

### GIFT NIFTY, crude oil and Market Intelligence

The Overview page includes Upstox GIFT NIFTY global-index quotes and the nearest unexpired MCX CRUDEOIL futures contract. GIFT NIFTY uses `GLOBAL_INDEX|SGX NIFTY` by default (Upstox's instrument master identifies this key as GIFT NIFTY); its documented global feed refresh latency is approximately 120 seconds, so it is not tick-by-tick. MCX CRUDEOIL is resolved from Upstox's daily MCX JSON instrument master and cached in memory for six hours; `CRUDEOIL_INSTRUMENT_KEY` can override this. Quotes are read-only.

Market Intelligence now sorts by published timestamp (falling back to collection timestamp) newest first and offers text search, sentiment, impact, importance and sort filters. The source-health panel remains visible. News timestamps are parsed chronologically rather than compared as raw strings.


The `Greeks / 1 Lot` columns display the raw option-analysis/Upstox Greek values in their native units. They are not multiplied by the exchange lot size and are not divided by the position's lot count. The separate `Position Greeks` columns remain signed, quantity-adjusted exposures.

### Open-position expiry payoff selector and chart

The Positions & P&L page loads `/api/positions/payoff` into a grouped selector for the all-account portfolio, each account/expiry combination, and each individual open option position. The selector renderer is defined once (avoid duplicate same-name browser functions, which silently override one another). The payoff chart uses the underlying price as its x-coordinate, interpolates breakeven crossings, marks each breakeven with a vertical guide and label, and distinguishes positive/negative P&L zones around the zero-P&L line. Estimates remain expiry-only and exclude charges, slippage and exercise costs.

## Broker Connectivity & Copy Trading Monitor (V9.9)

The Accounts & Copy Trading page now includes a read-only connectivity check for each configured account. It tests broker profile authentication and order-book access independently, reports the latest order activity available in the broker order book, and displays saved follower mapping counts by broker. A successful check confirms authenticated read access only; it does not prove live order-placement permission or guarantee fills.

The **Reconcile follower orders** action invokes the existing copy engine's reconciliation routine for known follower order IDs. It reads broker order statuses and updates the local mapping ledger; it does not place, modify, cancel, or retry orders. Unknown/failed orders still require manual broker-side review before any retry.

Endpoints:
- `GET /api/broker-health` — read-only account connectivity and order-book checks.
- `POST /api/copy/reconcile` — guarded manual reconciliation of existing follower order IDs.

## Portfolio risk & drawdown monitor

- The risk page separates fully reconciled daily net realised P&L from broker-reported partial realised values and open-position unrealised P&L. A partial realised value is labelled as known/partial and is never promoted to a complete daily net P&L.
- Combined unrealised P&L remains visible when every account's positions are available, even if one broker's realised P&L is incomplete. Combined daily P&L remains unavailable until realised and unrealised coverage are complete for all four accounts.
- Missing broker data and ambiguous P&L fields remain UNKNOWN; they are not treated as zero. The page displays the account and component causing partial coverage. An incomplete snapshot explicitly says risk thresholds cannot be fully evaluated.
- Configure an actual starting-capital baseline in the Risk Manager page for the combined portfolio or an individual account. Finandata does not infer capital. Baseline drawdown uses recorded P&L since the selected baseline date; it is not peak-to-trough maximum drawdown, which requires a complete historical equity curve.
- Zerodha's Kite day-position realised field may omit delivery-equity back-office P&L and charges. The dashboard therefore discloses this as partial and does not count it as complete net realised P&L. Upload/reconcile the daily Zerodha Console report through the existing daily P&L workflow to complete that coverage.
- Capital baselines are saved through the authenticated, request-guarded `POST /api/risk/capital` endpoint. This is a configuration action only; it does not submit broker orders or alter copy-trading settings.

### Interactive Strategy Lab payoff chart

The Strategy Lab expiry-payoff chart supports pointer/touch inspection and an underlying-price scenario slider. The chart labels the zero-P&L line, interpolated breakeven levels, and the current underlying spot separately. The scenario marker and displayed expiry P&L update as the slider moves; this is an indicative expiry-only estimate based on the generated payoff curve and does not place orders or model early exits, fees, slippage, or changing volatility.


# Finandata Mobile V1 (Android + iOS)

The `mobile/` directory contains a React Native / Expo client for the existing Finandata Render service. It reuses the existing FastAPI routes, database, market-data integrations and copy-trading engine; it does not create a second broker execution engine.

## Mobile capabilities

- Secure username/password sign-in using the existing `FINANDATA_WEB_USERNAME` and `FINANDATA_WEB_PASSWORD` values.
- A revocable 12-hour bearer session stored by the app in iOS Keychain / Android Keystore through Expo SecureStore.
- Home dashboard, GIFT NIFTY and MCX crude quotes, latest news, positions and native one-lot Greeks, payoff/strategy preview, broker health, copy mapping status, manual read-only reconciliation, risk snapshot, emergency stop, orders and margins.
- Manual order preview and confirmation use the existing guarded `/api/trades/preview` and `/api/trades/confirm` endpoints. Server-side trading gates remain authoritative.
- Expo device push-token registration endpoint is included. Actual push delivery is not yet wired to copy-engine events; the API response explicitly says so.

## Backend mobile session endpoints

| Endpoint | Purpose |
|---|---|
| `POST /api/mobile/session` | Validate existing web credentials and issue a 12-hour bearer session |
| `GET /api/mobile/me` | Validate mobile session |
| `DELETE /api/mobile/session` | Revoke current session |
| `POST /api/mobile/push-token` | Register an Expo device token for future notifications |

Existing authenticated API routes accept either HTTP Basic (web terminal) or a valid mobile bearer session. Existing write routes still require `X-FinData-Request: 1` and retain their server-side risk/copy gates. Mobile session tokens are random, stored only as SHA-256 hashes in SQLite, expire after 12 hours, and can be revoked.

## Build the mobile app

1. Install Node.js LTS and a compatible Expo development environment.
2. Copy `mobile/.env.example` to `mobile/.env` and set `EXPO_PUBLIC_API_BASE_URL` to the public HTTPS URL of the existing Render web service. Do not use the Zerodha OAuth callback URL unless it is also the main FastAPI service.
3. From the `mobile/` directory run:

```bash
npm install
npx expo start
```

4. Use Expo Go for an initial development preview where supported, or create native development builds for notification testing. Push notifications require a physical device and an EAS project configured for the app.
5. For Android release: configure the Android application ID, signing credentials and EAS build profile, then build an Android App Bundle.
6. For iOS release: configure the Apple bundle ID, Apple Developer signing and push-notification entitlements, then build for TestFlight/App Store.

## Render configuration

The existing service must have `FINANDATA_WEB_USERNAME` and `FINANDATA_WEB_PASSWORD` set. Keep the service on HTTPS. The mobile API uses the same web credentials, but the password is exchanged for a revocable short-lived bearer token and is not retained by the app. No broker access tokens, Zerodha API secrets, SSH keys or Telegram bot tokens belong in the mobile project or app build.

## Important operational boundaries

- This client is designed for the existing Render web service and its current API contract. It does not authenticate directly with Upstox or Zerodha from the phone.
- Broker OAuth/token renewal remains on the existing server-side workflow. The current API keys/tokens must remain valid on Render.
- Broker connectivity cards reflect read-only profile and order-book checks, not proof of order-placement permission or a fill.
- Copy-trading continues in the existing backend worker. The mobile app displays its state and can request the existing safe reconciliation action; it does not independently fan out broker orders.
- Emergency stop turns on the existing copy kill switch and risk lock; it does not cancel existing broker orders or close positions.
- The strategy preview is read-only. Manual order confirmation is separately guarded by the backend and is subject to existing live-trading gates. Never treat order acceptance as a fill.
- Push-token registration is implemented, but push-event dispatch from copy trading / risk alerts is a follow-on backend integration and is not represented as operational yet.
- Use a private repository. Never commit `.env`, passwords, access tokens, API keys, SSH keys or signing credentials.


## Manual order types

The manual order desk supports LIMIT and MARKET orders. LIMIT prices are passed through as entered (for example ₹102); the broker/exchange remains authoritative and may reject a price that is invalid for the contract. MARKET orders use broker order type `MARKET` and price `0`; execution price is not guaranteed and slippage is possible. Existing live-trading and risk gates remain in force.


### Global index ticker
The web header displays NIFTY 50, BANK NIFTY and India VIX on every page. It requests a combined Upstox quote snapshot every 5 seconds while the browser tab is visible. Configure `NIFTY_INSTRUMENT_KEY`, `BANKNIFTY_INSTRUMENT_KEY`, and optionally `INDIA_VIX_INSTRUMENT_KEY` (default `NSE_INDEX|India VIX`). The displayed percentage is calculated against the quote's previous close. This is a broker snapshot polling display, not an exchange tick-by-tick feed; actual update frequency depends on broker data and market hours.


## 12. Important Market Events Tracker — Free Official Sources

The authenticated Admin Terminal includes a **Market Events** page. It aggregates public schedules from the official US Bureau of Labor Statistics (BLS) iCalendar feed, Federal Reserve FOMC calendar, and RBI MPC schedule. No Trading Economics subscription or API key is used.

- Refresh manually from the Market Events page, or allow the background refresh to run every six hours.
- Events are stored in the existing SQLite database and displayed in IST.
- Official calendars do not always publish a release time; those events display **Time TBA** rather than an invented time.
- The initial source set is intentionally conservative and is not an exhaustive global economic calendar. Forecast/previous/actual values are left blank unless a source provides them.
- HIGH / MEDIUM / LOW is a Finandata heuristic for likely market relevance, not a prediction of direction or volatility.

Official sources: [BLS release calendar](https://www.bls.gov/schedule/news_release/bls.ics), [Federal Reserve FOMC calendar](https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm), and [RBI MPC schedule](https://www.rbi.org.in/scripts/FS_Overview.aspx?fn=2752). This page is read-only and does not place or modify broker orders.
