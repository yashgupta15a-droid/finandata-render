# Finandata — Zerodha authentication callback setup

This is a separate Render **Web Service** used only for the Zerodha login callback. Keep the existing `finandata-telegram-bot` Background Worker running; do not change its service type.

## 1. Create a Render Web Service

Create a new Web Service from the same GitHub repository and branch that contains this project.

- Name: `finandata-zerodha-auth`
- Root Directory: `finandata_render` (use the actual repository path if different)
- Runtime: Python
- Build Command: `pip install -r requirements.txt`
- Start Command: `gunicorn --bind 0.0.0.0:$PORT --workers 1 zerodha_callback:app`
- Health Check Path: `/healthz`

Use a paid always-on instance for dependable login availability, or confirm the behavior of a sleeping/free instance before relying on it.

## 2. Configure Web Service environment variables

In the **new Web Service** (not the Background Worker), add:

- `ZERODHA_API_KEY` = API key from the Zerodha developer app
- `ZERODHA_API_SECRET` = API secret from the Zerodha developer app

Never put the API secret in GitHub or in this repository. Do not share it in Telegram or ChatGPT.

## 3. Set the Zerodha Redirect URL

After the new Web Service is deployed, copy its public `onrender.com` URL from Render. In the Zerodha developer app, set Redirect URL to:

`https://YOUR-AUTH-SERVICE.onrender.com/zerodha/callback`

Save the app settings. The redirect URL must exactly match the callback route above, including HTTPS and path.

## 4. Test login

Open:

`https://YOUR-AUTH-SERVICE.onrender.com/`

Choose **Connect Zerodha account**, sign in to the correct Zerodha account, and complete the authorization. The callback exchanges the short-lived request token server-side and displays the access token once. The app does not write the access token to logs or persist it.

## 5. Put the access token in the existing Background Worker

Copy the token from the success page and add this environment variable to the existing `finandata-telegram-bot` Background Worker:

- `ZERODHA_ACCESS_TOKEN` = newly generated access token

Save changes and allow the worker to restart. The V5 worker does not yet consume this variable; it is reserved for the V6 copy-trading integration.

Kite access tokens expire at the end of the trading day / next morning. Repeat the login and update the worker's token when a fresh token is required. Do not enable copy trading until the follower order APIs, order reconciliation and broker permissions have been tested.

## Security notes

- The callback service requires the API key and secret as server-side environment variables.
- The callback exchanges request tokens immediately and does not persist or log access tokens.
- The access token is shown in the browser once so the owner can copy it into Render. Do not leave the page open or share it.
- This callback service is an authentication bootstrap only. It does not place orders and does not implement the complete three-account copy engine.
