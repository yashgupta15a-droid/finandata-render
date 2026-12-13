FINANDATA TRADINGVIEW ADVANCED CHART INTEGRATION

Files in this package:
- static/customer.html: customer Equity Research profile includes TradingView Advanced Chart.
- static/private_scanner.html: owner-only private NIFTY 500 scanner includes TradingView Advanced Chart.

Integration details:
- Uses TradingView's documented Advanced Chart embed script.
- Scanner symbols are mapped to BSE:SYMBOL for the public widget feed.
- Candlesticks, built-in indicator presets (RSI, MACD, moving average), drawing toolbar, date ranges and daily/weekly/monthly quick timeframes are enabled. The widget also retains its own interval selector and symbol search.
- Important market-data limitation: TradingView's current public-widget market list identifies BSE stocks as end-of-day data; NSE is not listed as a supported public-widget exchange. Therefore this embed is configured for BSE symbols where a matching ticker exists, and it does not provide NSE intraday data. Some symbols may require manual symbol search or may not be available. A paid TradingView account does not upgrade the public widget's exchange data.
- The chart uses TradingView's own market-data feed. It is not sourced from Upstox, is not a real-time Upstox chart, and is not used to calculate Finandata scanner signals.
- Admin chart is served inside the existing /private-scanner page protected by the existing owner authentication. Customer chart appears only inside the existing authenticated customer portal. No new API routes, permissions, environment variables or backend changes are introduced.
- No broker, scanner, live trading, copy-trading or database code is changed.

Deployment:
1. Extract this ZIP.
2. Replace static/customer.html in the existing web service.
3. Replace static/private_scanner.html in the existing web service.
4. Do not replace web_ui.py, main.py, background worker files, broker modules or environment variables.
5. Commit/push and redeploy the existing Render Web Service.

Validation performed: JavaScript syntax checks, HTML duplicate-ID checks, package integrity checks. External TradingView widget loading and live Render behavior must be verified after deployment in a browser.

Official references:
- Advanced Chart widget: https://www.tradingview.com/widget-docs/widgets/charts/advanced-chart/
- Technical analysis and drawings demo: https://www.tradingview.com/widget-docs/widgets/charts/advanced-chart/demos/technical-analysis/
- Public widget data FAQ: https://www.tradingview.com/widget-docs/faq/data/
- Available Asia/Pacific markets: https://www.tradingview.com/widget-docs/markets/asia-pacific/
