FINANDATA LOGO + ADMIN LOGIN REDIRECT FIX

Files:
- static/landing.html
- static/login.html
- web_ui.py

Fixes:
1. Public landing-page wordmark is now the single word FINANDATA.
2. Admin login success now navigates to /app, not /.
3. Backend route behavior is preserved:
   - GET / serves the public landing page.
   - GET /login serves the admin login page.
   - POST /api/web/session authenticates and sets the existing secure session cookie.
   - GET /app checks the existing finandata_session and serves static/index.html only to an authenticated admin.
4. Existing customer routes and trading/broker APIs are retained from the supplied web_ui_updated.py.

Deploy:
- Replace web_ui.py in project root.
- Replace static/landing.html and static/login.html.
- Commit/push and redeploy the Render Web Service.
- Open https://finandata.duckdns.org/login, sign in, and it should open /app.
- Public homepage remains https://finandata.duckdns.org/

Do not change environment credentials. This package does not deploy itself.
