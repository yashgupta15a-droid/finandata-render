# Finandata Market Events Tracker — free official-source version

## Included
- Admin Terminal Market Events page, impact levels and filters.
- Official-source adapters for BLS iCalendar, Federal Reserve FOMC calendar and RBI MPC schedule.
- No Trading Economics API, API key, subscription or paid calendar provider.
- SQLite persistence with idempotent event keys and migration for `time_known`.
- Refresh on demand and every six hours in the background.
- Dates without a published time are explicitly displayed as **Time TBA**.
- Source health and source URLs are returned by the API.

## Deploy
1. Replace the repository with this package or merge the changed files: `web_ui.py`, `static/index.html`, `.env.example`, `README.md`.
2. Remove `TRADING_ECONOMICS_API_KEY` from Render if you previously added it; it is no longer read.
3. Deploy and sign in to the Admin Terminal → Market Events → Refresh calendar.
4. Check source status and event count. A source may temporarily fail or change its page format; other sources continue to load.

## Limitations
This is a conservative first-party source set, not a complete global calendar. It currently covers US BLS scheduled releases, FOMC meeting dates and RBI MPC schedule. NSE company event calendar and MoSPI advance release calendar are not yet automated in this version. Forecast, previous and actual values are not invented. Impact labels are estimates and non-directional.

The event tracker is read-only and does not change broker connections, order placement, copy trading, strategy execution or risk gates.
