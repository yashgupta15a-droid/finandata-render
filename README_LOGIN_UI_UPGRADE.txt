FINANDATA LOGIN PAGE UI UPGRADE

Changed file:
- static/login.html

What changed:
- Customer portal is now the primary, visually highlighted area.
- Separate prominent Customer Sign In and Create Customer Account actions.
- Existing administrator/private terminal login remains available in a clearly separated panel.
- Existing admin authentication endpoint, remember-me behavior, password visibility toggle, and session flow are preserved.
- Customer links use the existing routes: /customer/login and /customer/register.

Deployment:
1. Replace static/login.html in your repository.
2. Commit and push the change.
3. Redeploy the Finandata web service on Render.

No backend, database, broker, trading, or order-execution code is changed.
