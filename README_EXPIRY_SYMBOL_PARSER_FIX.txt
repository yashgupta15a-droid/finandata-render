FINANDATA — OPTION EXPIRY DISPLAY FIX

Issue
Positions table showed "Expiry unavailable" for monthly symbols such as
NIFTY26DEC25300PE.

Cause
The browser-side parser only recognized the compact one-character month-code
format and expected an explicit day. It did not recognize three-letter month
symbols with an omitted day.

Fix
- Recognizes three-letter month symbols JAN..DEC.
- Recognizes monthly symbols such as NIFTY26DEC25300PE.
- Derives monthly index expiry as the last Tuesday of the named month.
- Recognizes explicit-day three-letter symbols and the existing compact format.
- Displays the instrument name and expiry separately.

Validation
Node.js parser tests passed for:
- NIFTY26DEC25300PE -> 29 Dec 2026
- NIFTY26DEC2925300PE -> 29 Dec 2026
- NIFTY26D2925300PE -> 29 Dec 2026
- NIFTY26N2424300CE -> 24 Nov 2026

Deployment
Replace the root index.html and static/index.html from this package, commit,
push to GitHub, and redeploy the Render Web Service. No database migration
or environment variable change is required.

Scope
This corrects the browser display parser. It does not change broker instrument
keys, expiry selection sent to Upstox, or order placement.
