# Finandata V4 — Render cloud deployment

This package runs a Python Telegram market-monitoring worker on Render. It is designed to run independently of your laptop/Jupyter session.

## Included
- `main.py`: long-running Telegram bot + market/news scheduler
- `requirements.txt`: Python dependencies
- `render.yaml`: Render Background Worker Blueprint with a persistent disk
- `.env.example`: configuration reference
- `.gitignore`: keeps secrets and local databases out of Git

## Important scope note
This is a cloud-ready implementation of the V4 workflow described in the project handoff. It includes Telegram commands, Google News RSS collection, Upstox candle/option-chain calls, SQLite persistence, scheduled market monitoring, and optional OpenAI headline summaries. It is not a byte-for-byte conversion of the earlier notebook cell. Validate Upstox instrument keys and API response compatibility in paper/observation mode before relying on its outputs. It does not place orders.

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

## 8. Operational notes
- The worker is intended to run continuously; your computer can be off.
- Render Background Workers do not expose a public website URL.
- A persistent disk is required for SQLite data to survive deploys/restarts.
- The bot does not place trades.
- Market-hours logic uses weekdays and IST clock times, but does not include an exchange holiday calendar.
- News RSS collection continues every five minutes after market hours; weekday broadcasts are scheduled for 4:00 PM and 7:00 PM IST.
- NIFTY post-market technical report is broadcast at 3:40 PM IST. It uses daily candles and calculates next-session classic pivot support/resistance from the previous trading day's OHLC. Use `/technicals` to request it manually.
- Daily pivot levels are reference zones, not guaranteed support/resistance or trading signals.
- Headlines come from Google News RSS; this is not a complete exchange-announcement/news terminal.
- Sentiment is a simple keyword score, not a calibrated prediction.
- Option-chain endpoints and response schemas can change; confirm current Upstox documentation and inspect logs.
- The India VIX command is intentionally not wired to a guessed instrument key in this package.
- If the Upstox token expires, market/option calls stop until you replace it.
- Back up important SQLite data periodically. Render disk snapshots/backup behavior depends on your service plan and current Render offering.

## 9. Updating the bot
Edit `main.py`, commit and push to `main`. Render auto-deploys when enabled. Since a persistent disk is attached, Render stops the old instance before starting the replacement to protect disk data.

## Troubleshooting
- **Worker exits immediately**: inspect logs; missing `TELEGRAM_BOT_TOKEN` is fatal.
- **Telegram 401**: check bot token.
- **Upstox 401**: renew access token and update Render environment.
- **No candles**: verify instrument key, token scopes, and market session.
- **Option chain empty**: verify underlying key, expiry availability, and API entitlement.
- **No news**: check outbound network access and Google News RSS response in logs.
- **Bot says access denied**: add the numeric chat ID to `TELEGRAM_ALLOWED_CHAT_IDS`.


### News collection troubleshooting
- `/news` and `/summary` trigger an immediate RSS refresh before responding.
- RSS requests use an explicit user-agent and timeout; logs report feed failures, parse warnings, fetched entries and newly inserted headlines.
- If no headlines appear, inspect Render Logs for `News feed failed` or `RSS feed returned zero entries`. A Google News RSS outage, network restriction, or empty search response can still result in no headlines.


### NIFTY candle fallback
- `/nifty` and `/market` first request current-session 5-minute intraday candles.
- If Upstox returns an empty intraday candle array, the bot now retries the V3 historical-candle endpoint for the latest seven calendar days, so the most recent trading session can still be analysed after market hours and across weekends/holidays.
- If both endpoints return no candles, check `NIFTY_INSTRUMENT_KEY`, the current Upstox access token, API permissions and Render Logs. The bot does not fabricate market prices.
