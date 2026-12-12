# Finandata customer broker workspace extension

## Features
- Adds Strategy Lab (single-leg expiry payoff calculator).
- Adds separate Paper Positions ledger per customer, including mark updates and closing P&L.
- Adds Broker Positions for the signed-in customer's own Upstox and Zerodha accounts.
- Adds Profile forms to validate, save, replace and disconnect each customer's credentials.
- Adds an Order Desk preview-only calculator. No order placement, modify, cancel, exit or copy-trading call exists in the customer routes.
- Broker credentials are encrypted with Fernet before persistence and never returned to the browser.

## Required Render environment variable
Generate a Fernet key locally:

```bash
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

Set the output as `CUSTOMER_BROKER_ENCRYPTION_KEY` in Render. Keep it secret and back it up securely. If this key is lost, saved customer tokens cannot be decrypted. Do not rotate it without a migration plan. Add `cryptography>=42.0.0` to your existing requirements.txt (do not replace other dependencies).

## Broker setup
- Upstox: customer enters their own Analytics Token. Upstox documents read-only account APIs (positions, holdings, orders and P&L) for Analytics Tokens when account API static-IP requirements are met.
- Zerodha: customer enters their own Kite API Key and current Access Token. Kite tokens are normally short-lived/daily; customers must refresh them. Never ask for broker password, PIN, TOTP or API secret.
- Each customer credential is keyed by authenticated `customer_id`; customer A cannot query customer B's credentials or positions.

## Important compliance gate
Do not launch broker connectivity until Upstox/Zerodha confirm that this third-party customer-facing use is permitted for your app and each customer. Upstox's current API usage policy says its personal API market data cannot be redistributed to other users, and new Business API onboarding is currently on hold. Use an exchange-authorised market-data vendor for customer-facing market feeds unless you have the necessary permissions. Customer-supplied credentials do not automatically grant Finandata redistribution or platform rights.

## Deployment
1. Back up your repository and persistent SQLite database.
2. Replace `web_ui.py` and `static/customer.html` with these files. Keep `static/index.html` and all private administrator pages unchanged.
3. Add the cryptography dependency to the existing requirements.txt.
4. Set `CUSTOMER_BROKER_ENCRYPTION_KEY` in Render.
5. Deploy to a staging service first.
6. Test with two separate approved customer accounts and separate broker credentials. Verify customer A cannot access customer B's paper positions or broker positions.
7. Verify all order-write APIs are inaccessible from the customer session.

## API design
Customer routes are authenticated with `finandata_customer_session`. Broker access uses only hard-coded GET endpoints. The customer UI has no execution controls. This package has not been deployed or validated against live broker accounts.
