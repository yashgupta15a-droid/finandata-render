FINANDATA LANDING PAGE + WEB UI UPDATE

Included files:
- web_ui.py: updated from the latest web_ui(6).py available in your Library, with public homepage at / and authenticated admin terminal at /app. Existing API routes and authentication logic are otherwise unchanged.
- static/landing.html: the public Finandata landing page.

DEPLOY
1. Back up your current project files.
2. Replace the project web_ui.py with this web_ui.py.
3. Copy static/landing.html into your existing static/ folder.
4. In your existing static/login.html, change the successful admin login redirect destination from '/' to '/app'. Do not change the fetch to /api/web/session or cookie/authentication logic. This login.html source was not present in the files available for this update, so it is intentionally not replaced.
5. Commit and push; redeploy the existing Render Web Service.

URLS AFTER DEPLOYMENT
- Public homepage: /
- Admin login: /login
- Admin terminal: /app
- Customer login and registration routes remain unchanged.

IMPORTANT
The web_ui.py source used here is web_ui(6).py, dated 12 Dec 2026, the newest web_ui.py source found in the available Library. If you have made newer unshared backend changes directly in Render/GitHub after that file, do not overwrite them blindly; upload the current web_ui.py first so those changes can be merged. No broker, order, scanner, database, or trading logic was intentionally modified.
