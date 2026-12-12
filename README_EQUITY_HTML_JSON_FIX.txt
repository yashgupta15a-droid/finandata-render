FINANDATA EQUITY RESEARCH — HTML/JSON RESPONSE DIAGNOSTIC FIX

Files
- web_ui.py (included unchanged from the previous Upstox fundamentals package)
- static/customer.html (API response handling improved)

What changed
- The shared frontend API helper now checks HTTP status and Content-Type before parsing.
- It reads the response body safely and reports when an API request receives HTML/text instead of JSON.
- The diagnostic includes HTTP status, final URL, content type, and HTML page title when available.
- Login redirects are identified more clearly. The frontend no longer throws the opaque "Unexpected token '<'" error.

Why this matters
That browser error means the frontend tried to parse an HTML response as JSON. Common causes are a sign-in redirect, a Render/proxy error page, a missing API route, or the wrong web service responding. This patch exposes which URL/status/content type caused it; it does not pretend to repair an unknown server-side deployment or authentication failure.

Deployment
1. Back up current web_ui.py and static/customer.html.
2. Replace them with the two files in this ZIP.
3. Commit/push and redeploy the existing Render Web Service.
4. Open Equity Research again. If it still fails, copy the complete new error message, especially HTTP status and Final URL, and share the matching Render log entry.

No database migration or new environment variable. No broker, order, position, or copy-trading logic changed. Do not replace Background Worker files.
