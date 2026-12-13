FINANDATA LANDING PAGE + WEB UI UPDATE (FEATURE EXPANSION)

Included files:
- web_ui.py: public homepage at / and authenticated admin terminal at /app. Existing API routes and authentication logic are retained from the previously prepared source.
- static/landing.html: updated public landing page describing algo trading, tailor-made strategy building, backtesting, payoff through expiry, terminal order placement, multi-broker positions, latest market news and interactive equity research examples.

DEPLOY
1. Back up your current project files.
2. Replace web_ui.py with the included file only if it is still based on your current deployed source.
3. Copy static/landing.html into your project's static/ folder.
4. In static/login.html, set successful admin login redirect to /app (preserve the existing session request and authentication logic).
5. Commit and push; redeploy the existing Render Web Service.

URLS AFTER DEPLOYMENT
- Public homepage: /
- Admin login: /login
- Admin terminal: /app
- Customer login and registration routes remain unchanged.

IMPORTANT
The backend source was derived from web_ui(6).py dated 12 Dec 2026, the latest web_ui.py source found in the available Library. If newer changes exist in GitHub or Render, merge this homepage route into that current source rather than overwriting newer work. No broker, order, scanner, database or trading logic was intentionally changed. Feature descriptions are subject to actual account permissions, data-provider coverage and deployment configuration.
