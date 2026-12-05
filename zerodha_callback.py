"""Minimal server-side Kite Connect login callback for Finandata.

This service exchanges the short-lived request_token for an access_token.
It deliberately does not persist or log the access token. The owner copies
it into the Background Worker's ZERODHA_ACCESS_TOKEN environment variable.
"""
import hashlib
import html
import os
from urllib.parse import urlencode

import requests
from flask import Flask, Response, redirect, request

app = Flask(__name__)

API_KEY = os.getenv("ZERODHA_API_KEY", "").strip()
API_SECRET = os.getenv("ZERODHA_API_SECRET", "").strip()
KITE_LOGIN = "https://kite.zerodha.com/connect/login"
KITE_SESSION = "https://api.kite.trade/session/token"


def page(title: str, body: str, status: int = 200) -> Response:
    markup = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)}</title>
<style>body{{font-family:system-ui,-apple-system,sans-serif;max-width:760px;margin:48px auto;padding:0 18px;line-height:1.55;color:#172033}} .panel{{border:1px solid #d8deea;border-radius:12px;padding:22px}} textarea{{width:100%;min-height:110px;box-sizing:border-box;font-family:monospace}} .muted{{color:#596579;font-size:14px}} code{{overflow-wrap:anywhere}}</style></head>
<body><main class="panel"><h2>{html.escape(title)}</h2>{body}</main></body></html>"""
    response = Response(markup, status=status, mimetype="text/html")
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Content-Security-Policy"] = "default-src 'none'; style-src 'unsafe-inline'; form-action 'none'; base-uri 'none'; frame-ancestors 'none'"
    return response


@app.get("/healthz")
def healthz():
    return {"status": "ok", "service": "finandata-zerodha-auth"}


@app.get("/")
def home():
    if not API_KEY or not API_SECRET:
        return page("Finandata Zerodha authentication", "<p>Server configuration is incomplete. Set ZERODHA_API_KEY and ZERODHA_API_SECRET in this Render Web Service.</p>", 503)
    return page(
        "Finandata Zerodha authentication",
        "<p>This endpoint connects your own Zerodha account to Finandata.</p>"
        "<p><strong>Only continue if you are the account holder.</strong></p>"
        "<p><a href='/zerodha/login'>Connect Zerodha account</a></p>"
        "<p class='muted'>The access token is displayed once after successful login and is not stored by this callback service.</p>",
    )


@app.get("/zerodha/login")
def zerodha_login():
    if not API_KEY or not API_SECRET:
        return page("Configuration error", "<p>Set ZERODHA_API_KEY and ZERODHA_API_SECRET in Render.</p>", 503)
    query = urlencode({"v": "3", "api_key": API_KEY})
    return redirect(f"{KITE_LOGIN}?{query}", code=302)


@app.get("/zerodha/callback")
def zerodha_callback():
    if not API_KEY or not API_SECRET:
        return page("Configuration error", "<p>Server credentials are not configured.</p>", 503)

    status = request.args.get("status", "")
    request_token = request.args.get("request_token", "").strip()
    if status != "success" or not request_token:
        # Do not echo request_token or other callback query values into the page/logs.
        return page("Zerodha login not completed", "<p>Login was cancelled or did not return a valid request token. Return to Finandata and try again.</p>", 400)

    checksum = hashlib.sha256((API_KEY + request_token + API_SECRET).encode("utf-8")).hexdigest()
    try:
        response = requests.post(
            KITE_SESSION,
            headers={"X-Kite-Version": "3"},
            data={"api_key": API_KEY, "request_token": request_token, "checksum": checksum},
            timeout=20,
        )
        response.raise_for_status()
        payload = response.json()
        data = payload.get("data") or {}
        access_token = data.get("access_token")
        user_id = data.get("user_id", "")
        if payload.get("status") != "success" or not access_token:
            return page("Token exchange failed", "<p>Zerodha did not return an access token. Start a fresh login and try again.</p>", 502)
    except requests.RequestException:
        app.logger.warning("Kite token exchange request failed (HTTP/network error)")
        return page("Token exchange failed", "<p>Could not complete the Zerodha token exchange. Start a fresh login and try again.</p>", 502)
    except (ValueError, TypeError):
        app.logger.warning("Kite token exchange returned an invalid response")
        return page("Token exchange failed", "<p>Zerodha returned an unexpected response. Start a fresh login and try again.</p>", 502)

    # Token is intentionally not written to logs, files, database, or query strings.
    safe_token = html.escape(access_token, quote=True)
    safe_user = html.escape(str(user_id), quote=True)
    body = (
        "<p><strong>Zerodha authentication succeeded.</strong></p>"
        f"<p>Account: <code>{safe_user}</code></p>"
        "<p>Copy this access token directly into the Render Environment for your Finandata Background Worker as <code>ZERODHA_ACCESS_TOKEN</code>.</p>"
        f"<textarea readonly spellcheck='false'>{safe_token}</textarea>"
        "<p class='muted'>This token is sensitive and valid for the trading day only. Do not send it to anyone or paste it into GitHub, Telegram, or this chat. Close this page after copying it. This callback service does not retain the token.</p>"
    )
    return page("Zerodha connected", body)


if __name__ == "__main__":
    # Local-only convenience; Render runs this app with Gunicorn.
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "10000")))
