FINANDATA PUBLIC LANDING PAGE

Included:
- static/landing.html: responsive Finandata marketing landing page.
- WEB_UI_LANDING_ROUTE_PATCH.txt: precise minimal route patch to make the landing page public at / while retaining the protected admin terminal at /app.

Design direction:
- Original Finandata navy and gold visual identity.
- Inspired by the product-led structure of the reference site, without copying its branding, text, testimonials, metrics or proprietary assets.
- Sections: hero, product preview, options/derivatives analytics, market intelligence, equity research, strategy lab, portfolio analytics, quantitative research, workflow, access CTA and disclosures.
- The dashboard and option-chain illustrations are explicitly labelled as illustrative, not live market data.

Deployment:
1. Copy static/landing.html into the existing static directory.
2. Apply WEB_UI_LANDING_ROUTE_PATCH.txt to the CURRENT web_ui.py and static/login.html.
3. Do not replace web_ui.py with an older file. Preserve all existing routes and integrations.
4. Commit and push; redeploy the existing Render Web Service.
5. Test /, /login -> successful login -> /app, /customer/login, /customer/register and /admin/customers.

No backend market-data, scanner, broker, order, copy-trading, database or customer permission logic is modified by the landing HTML itself.
