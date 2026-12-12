# Customer Overview UI Update

This update aligns the customer Market Overview with the administrator terminal's information hierarchy and dark navy/gold visual design while preserving customer isolation.

- Shows research-only access, the signed-in customer's own broker connection count, loaded headlines, and preview-only order status.
- Portfolio P&L is calculated only from the authenticated customer's own broker positions and paper ledger.
- Adds customer-authenticated public market snapshot cards for GIFT NIFTY, crude oil, USD/INR futures, and the US 10-year yield.
- Adds the NIFTY intraday chart, current available technical indicators, VIX-based expected ranges, pivot levels, and latest news.
- Does not expose administrator trading mode, administrator broker accounts, emergency lock state, copy-trading state, or other customers' data.
- Does not add order execution or broker write APIs.

Deploy `web_ui.py` and `static/customer.html` together. Existing customer authentication and research-only controls remain in place.
