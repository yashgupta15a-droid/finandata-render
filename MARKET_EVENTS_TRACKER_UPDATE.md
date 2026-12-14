# Finandata Market Events Tracker — free official-source parser fix

## Fixes in this update
- Corrected Federal Reserve calendar parsing where month names and meeting-day ranges appear in separate page elements.
- Added parsing of near-term FOMC minutes dates from the Fed's Upcoming Dates section.
- Improved BLS iCalendar parsing for CRLF line endings, folded lines and DTSTART parameters.
- Added RBI MPC minutes publication dates using RBI's stated publication rule (14th day after policy day, at 5 PM IST), alongside future MPC decision dates.
- Source health now distinguishes a reachable source from successful event extraction and reports extracted event counts.
- The empty-calendar message points users to source extraction counts rather than implying that source reachability means events were found.

## Included official sources
- BLS (US): official iCalendar release schedule.
- Federal Reserve: official FOMC calendar and upcoming dates.
- RBI: official MPC meeting schedule and minutes publication rule.

## Deploy
1. Replace the repository with this package or merge `web_ui.py`, `static/index.html` and this documentation.
2. No paid API key or Trading Economics account is required.
3. Deploy to Render, sign in, open Market Events and click **Refresh calendar**.
4. Confirm the source diagnostics show both source reachability and extracted event counts.

## Important limitations
- Official sources do not generally provide consensus forecasts. Forecast, previous and actual values remain blank unless an official/free source provides them.
- RBI minutes dates are calculated from the RBI publication rule; the UI should identify them as rule-derived rather than a separately announced calendar event.
- Source coverage is not exhaustive. Event impact is a Finandata heuristic, not a directional forecast.
- The tracker remains read-only and does not change broker connections, order placement, copy trading, strategy execution or risk gates.
