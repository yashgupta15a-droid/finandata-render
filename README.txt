FINANDATA LANDING PAGE — SELF-CONTAINED IMAGE FIX

This landing.html embeds the six actual Finandata screenshots directly in the HTML.
You only need to replace your project's static/landing.html. You do NOT need to copy
an assets folder or create static/assets.

Deployment:
1. Replace static/landing.html with this file.
2. Commit and push to GitHub.
3. Redeploy the Render web service.
4. Open https://finandata.duckdns.org/ and hard-refresh (Ctrl+Shift+R / Cmd+Shift+R).

This fixes missing-image paths that caused the browser to display alt text instead
of the screenshots. No backend, broker, or trading logic is changed.
