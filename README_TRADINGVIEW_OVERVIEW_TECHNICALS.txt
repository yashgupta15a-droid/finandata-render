FINANDATA TRADINGVIEW OVERVIEW + CHARTS & TECHNICALS UPDATE

Files:
- static/index.html: admin Overview TradingView chart plus a new owner-only Charts & Technicals page.
- static/customer.html: customer Overview TradingView chart and TradingView chart in Charts & Technicals.

Behavior:
- Both admin and customer pages use the TradingView Advanced Chart embed with candlesticks, moving-average study preset, date ranges, symbol search and the built-in drawing toolbar. RSI and MACD are no longer preloaded on any TradingView chart.
- Admin Overview chart follows the NIFTY / BANK NIFTY selector and selected intraday interval. Admin Charts & Technicals has its own symbol/interval controls and a Finandata technical snapshot from the existing private Upstox market endpoint.
- Customer Overview chart displays NIFTY. Customer Charts & Technicals follows its NIFTY / BANK NIFTY and interval selectors. The existing customer technical indicator suite remains sourced from its existing customer API.
- No backend routes, database, broker tokens, scanner logic, trading, copy trading, order execution, or authentication logic are changed.

Data and licensing notes:
- TradingView chart data is independent from Upstox. Widget exchange coverage, intraday availability, delay and real-time entitlements are controlled by TradingView and may vary by symbol/account. NSE:NIFTY and NSE:BANKNIFTY are requested as TradingView symbols; if unavailable in the public embed for the user's region/entitlements, use the widget's symbol search or request a separately licensed datafeed integration.
- Existing Finandata quote and technical calculations remain unchanged and should not be assumed to match TradingView candles exactly.
- The widget is a public TradingView embed, not a TradingView broker connection and does not submit trades.

Deployment:
1. Extract ZIP.
2. Replace static/index.html and static/customer.html in the existing Render Web Service.
3. Keep static/private_scanner.html and all other files unchanged.
4. Commit, push and redeploy the existing Web Service.

Validation:
- Inline JavaScript syntax checks and duplicate-ID checks should be run before deployment.
- Live TradingView iframe loading and Render behavior require browser testing after deployment.


Latest chart preference update:
- Removed the preloaded RSI and MACD studies from all TradingView chart embeds in both admin and customer pages, including Overview, Charts & Technicals, and the customer Equity Research stock chart.
- The separate Finandata technical snapshot/cards and existing API calculations are unchanged; RSI and MACD may still appear there as standalone research metrics.
