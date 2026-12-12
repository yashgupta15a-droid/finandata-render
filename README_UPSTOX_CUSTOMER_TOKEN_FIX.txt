FINANDATA — CUSTOMER UPSTOX TOKEN FIX

WHAT CHANGED
- Customer Profile now asks for the customer's own standard Upstox OAuth access token, not an Analytics Token.
- The backend validates that token using Upstox /v2/user/profile and stores it encrypted in the existing customer-scoped broker record.
- Customer positions and holdings continue to use the token belonging to the signed-in customer only.
- Customer broker HTTP requests are direct read-only GET requests; this code path does not use the administrator's Upstox token or administrator SOCKS tunnel.
- HTTP 401, HTTP 403 and HTTP 429 now produce distinct explanations.
- No broker order endpoints, admin trading logic, copy-trading logic, or live-trading gates were changed.

FILES
- web_ui.py
- static/customer.html

RENDER DEPLOYMENT
1. Replace web_ui.py and static/customer.html in your repository.
2. Keep CUSTOMER_BROKER_ENCRYPTION_KEY unchanged. Do not regenerate it.
3. Commit, push, and redeploy the Finandata Web Service.
4. In Customer Profile & Broker Connections, paste the customer's own standard Upstox OAuth access token and click Validate & Save.
5. The standard OAuth token generally expires daily; the customer must refresh/re-authorize and save a fresh token when required.

IMPORTANT
- Do not paste an Analytics Token into this field. Upstox documents different static-IP requirements for Analytics Token account endpoints.
- This customer-token path is read-only. It does not place, modify, cancel, or exit orders.
- Upstox's API usage policy distinguishes private personal use from third-party/business API use. Before enabling this for multiple Finandata customers in production, obtain confirmation/approval from Upstox for the multi-customer platform use case. The code change does not grant that approval.
- Live Upstox account testing has not been performed in this build environment.
