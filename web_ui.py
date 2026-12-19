"""Private Finandata web terminal.

Runs inside the existing Render process so the same persistent SQLite database,
broker clients, SSH tunnel, risk engine and copy-trading state are reused.
"""
from __future__ import annotations

import calendar
import hmac
import csv
import concurrent.futures
import hashlib
import secrets
import gzip
import time
import urllib.request
import urllib.parse
import json
import math
import os
import re
import sqlite3
import smtplib
import ssl
from email.message import EmailMessage
from html import escape as html_escape
import threading
from datetime import datetime, date, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from urllib.error import HTTPError, URLError

import copy_trading
import option_desk
import risk_engine
import performance

IST = ZoneInfo("Asia/Kolkata")
BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
DB_PATH = os.getenv("DB_PATH", "/var/data/finandata_v4.db")
WEB_USERNAME = os.getenv("FINANDATA_WEB_USERNAME", "")
WEB_PASSWORD = os.getenv("FINANDATA_WEB_PASSWORD", "")
WEB_CHAT_ID = "finandata-web-terminal"
security = HTTPBasic(auto_error=False)
app = FastAPI(title="Finandata Trading Terminal", docs_url=None, redoc_url=None, openapi_url=None)



_MACRO_INSTRUMENT_CACHE = {"loaded_at": 0.0, "crude_key": None, "crude_symbol": None, "crude_expiry": None, "usdinr_key": None, "usdinr_symbol": None, "usdinr_expiry": None}
_MACRO_INSTRUMENT_LOCK = threading.Lock()

def _resolve_mcx_future_instrument(underlying):
    """Resolve the nearest unexpired MCX futures contract from Upstox's daily master."""
    underlying = str(underlying).upper().strip()
    env_prefix = "CRUDEOIL" if underlying == "CRUDEOIL" else "USDINR"
    override = os.getenv(f"{env_prefix}_INSTRUMENT_KEY", "").strip()
    if override:
        return {"instrument_key": override,
                "trading_symbol": os.getenv(f"{env_prefix}_TRADING_SYMBOL", f"{underlying} FUT"),
                "expiry": os.getenv(f"{env_prefix}_EXPIRY", "") or None}
    now = time.time()
    cache_key = "crude" if underlying == "CRUDEOIL" else "usdinr"
    with _MACRO_INSTRUMENT_LOCK:
        key_field, symbol_field, expiry_field = f"{cache_key}_key", f"{cache_key}_symbol", f"{cache_key}_expiry"
        if _MACRO_INSTRUMENT_CACHE[key_field] and now - _MACRO_INSTRUMENT_CACHE["loaded_at"] < 21600:
            return {"instrument_key": _MACRO_INSTRUMENT_CACHE[key_field],
                    "trading_symbol": _MACRO_INSTRUMENT_CACHE[symbol_field],
                    "expiry": _MACRO_INSTRUMENT_CACHE[expiry_field]}
        url = "https://assets.upstox.com/market-quote/instruments/exchange/MCX.json.gz"
        request = urllib.request.Request(url, headers={"User-Agent": "Finandata/9.9 market-data"})
        with urllib.request.urlopen(request, timeout=10) as response:
            raw = gzip.decompress(response.read())
        payload = json.loads(raw.decode("utf-8"))
        rows = payload if isinstance(payload, list) else payload.get("data", payload.get("instruments", []))
        today = datetime.now(IST).date()
        candidates = []
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict):
                continue
            if row.get("segment") != "MCX_FO" or str(row.get("instrument_type") or "").upper() != "FUT":
                continue
            row_underlying = str(row.get("underlying_symbol") or "").upper()
            trading_symbol = str(row.get("trading_symbol") or "").upper()
            if row_underlying != underlying and not trading_symbol.startswith(f"{underlying} FUT"):
                continue
            expiry_raw = row.get("expiry")
            expiry = None
            try:
                if isinstance(expiry_raw, (int, float)):
                    expiry = datetime.fromtimestamp(float(expiry_raw)/1000, IST).date()
                elif expiry_raw:
                    expiry = datetime.fromisoformat(str(expiry_raw)[:10]).date()
            except Exception:
                expiry = None
            if expiry and expiry >= today and row.get("instrument_key"):
                candidates.append((expiry, row))
        if not candidates:
            raise RuntimeError(f"No unexpired MCX {underlying} futures contract found in Upstox instrument master.")
        expiry, row = min(candidates, key=lambda x: x[0])
        _MACRO_INSTRUMENT_CACHE.update({"loaded_at": now, key_field: row["instrument_key"],
            symbol_field: row.get("trading_symbol") or f"{underlying} FUT", expiry_field: expiry.isoformat()})
        return {"instrument_key": _MACRO_INSTRUMENT_CACHE[key_field],
                "trading_symbol": _MACRO_INSTRUMENT_CACHE[symbol_field], "expiry": _MACRO_INSTRUMENT_CACHE[expiry_field]}


def _resolve_mcx_crude_instrument():
    return _resolve_mcx_future_instrument("CRUDEOIL")


def _resolve_mcx_usdinr_instrument():
    return _resolve_mcx_future_instrument("USDINR")

def _extract_market_quote(data, instrument_key):
    if not isinstance(data, dict):
        return None
    item = data.get(instrument_key)
    if item is None:
        for candidate in data.values():
            if isinstance(candidate, dict) and (candidate.get("instrument_token") == instrument_key
                    or candidate.get("instrument_key") == instrument_key):
                item = candidate
                break
    if item is None and len(data) == 1:
        item = next(iter(data.values()))
    return item if isinstance(item, dict) else None

def _quote_payload(market_service, instrument_key):
    q = market_service.up_get("/v2/market-quote/quotes", params={"instrument_key": instrument_key})
    data = q.get("data", q) if isinstance(q, dict) else q
    item = _extract_market_quote(data, instrument_key)
    if item and item.get("last_price") is not None:
        return item
    q = market_service.up_get("/v2/market-quote/ltp", params={"instrument_key": instrument_key})
    data = q.get("data", q) if isinstance(q, dict) else q
    item = _extract_market_quote(data, instrument_key)
    if item and item.get("last_price") is not None:
        return item
    raise RuntimeError("No last price returned by Upstox for this instrument.")

def _normalise_market_quote(item, fallback_previous_close=None):
    """Normalise an Upstox quote and derive change from a known prior close."""
    last = float(item["last_price"])
    ohlc = item.get("ohlc") if isinstance(item.get("ohlc"), dict) else {}
    previous_close = (
        ohlc.get("close")
        or item.get("previous_close")
        or item.get("prev_close")
        or item.get("close_price")
        or item.get("cp")
        or fallback_previous_close
    )
    net = item.get("net_change")
    if net is None and previous_close not in (None, 0, "0"):
        net = last - float(previous_close)
    net = float(net) if net is not None else None
    # Use the actual prior close as the percentage denominator whenever known.
    prev = float(previous_close) if previous_close not in (None, 0, "0") else (last - net if net is not None else None)
    pct = (net / prev * 100) if net is not None and prev not in (None, 0) else None
    return {"last_price": last, "change": net, "change_pct": pct,
            "open": ohlc.get("open"), "high": ohlc.get("high"),
            "low": ohlc.get("low"), "previous_close": prev,
            "timestamp": item.get("timestamp") or item.get("last_trade_time")}


def _db():
    c = sqlite3.connect(DB_PATH, timeout=30)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA busy_timeout=30000")
    return c


# Privacy-conscious website analytics: stores an irreversible IP hash, not raw IP.
def _visitor_tables():
    with _db() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS portal_visitor_events(
            event_id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_type TEXT NOT NULL,
            path TEXT NOT NULL,
            occurred_at TEXT NOT NULL,
            visitor_hash TEXT,
            customer_id INTEGER,
            user_agent TEXT,
            referrer TEXT
        )""")
        c.execute("CREATE INDEX IF NOT EXISTS idx_portal_visitor_events_time ON portal_visitor_events(occurred_at)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_portal_visitor_events_customer ON portal_visitor_events(customer_id)")


def _record_visitor_event(request: Request, event_type: str, customer_id=None):
    try:
        _visitor_tables()
        remote = request.client.host if request.client else "unknown"
        # Salt with a deployment secret when available; never persist the raw address.
        salt = os.getenv("FINANDATA_ANALYTICS_SALT", "finandata-visitor-v1")
        visitor_hash = hashlib.sha256(f"{salt}|{remote}|{request.headers.get('user-agent','')}".encode()).hexdigest()[:24]
        with _db() as c:
            c.execute("""INSERT INTO portal_visitor_events
                (event_type,path,occurred_at,visitor_hash,customer_id,user_agent,referrer)
                VALUES(?,?,?,?,?,?,?)""",
                (event_type, request.url.path[:300], datetime.now(IST).isoformat(), visitor_hash,
                 customer_id, request.headers.get("user-agent", "")[:300], request.headers.get("referer", "")[:500]))
    except Exception:
        # Analytics must never make the website unavailable.
        pass


@app.middleware("http")
async def finandata_visitor_tracking(request: Request, call_next):
    response = await call_next(request)
    path = request.url.path
    if request.method == "GET" and not path.startswith(("/api/", "/static/", "/assets/", "/favicon")):
        customer = None
        try:
            token = request.cookies.get("finandata_customer_session")
            if token:
                customer = _customer_from_token(token)
        except Exception:
            customer = None
        _record_visitor_event(request, "PAGE_VIEW", customer.get("customer_id") if customer else None)
    return response


def _mobile_session_table():
    with _db() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS mobile_sessions(
            token_hash TEXT PRIMARY KEY, username TEXT NOT NULL, created_at TEXT NOT NULL,
            expires_at REAL NOT NULL, revoked INTEGER NOT NULL DEFAULT 0, device_name TEXT)""")
        c.execute("""CREATE TABLE IF NOT EXISTS mobile_push_devices(
            expo_push_token TEXT PRIMARY KEY, username TEXT NOT NULL, device_name TEXT,
            platform TEXT, created_at TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1)""")
        c.execute("""CREATE TABLE IF NOT EXISTS mobile_login_attempts(
            remote_addr TEXT NOT NULL, attempted_at REAL NOT NULL, success INTEGER NOT NULL DEFAULT 0)""")


def _mobile_username_from_token(token: str | None):
    if not token:
        return None
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    try:
        _mobile_session_table()
        with _db() as c:
            row = c.execute("SELECT username,expires_at,revoked FROM mobile_sessions WHERE token_hash=?", (digest,)).fetchone()
        if not row or row["revoked"] or float(row["expires_at"]) <= time.time():
            return None
        return row["username"]
    except Exception:
        return None


def _auth(request: Request,
          credentials: HTTPBasicCredentials | None = Depends(security),
          authorization: str | None = Header(default=None)):
    if not WEB_USERNAME or not WEB_PASSWORD:
        raise HTTPException(status_code=503, detail="Web terminal credentials are not configured. Set FINANDATA_WEB_USERNAME and FINANDATA_WEB_PASSWORD in Render.")
    bearer = authorization.split(" ", 1)[1].strip() if authorization and authorization.lower().startswith("bearer ") else None
    cookie_token = request.cookies.get("finandata_session") if request is not None else None
    token = bearer or cookie_token
    if token:
        username = _mobile_username_from_token(token)
        if username:
            return username
        raise HTTPException(status_code=401, detail="Session expired or revoked. Please sign in again.")
    if credentials is None:
        raise HTTPException(status_code=401, detail="Authentication required")
    ok_user = hmac.compare_digest(credentials.username.encode(), WEB_USERNAME.encode())
    ok_pass = hmac.compare_digest(credentials.password.encode(), WEB_PASSWORD.encode())
    if not (ok_user and ok_pass):
        raise HTTPException(status_code=401, detail="Invalid credentials")
    return credentials.username


def _write_guard(x_findata_request: str | None = Header(default=None)):
    if x_findata_request != "1":
        raise HTTPException(status_code=403, detail="Missing request guard header")


def _kill_switch_on():
    copy_kill = copy_trading._setting(DB_PATH, "copy_kill", "0") == "1"
    risk_lock = risk_engine.setting(DB_PATH, "risk_lock", "0") == "1"
    return copy_kill or risk_lock


def _account_config():
    return [
        {"key": "MASTER", "label": os.getenv("MASTER_UPSTOX_LABEL", "Rakesh — Upstox Master"), "broker": "Upstox", "role": "Master", "configured": bool(copy_trading.MASTER_TOKEN)},
        {"key": "UPSTOX", "label": os.getenv("FOLLOWER_UPSTOX_LABEL", "Yash — Upstox Follower 1"), "broker": "Upstox", "role": "Follower 1", "configured": bool(copy_trading.UPSTOX_FOLLOWER_TOKEN)},
        {"key": "UPSTOX2", "label": os.getenv("FOLLOWER2_UPSTOX_LABEL", "Upstox Follower 2"), "broker": "Upstox", "role": "Follower 2", "configured": bool(copy_trading.UPSTOX_FOLLOWER2_TOKEN)},
        {"key": "ZERODHA", "label": os.getenv("ZERODHA_ACCOUNT_LABEL", "Manisha — Zerodha"), "broker": "Zerodha", "role": "Follower 3", "configured": bool(copy_trading.KITE_API_KEY and copy_trading.KITE_ACCESS_TOKEN)},
    ]


@app.post("/api/mobile/session")
def mobile_session(body: dict, request: Request):
    """Issue a revocable, expiring bearer session for the native mobile client."""
    if not WEB_USERNAME or not WEB_PASSWORD:
        raise HTTPException(status_code=503, detail="Set FINANDATA_WEB_USERNAME and FINANDATA_WEB_PASSWORD in Render first.")
    username = str(body.get("username") or "")
    password = str(body.get("password") or "")
    remote_addr = request.client.host if request.client else "unknown"
    _mobile_session_table()
    with _db() as c:
        c.execute("DELETE FROM mobile_login_attempts WHERE attempted_at < ?", (time.time() - 86400,))
        recent_failures = c.execute("SELECT COUNT(*) FROM mobile_login_attempts WHERE remote_addr=? AND success=0 AND attempted_at>=?",
                                    (remote_addr, time.time() - 900)).fetchone()[0]
    if recent_failures >= 8:
        raise HTTPException(status_code=429, detail="Too many sign-in attempts. Wait 15 minutes before trying again.")
    if not (hmac.compare_digest(username.encode(), WEB_USERNAME.encode())
            and hmac.compare_digest(password.encode(), WEB_PASSWORD.encode())):
        with _db() as c:
            c.execute("INSERT INTO mobile_login_attempts(remote_addr,attempted_at,success) VALUES(?,?,0)",
                      (remote_addr, time.time()))
        raise HTTPException(status_code=401, detail="Invalid username or password.")
    with _db() as c:
        c.execute("DELETE FROM mobile_login_attempts WHERE remote_addr=?", (remote_addr,))
    token = secrets.token_urlsafe(48)
    expires_at = time.time() + 12 * 60 * 60
    now_iso = datetime.now(IST).isoformat()
    device_name = str(body.get("device_name") or "Finandata Mobile")[:100]
    _mobile_session_table()
    with _db() as c:
        c.execute("DELETE FROM mobile_sessions WHERE expires_at < ? OR revoked=1", (time.time() - 86400,))
        c.execute("INSERT INTO mobile_sessions(token_hash,username,created_at,expires_at,device_name) VALUES(?,?,?,?,?)",
                  (hashlib.sha256(token.encode("utf-8")).hexdigest(), username, now_iso, expires_at, device_name))
    return {"access_token": token, "token_type": "Bearer", "expires_in": 43200,
            "expires_at": datetime.fromtimestamp(expires_at, IST).isoformat(), "username": username}


@app.delete("/api/mobile/session")
def mobile_session_revoke(username: str = Depends(_auth), authorization: str | None = Header(default=None)):
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=400, detail="A mobile bearer session is required to sign out.")
    digest = hashlib.sha256(authorization.split(" ", 1)[1].strip().encode("utf-8")).hexdigest()
    _mobile_session_table()
    with _db() as c:
        c.execute("UPDATE mobile_sessions SET revoked=1 WHERE token_hash=? AND username=?", (digest, username))
    return {"ok": True, "message": "Mobile session revoked."}


@app.get("/api/mobile/me")
def mobile_me(username: str = Depends(_auth)):
    return {"username": username, "service": "Finandata Mobile API", "timezone": "Asia/Kolkata"}


@app.post("/api/mobile/push-token")
def mobile_register_push(body: dict, username: str = Depends(_auth)):
    token = str(body.get("expo_push_token") or "").strip()
    if not token.startswith("ExponentPushToken[") and not token.startswith("ExpoPushToken["):
        raise HTTPException(status_code=400, detail="A valid Expo push token is required.")
    _mobile_session_table()
    with _db() as c:
        c.execute("""INSERT INTO mobile_push_devices(expo_push_token,username,device_name,platform,created_at,active)
            VALUES(?,?,?,?,?,1) ON CONFLICT(expo_push_token) DO UPDATE SET username=excluded.username,
            device_name=excluded.device_name,platform=excluded.platform,active=1""",
            (token, username, str(body.get("device_name") or "")[:100], str(body.get("platform") or "")[:20], datetime.now(IST).isoformat()))
    return {"ok": True, "registered": True,
            "note": "Device token registered. Server-side event delivery must be enabled for push alerts to be sent."}


# Browser-only customer portal authentication. This is deliberately separate
# from mobile_sessions / finandata_session and is never accepted by _auth().
# ---------------------------------------------------------------------------
CUSTOMER_COOKIE = "finandata_customer_session"
CUSTOMER_SESSION_SECONDS = 12 * 60 * 60
CUSTOMER_PASSWORD_ITERATIONS = 310_000


def _customer_tables():
    with _db() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS portal_customers(
            customer_id INTEGER PRIMARY KEY AUTOINCREMENT,
            full_name TEXT NOT NULL,
            email TEXT NOT NULL UNIQUE COLLATE NOCASE,
            password_hash TEXT NOT NULL,
            password_salt TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'PENDING'
                CHECK(status IN ('PENDING','APPROVED','REJECTED')),
            created_at TEXT NOT NULL,
            reviewed_at TEXT,
            reviewed_by TEXT
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS portal_customer_sessions(
            token_hash TEXT PRIMARY KEY,
            customer_id INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            expires_at REAL NOT NULL,
            revoked INTEGER NOT NULL DEFAULT 0,
            FOREIGN KEY(customer_id) REFERENCES portal_customers(customer_id)
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS portal_customer_login_attempts(
            remote_addr TEXT NOT NULL,
            attempted_at REAL NOT NULL,
            success INTEGER NOT NULL DEFAULT 0
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS portal_customer_registration_attempts(
            remote_addr TEXT NOT NULL, attempted_at REAL NOT NULL
        )""")
        # Open registration: migrate previously pending signups to active accounts.
        c.execute("UPDATE portal_customers SET status='APPROVED' WHERE status='PENDING'")


def _customer_password_hash(password: str, salt: bytes | None = None):
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, CUSTOMER_PASSWORD_ITERATIONS
    )
    return digest.hex(), salt.hex()


def _customer_password_matches(password: str, salt_hex: str, expected_hex: str):
    try:
        actual, _ = _customer_password_hash(password, bytes.fromhex(salt_hex))
        return hmac.compare_digest(actual, expected_hex)
    except (ValueError, TypeError):
        return False


def _customer_from_token(token: str | None):
    if not token:
        return None
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    try:
        _customer_tables()
        with _db() as c:
            row = c.execute("""SELECT u.customer_id,u.full_name,u.email,u.status
                FROM portal_customer_sessions s
                JOIN portal_customers u ON u.customer_id=s.customer_id
                WHERE s.token_hash=? AND s.revoked=0 AND s.expires_at>?""",
                (digest, time.time())).fetchone()
        if not row or row["status"] != "APPROVED":
            return None
        return dict(row)
    except Exception:
        return None


def _customer_auth(request: Request):
    customer = _customer_from_token(request.cookies.get(CUSTOMER_COOKIE))
    if not customer:
        raise HTTPException(status_code=401, detail="Customer sign-in required.")
    return customer


def _customer_login_limit(request: Request):
    remote_addr = request.client.host if request.client else "unknown"
    now = time.time()
    _customer_tables()
    with _db() as c:
        c.execute("DELETE FROM portal_customer_login_attempts WHERE attempted_at<?", (now - 86400,))
        failures = c.execute("""SELECT COUNT(*) FROM portal_customer_login_attempts
            WHERE remote_addr=? AND success=0 AND attempted_at>=?""",
            (remote_addr, now - 900)).fetchone()[0]
    if failures >= 8:
        raise HTTPException(status_code=429, detail="Too many attempts. Please wait 15 minutes.")
    return remote_addr


def _customer_registration_limit(request: Request):
    remote_addr = request.client.host if request.client else "unknown"
    now = time.time()
    _customer_tables()
    with _db() as c:
        c.execute("DELETE FROM portal_customer_registration_attempts WHERE attempted_at<?", (now - 86400,))
        count = c.execute("SELECT COUNT(*) FROM portal_customer_registration_attempts WHERE remote_addr=? AND attempted_at>=?", (remote_addr, now - 3600)).fetchone()[0]
    if count >= 5:
        raise HTTPException(status_code=429, detail="Too many registration requests. Please try again in an hour.")
    return remote_addr


def _customer_record_registration(remote_addr: str):
    with _db() as c:
        c.execute("INSERT INTO portal_customer_registration_attempts(remote_addr,attempted_at) VALUES(?,?)", (remote_addr, time.time()))


def _customer_record_attempt(remote_addr: str, success: bool):
    with _db() as c:
        c.execute("INSERT INTO portal_customer_login_attempts(remote_addr,attempted_at,success) VALUES(?,?,?)",
                  (remote_addr, time.time(), 1 if success else 0))
        if success:
            c.execute("DELETE FROM portal_customer_login_attempts WHERE remote_addr=?", (remote_addr,))


@app.get("/signup")
def customer_signup_alias():
    return RedirectResponse("/customer/register", status_code=303)


@app.get("/customer/register")
def customer_register_page():
    return FileResponse(STATIC_DIR / "customer_register.html", headers={"Cache-Control": "no-store"})


@app.get("/customer/login")
def customer_login_page():
    return FileResponse(STATIC_DIR / "customer_login.html", headers={"Cache-Control": "no-store"})


@app.get("/customer")
def customer_dashboard_page(request: Request):
    if not _customer_from_token(request.cookies.get(CUSTOMER_COOKIE)):
        return RedirectResponse("/customer/login", status_code=303)
    return FileResponse(STATIC_DIR / "customer.html", headers={"Cache-Control": "no-store"})


@app.post("/api/customer/register")
def customer_register(body: dict, request: Request):
    _customer_tables()
    remote_addr = _customer_registration_limit(request)
    _customer_record_registration(remote_addr)
    full_name = str(body.get("full_name") or "").strip()
    email = str(body.get("email") or "").strip().lower()
    password = str(body.get("password") or "")
    if len(full_name) < 2 or len(full_name) > 100:
        raise HTTPException(status_code=400, detail="Enter your full name.")
    if len(email) > 254 or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        raise HTTPException(status_code=400, detail="Enter a valid email address.")
    if len(password) < 12 or len(password) > 256:
        raise HTTPException(status_code=400, detail="Password must be at least 12 characters.")
    password_hash, salt = _customer_password_hash(password)
    try:
        with _db() as c:
            cur = c.execute("""INSERT INTO portal_customers
                (full_name,email,password_hash,password_salt,status,created_at)
                VALUES(?,?,?,?, 'APPROVED', ?)""",
                (full_name, email, password_hash, salt, datetime.now(IST).isoformat()))
            customer_id = cur.lastrowid
    except sqlite3.IntegrityError:
        # Do not disclose whether an email is already registered.
        raise HTTPException(status_code=409, detail="Registration could not be completed. Contact support if you already registered.")
    _customer_record_attempt(remote_addr, True)
    _record_visitor_event(request, "SIGNUP", customer_id)
    token = secrets.token_urlsafe(48)
    expires_at = time.time() + CUSTOMER_SESSION_SECONDS
    with _db() as c:
        c.execute("INSERT INTO portal_customer_sessions(token_hash,customer_id,created_at,expires_at) VALUES(?,?,?,?)",
            (hashlib.sha256(token.encode()).hexdigest(), customer_id, datetime.now(IST).isoformat(), expires_at))
    response = JSONResponse({"ok": True, "status": "APPROVED", "expires_in": CUSTOMER_SESSION_SECONDS,
                             "message": "Your account is ready. Welcome to FINANDATA."})
    response.set_cookie(CUSTOMER_COOKIE, token, max_age=CUSTOMER_SESSION_SECONDS,
                        httponly=True, secure=True, samesite="strict", path="/")
    return response


@app.post("/api/customer/login")
def customer_login(body: dict, request: Request):
    remote_addr = _customer_login_limit(request)
    email = str(body.get("email") or "").strip().lower()
    password = str(body.get("password") or "")
    _customer_tables()
    with _db() as c:
        row = c.execute("""SELECT customer_id,email,password_hash,password_salt,status
            FROM portal_customers WHERE email=? COLLATE NOCASE""", (email,)).fetchone()
    valid = bool(row and _customer_password_matches(password, row["password_salt"], row["password_hash"]))
    if not valid:
        _customer_record_attempt(remote_addr, False)
        raise HTTPException(status_code=401, detail="Invalid email or password.")
    if row["status"] == "PENDING":
        _customer_record_attempt(remote_addr, False)
        raise HTTPException(status_code=403, detail="Your registration is awaiting administrator approval.")
    if row["status"] != "APPROVED":
        _customer_record_attempt(remote_addr, False)
        raise HTTPException(status_code=403, detail="Your customer account is not approved.")
    _customer_record_attempt(remote_addr, True)
    token = secrets.token_urlsafe(48)
    expires_at = time.time() + CUSTOMER_SESSION_SECONDS
    with _db() as c:
        c.execute("INSERT INTO portal_customer_sessions(token_hash,customer_id,created_at,expires_at) VALUES(?,?,?,?)",
            (hashlib.sha256(token.encode()).hexdigest(), row["customer_id"],
             datetime.now(IST).isoformat(), expires_at))
    _record_visitor_event(request, "LOGIN", row["customer_id"])
    response = JSONResponse({"ok": True, "expires_in": CUSTOMER_SESSION_SECONDS})
    response.set_cookie(CUSTOMER_COOKIE, token, max_age=CUSTOMER_SESSION_SECONDS,
                        httponly=True, secure=True, samesite="strict", path="/")
    return response


@app.post("/api/customer/logout")
def customer_logout(request: Request):
    token = request.cookies.get(CUSTOMER_COOKIE)
    if token:
        digest = hashlib.sha256(token.encode()).hexdigest()
        _customer_tables()
        with _db() as c:
            c.execute("UPDATE portal_customer_sessions SET revoked=1 WHERE token_hash=?", (digest,))
    response = JSONResponse({"ok": True})
    response.delete_cookie(CUSTOMER_COOKIE, path="/", secure=True,
                           httponly=True, samesite="strict")
    return response


@app.get("/api/customer/me")
def customer_me(customer: dict = Depends(_customer_auth)):
    return {"customer": {"full_name": customer["full_name"], "email": customer["email"],
                         "status": customer["status"]}}


@app.get("/admin/customers")
def admin_customer_page(_: str = Depends(_auth)):
    return FileResponse(STATIC_DIR / "admin_customers.html", headers={"Cache-Control": "no-store"})


@app.get("/api/admin/customers")
def admin_customer_list(_: str = Depends(_auth)):
    _customer_tables()
    with _db() as c:
        rows = c.execute("""SELECT customer_id,full_name,email,status,created_at,reviewed_at,reviewed_by
            FROM portal_customers ORDER BY CASE status WHEN 'PENDING' THEN 0 ELSE 1 END, created_at""").fetchall()
    return {"customers": [dict(row) for row in rows]}


@app.get("/admin/analytics")
def admin_analytics_page(_: str = Depends(_auth)):
    return FileResponse(STATIC_DIR / "admin_analytics.html", headers={"Cache-Control": "no-store"})


@app.get("/api/admin/analytics")
def admin_analytics(_: str = Depends(_auth), limit: int = 250):
    _customer_tables(); _visitor_tables()
    limit = max(20, min(int(limit), 1000))
    with _db() as c:
        totals = c.execute("""SELECT
            (SELECT COUNT(*) FROM portal_customers) AS total_customers,
            (SELECT COUNT(*) FROM portal_customers WHERE date(created_at)=date('now','localtime')) AS signups_today,
            (SELECT COUNT(*) FROM portal_visitor_events WHERE event_type='PAGE_VIEW') AS page_views,
            (SELECT COUNT(DISTINCT visitor_hash) FROM portal_visitor_events WHERE event_type='PAGE_VIEW') AS unique_visitors,
            (SELECT COUNT(*) FROM portal_visitor_events WHERE event_type='PAGE_VIEW' AND occurred_at>=?) AS views_24h""",
            ((datetime.now(IST)-timedelta(hours=24)).isoformat(),)).fetchone()
        customers = c.execute("SELECT customer_id,full_name,email,status,created_at FROM portal_customers ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
        events = c.execute("""SELECT e.event_type,e.path,e.occurred_at,e.visitor_hash,e.user_agent,e.referrer,
            c.full_name,c.email FROM portal_visitor_events e LEFT JOIN portal_customers c ON c.customer_id=e.customer_id
            ORDER BY e.event_id DESC LIMIT ?""", (limit,)).fetchall()
        pages = c.execute("""SELECT path,COUNT(*) AS views,COUNT(DISTINCT visitor_hash) AS visitors
            FROM portal_visitor_events WHERE event_type='PAGE_VIEW' GROUP BY path ORDER BY views DESC LIMIT 20""").fetchall()
    return {"summary":dict(totals),"customers":[dict(x) for x in customers],"events":[dict(x) for x in events],"top_pages":[dict(x) for x in pages]}


def _send_customer_approval_email(full_name: str, recipient: str):
    """Send an approval notice using SMTP settings supplied through Render env vars.

    Required:
      FINANDATA_SMTP_HOST, FINANDATA_SMTP_USERNAME, FINANDATA_SMTP_PASSWORD,
      FINANDATA_SMTP_FROM
    Optional:
      FINANDATA_SMTP_PORT (default 587), FINANDATA_SMTP_SECURITY (starttls|ssl|none),
      FINANDATA_PUBLIC_URL (default https://finandata.duckdns.org)
    """
    host = os.getenv("FINANDATA_SMTP_HOST", "").strip()
    username = os.getenv("FINANDATA_SMTP_USERNAME", "").strip()
    password = os.getenv("FINANDATA_SMTP_PASSWORD", "")
    sender = os.getenv("FINANDATA_SMTP_FROM", "").strip() or username
    if not host or not sender:
        return False, "SMTP is not configured. Set FINANDATA_SMTP_HOST and FINANDATA_SMTP_FROM."
    if not recipient or "@" not in recipient:
        return False, "Customer email address is missing or invalid."

    try:
        port = int(os.getenv("FINANDATA_SMTP_PORT", "587"))
        security_mode = os.getenv("FINANDATA_SMTP_SECURITY", "starttls").strip().lower()
        if security_mode not in ("starttls", "ssl", "none"):
            return False, "FINANDATA_SMTP_SECURITY must be starttls, ssl, or none."

        public_url = os.getenv("FINANDATA_PUBLIC_URL", "https://finandata.duckdns.org").rstrip("/")
        login_url = public_url + "/customer/login"
        safe_name = html_escape(full_name or "Customer")
        message = EmailMessage()
        message["Subject"] = "Your FINANDATA customer access is approved"
        message["From"] = sender
        message["To"] = recipient
        message.set_content(
            f"""Hello {full_name or 'Customer'},

Your FINANDATA customer access has been approved.

You can now sign in to your customer workspace:
{login_url}

Use the email address and password you registered with. If you did not request this account, please contact the FINANDATA team.

Regards,
FINANDATA Team
{public_url}
"""
        )
        message.add_alternative(
            f"""<!doctype html>
<html><body style="margin:0;padding:32px;background:#071321;font-family:Arial,sans-serif;color:#eaf0f7">
<table role="presentation" width="100%" cellspacing="0" cellpadding="0"><tr><td align="center">
<table role="presentation" width="600" style="max-width:600px;background:#102238;border:1px solid #30445d;border-radius:14px" cellspacing="0" cellpadding="0">
<tr><td style="padding:30px">
<div style="font-size:24px;font-weight:800;letter-spacing:2px;color:#f4f6f8">FINA<span style="color:#d8b56d">NDATA</span></div>
<p style="margin:28px 0 8px;color:#d8b56d;font-size:11px;letter-spacing:1.5px;font-weight:bold">CUSTOMER ACCESS APPROVED</p>
<h1 style="font-size:25px;margin:0 0 14px;color:#f4f6f8">Welcome, {safe_name}!</h1>
<p style="font-size:15px;line-height:1.7;color:#c2cfdd">Your FINANDATA customer access has been approved. You can now sign in to your customer workspace.</p>
<p style="margin:28px 0"><a href="{html_escape(login_url, quote=True)}" style="display:inline-block;padding:14px 22px;border-radius:8px;background:#d8b56d;color:#101a27;text-decoration:none;font-weight:bold">OPEN CUSTOMER LOGIN</a></p>
<p style="font-size:13px;line-height:1.7;color:#9aadc2">Sign in using the email address and password you registered with. If you did not request this account, please contact the FINANDATA team.</p>
<hr style="border:0;border-top:1px solid #30445d;margin:26px 0">
<p style="font-size:12px;color:#8296ad">FINANDATA · Intelligence · Research · Trading<br><a style="color:#d8b56d" href="{html_escape(public_url, quote=True)}">{html_escape(public_url)}</a></p>
</td></tr></table></td></tr></table></body></html>""",
            subtype="html"
        )

        context = ssl.create_default_context()
        timeout = 12
        if security_mode == "ssl":
            with smtplib.SMTP_SSL(host, port, timeout=timeout, context=context) as smtp:
                if username:
                    smtp.login(username, password)
                smtp.send_message(message)
        else:
            with smtplib.SMTP(host, port, timeout=timeout) as smtp:
                smtp.ehlo()
                if security_mode == "starttls":
                    smtp.starttls(context=context)
                    smtp.ehlo()
                if username:
                    smtp.login(username, password)
                smtp.send_message(message)
        return True, None
    except Exception as exc:
        # Keep the approval valid even if the mail provider is temporarily unavailable.
        return False, f"Approval saved, but the email could not be sent ({type(exc).__name__})."


@app.post("/api/admin/customers/{customer_id}/review", dependencies=[Depends(_write_guard)])
def admin_customer_review(customer_id: int, body: dict, admin: str = Depends(_auth)):
    status = str(body.get("status") or "").upper()
    if status not in ("APPROVED", "REJECTED"):
        raise HTTPException(status_code=400, detail="Status must be APPROVED or REJECTED.")
    _customer_tables()
    customer_email = None
    customer_name = None
    send_approval_email = False
    with _db() as c:
        existing = c.execute(
            "SELECT customer_id,full_name,email,status FROM portal_customers WHERE customer_id=?",
            (customer_id,)
        ).fetchone()
        if not existing:
            raise HTTPException(status_code=404, detail="Customer not found.")
        previous_status = str(existing["status"] or "").upper()
        customer_email = existing["email"]
        customer_name = existing["full_name"]
        send_approval_email = status == "APPROVED" and previous_status != "APPROVED"

        c.execute("""UPDATE portal_customers SET status=?,reviewed_at=?,reviewed_by=?
            WHERE customer_id=?""",
            (status, datetime.now(IST).isoformat(), admin, customer_id))
        if status == "REJECTED":
            c.execute("""UPDATE portal_customer_sessions SET revoked=1
                WHERE customer_id=?""", (customer_id,))

    email_sent = False
    email_error = None
    if send_approval_email:
        email_sent, email_error = _send_customer_approval_email(customer_name, customer_email)

    return {
        "ok": True,
        "customer_id": customer_id,
        "status": status,
        "email_sent": email_sent if send_approval_email else None,
        "email_error": email_error,
        "message": (
            "Customer approved and notification email sent."
            if email_sent else
            "Customer approved. Email notification was not sent; check SMTP configuration."
            if send_approval_email else
            "Customer status updated. No new approval email was sent."
        )
    }


def _customer_market_payload(payload: dict):
    # Explicit allowlist: no broker instrument identifiers or provider error details.
    allowed = ("symbol", "ltp", "interval", "candles", "technicals", "levels", "as_of", "candle_time")
    return {key: payload[key] for key in allowed if key in payload}


@app.get("/api/customer/market")
def customer_market(symbol: str = "NIFTY", interval: int = 5,
                    _: dict = Depends(_customer_auth)):
    payload = market_data(symbol=symbol, interval=interval, _=None)
    return _customer_market_payload(payload)


@app.get("/api/customer/expiries")
def customer_expiries(symbol: str = "NIFTY", _: dict = Depends(_customer_auth)):
    payload = get_expiries(symbol=symbol, _=None)
    return {"symbol": payload["symbol"], "expiries": payload["expiries"], "as_of": payload["as_of"]}


@app.get("/api/customer/news")
def customer_news(limit: int = 50, sort: str = "latest", hours: int = 48,
                  scope: str = "all", _: dict = Depends(_customer_auth)):
    payload = news(limit=limit, sort=sort, hours=hours, scope=scope, _=None)
    safe_items = []
    for item in payload.get("items", []):
        safe_items.append({k: item.get(k) for k in (
            "published", "title", "category", "source", "summary", "sentiment_label",
            "market_impact", "impact_direction", "importance", "impact_reason", "link",
            "age_minutes", "article_status") if k in item})
    return {"items": safe_items, "sort": payload.get("sort"), "scope": payload.get("scope"),
            "hours": payload.get("hours"), "freshness": payload.get("freshness")}




# Customer-only market-data endpoints. These are deliberately read-only and
# return explicit allowlists; they never expose owner account/broker state.
@app.get("/api/customer/ticker")
def customer_ticker(_: dict = Depends(_customer_auth)):
    payload = index_ticker(_=None)
    safe = {"updated_at": payload.get("updated_at"), "quotes": {}}
    for name, item in (payload.get("quotes") or {}).items():
        item = item if isinstance(item, dict) else {}
        # index_ticker() normalises Upstox quotes to change/change_pct, while
        # the customer dashboard reads net_change/percent_change. Map the
        # values explicitly so the public customer API does not drop them.
        net_change = item.get("net_change")
        if net_change is None:
            net_change = item.get("change")
        percent_change = item.get("percent_change")
        if percent_change is None:
            percent_change = item.get("change_pct")
        safe_item = {
            "last_price": item.get("last_price"),
            "net_change": net_change,
            "percent_change": percent_change,
            "previous_close": item.get("previous_close"),
            "volume": item.get("volume"),
            "average_price": item.get("average_price"),
            "oi": item.get("oi"),
            "timestamp": item.get("timestamp"),
            "error": item.get("error"),
        }
        safe["quotes"][name] = {k: v for k, v in safe_item.items() if v is not None}
    return safe


@app.get("/api/customer/chain")
def customer_chain(symbol: str = "NIFTY", expiry: str = "",
                   _: dict = Depends(_customer_auth)):
    symbol = str(symbol or "NIFTY").upper().replace(" ", "")
    if symbol not in ("NIFTY", "BANKNIFTY", "SENSEX"):
        raise HTTPException(status_code=400, detail="Supported symbols: NIFTY, BANKNIFTY and SENSEX.")
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", expiry or ""):
        raise HTTPException(status_code=400, detail="Choose a valid expiry date first.")
    sym, _key, _contracts, rows = option_desk._chain(symbol, expiry)
    spot_values = [float(r.get("underlying_spot_price")) for r in rows if r.get("underlying_spot_price")]
    safe_fields = ("ltp", "last_price", "bid_price", "ask_price", "bid_qty", "ask_qty",
                   "volume", "oi", "open_interest", "iv", "implied_volatility",
                   "delta", "gamma", "theta", "vega", "change", "change_percent")
    # Shared market-data snapshots let the research UI calculate OI change between
    # successive chain loads without reading or exposing any customer broker data.
    with _db() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS customer_option_oi_snapshots (
            symbol TEXT NOT NULL, expiry TEXT NOT NULL, strike REAL NOT NULL,
            option_type TEXT NOT NULL, trading_date TEXT NOT NULL,
            oi REAL NOT NULL, captured_at TEXT NOT NULL,
            PRIMARY KEY(symbol,expiry,strike,option_type,trading_date)
        )""")
    now = datetime.now(IST)
    trading_date = now.date().isoformat()
    data = []
    with _db() as c:
        for row in sorted(rows, key=lambda x: float(x.get("strike_price") or 0)):
            strike = float(row.get("strike_price") or 0)
            item = {"strike": strike}
            for side, opt_type in (("ce", "CE"), ("pe", "PE")):
                raw = option_desk._opt(row, opt_type) or {}
                safe = {k: raw[k] for k in safe_fields if k in raw and isinstance(raw[k], (str, int, float, type(None), bool))}
                current_oi = safe.get("oi", safe.get("open_interest"))
                try:
                    current_oi = float(current_oi) if current_oi is not None else None
                except (TypeError, ValueError):
                    current_oi = None
                if current_oi is not None:
                    previous = c.execute("SELECT oi FROM customer_option_oi_snapshots WHERE symbol=? AND expiry=? AND strike=? AND option_type=? AND trading_date=?",
                                          (sym, expiry, strike, opt_type, trading_date)).fetchone()
                    if previous:
                        delta_oi = current_oi - float(previous[0])
                        safe["oi_change"] = delta_oi
                        safe["oi_change_pct"] = (delta_oi / float(previous[0]) * 100.0) if float(previous[0]) else None
                    else:
                        safe["oi_change"] = None
                        safe["oi_change_pct"] = None
                    c.execute("INSERT INTO customer_option_oi_snapshots(symbol,expiry,strike,option_type,trading_date,oi,captured_at) VALUES(?,?,?,?,?,?,?) "
                              "ON CONFLICT(symbol,expiry,strike,option_type,trading_date) DO UPDATE SET oi=excluded.oi,captured_at=excluded.captured_at",
                              (sym, expiry, strike, opt_type, trading_date, current_oi, now.isoformat()))
                else:
                    safe["oi_change"] = None
                    safe["oi_change_pct"] = None
                item[side] = safe
            data.append(item)
    return {"symbol": sym, "expiry": expiry, "spot": spot_values[0] if spot_values else None,
            "as_of": now.isoformat(), "rows": data}


# Customer Strategy Lab: isolated, research-only option analytics.
# This endpoint uses the shared market-data feed, never owner or customer broker
# positions, and never invokes any broker order API.
CUSTOMER_STRATEGY_IV_TABLE = "customer_strategy_iv_snapshots"
CUSTOMER_STRATEGY_STRUCTURES = {
    "IRON_CONDOR", "SHORT_STRANGLE", "LONG_STRANGLE", "SHORT_STRADDLE", "LONG_STRADDLE",
    "IRON_BUTTERFLY", "CALL_CREDIT_SPREAD", "PUT_CREDIT_SPREAD",
    "CALL_DEBIT_SPREAD", "PUT_DEBIT_SPREAD", "LONG_CALL", "LONG_PUT",
    "SHORT_CALL", "SHORT_PUT", "CALL_BUTTERFLY", "PUT_BUTTERFLY",
}


def _customer_strategy_iv_table():
    with _db() as c:
        c.execute(f"""CREATE TABLE IF NOT EXISTS {CUSTOMER_STRATEGY_IV_TABLE}(
            symbol TEXT NOT NULL, expiry TEXT NOT NULL, strike REAL NOT NULL,
            option_type TEXT NOT NULL, iv REAL NOT NULL, captured_at TEXT NOT NULL,
            trading_date TEXT NOT NULL,
            PRIMARY KEY(symbol,expiry,strike,option_type,trading_date)
        )""")


def _customer_strategy_valid_iv(value):
    try:
        iv = float(value)
        if iv > 3:
            iv /= 100.0
        return iv if 0.01 <= iv <= 5.0 else None
    except (TypeError, ValueError):
        return None


def _customer_strategy_market_open(now):
    # Exchange holiday calendars are not embedded here. This is the regular NSE
    # weekday session window; provider timestamps remain the source of truth.
    return now.weekday() < 5 and (now.hour, now.minute) >= (9, 15) and (now.hour, now.minute) <= (15, 30)


def _customer_strategy_saved_iv(symbol, expiry, strike, side, before_date=None):
    with _db() as c:
        if before_date:
            row = c.execute(f"SELECT iv,trading_date,captured_at FROM {CUSTOMER_STRATEGY_IV_TABLE} WHERE symbol=? AND expiry=? AND option_type=? AND ABS(strike-?)<0.001 AND trading_date<? ORDER BY trading_date DESC LIMIT 1",
                            (symbol, expiry, side, float(strike), before_date)).fetchone()
        else:
            row = c.execute(f"SELECT iv,trading_date,captured_at FROM {CUSTOMER_STRATEGY_IV_TABLE} WHERE symbol=? AND expiry=? AND option_type=? AND ABS(strike-?)<0.001 ORDER BY trading_date DESC LIMIT 1",
                            (symbol, expiry, side, float(strike))).fetchone()
    return dict(row) if row else None


def _customer_strategy_bs_delta(spot, strike, years, iv, side, rate=0.06):
    if years <= 0 or iv <= 0 or spot <= 0 or strike <= 0:
        if side == "CE": return 1.0 if spot > strike else 0.0
        return -1.0 if spot < strike else 0.0
    import math as _m
    root = iv * _m.sqrt(years)
    d1 = (_m.log(spot / strike) + (rate + 0.5 * iv * iv) * years) / root
    cdf = lambda z: 0.5 * (1.0 + _m.erf(z / _m.sqrt(2.0)))
    return cdf(d1) if side == "CE" else cdf(d1) - 1.0


def _customer_strategy_premium(opt, action):
    bid, ask, ltp = (float(opt.get(k) or 0) for k in ("bid", "ask", "ltp"))
    if bid > 0 and ask > 0 and ask >= bid:
        return (bid if action == "SELL" else ask), "bid" if action == "SELL" else "ask"
    if ltp > 0:
        return ltp, "last traded price"
    if bid > 0 and ask > 0:
        return (bid + ask) / 2.0, "bid/ask midpoint"
    raise ValueError(f"No usable last price or bid/ask for {opt.get('strike')} {opt.get('type')}.")


def _customer_strategy_curve(legs, spot, points=161):
    strikes = [float(x["strike"]) for x in legs]
    span = max(float(spot) * 0.18, (max(strikes)-min(strikes))*2.5, 500.0)
    lo, hi = max(0.0, float(spot)-span), float(spot)+span
    curve=[]
    for i in range(points):
        terminal=lo+(hi-lo)*i/(points-1)
        pnl=0.0
        for leg in legs:
            intrinsic=max(terminal-leg["strike"],0.0) if leg["type"]=="CE" else max(leg["strike"]-terminal,0.0)
            pnl += ((intrinsic-leg["price"]) if leg["action"]=="BUY" else (leg["price"]-intrinsic))*leg["quantity"]
        curve.append({"underlying":round(terminal,2),"pnl":round(pnl,2)})
    return curve


def _customer_strategy_breakevens(curve):
    roots=[]
    for a,b in zip(curve,curve[1:]):
        x1,y1=float(a["underlying"]),float(a["pnl"]); x2,y2=float(b["underlying"]),float(b["pnl"])
        if y1 == 0: roots.append(x1)
        elif y1*y2 < 0: roots.append(x1+(0-y1)*(x2-x1)/(y2-y1))
    if curve and float(curve[-1]["pnl"])==0: roots.append(float(curve[-1]["underlying"]))
    out=[]
    for x in roots:
        if not out or abs(x-out[-1])>0.01: out.append(round(x,2))
    return out


def _customer_strategy_time_model(legs, spot, expiry, iv_source_note):
    expiry_date=date.fromisoformat(str(expiry)[:10])
    days_left=max((expiry_date-datetime.now(IST).date()).days,0)
    rate=float(os.getenv("STRATEGY_RISK_FREE_RATE","0.06"))
    # The daily timeline is intentionally daily through expiry, including
    # longer-dated contracts. Guard pathological inputs to bound response size.
    if days_left > 2000:
        raise ValueError("Selected expiry is beyond the 2,000-day research horizon.")
    elapsed=list(range(0,days_left+1))
    # Dense near-spot grid for practical short-dated index-option risk inspection,
    # with wider tail scenarios retained for context.
    shocks=[-8,-6,-4,-3,-2,-1.5,-1,-0.75,-0.5,-0.25,0,0.25,0.5,0.75,1,1.5,2,3,4,6,8]
    heat_days=sorted(set([0,days_left]+[round(i*days_left/12) for i in range(13)]))
    heat=[]
    timeline=[]
    def calc_pnl(terminal, remaining):
        years=max(remaining,0)/365.0
        value=0.0
        for leg in legs:
            theo=_bs_option_value(terminal,leg["strike"],years,leg["iv"],leg["type"],rate)
            value += ((theo-leg["price"]) if leg["action"]=="BUY" else (leg["price"]-theo))*leg["quantity"]
        return round(value,2)
    for elapsed_day in elapsed:
        rem=max(days_left-elapsed_day,0)
        timeline.append({"days_elapsed":elapsed_day,"days_remaining":rem,"pnl":calc_pnl(float(spot),rem)})
    for shock in shocks:
        cells=[]
        terminal=float(spot)*(1+shock/100.0)
        for elapsed_day in heat_days:
            rem=max(days_left-elapsed_day,0)
            cells.append(calc_pnl(terminal,rem))
        heat.append({"spot_move_pct":shock,"values":cells})
    return {"days_left":days_left,"timeline":timeline,"heatmap":{"days_elapsed":heat_days,"spot_moves_pct":shocks,"rows":heat},
            "iv_assumption":iv_source_note,
            "model_note":"Indicative Black–Scholes mark-to-model. Each leg's selected IV is held constant through the horizon; rates are held constant, dividends, volatility skew changes, bid/ask changes, brokerage, taxes, slippage and margin are excluded. It is not a forecast or guaranteed P&L."}


def _customer_strategy_preview(body):
    symbol=str(body.get("symbol") or "NIFTY").upper().strip()
    expiry=str(body.get("expiry") or "")
    structure=str(body.get("structure") or "IRON_CONDOR").upper().strip()
    if symbol not in ("NIFTY","BANKNIFTY"): raise ValueError("Choose NIFTY or BANKNIFTY.")
    if structure not in CUSTOMER_STRATEGY_STRUCTURES: raise ValueError("Unsupported strategy structure.")
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}",expiry): raise ValueError("Choose a valid expiry.")
    raw_lots=body.get("lots") or 1
    try:
        lots=int(raw_lots)
        if float(raw_lots) != lots: raise ValueError
    except (TypeError,ValueError,OverflowError):
        raise ValueError("Lots must be a whole number.")
    if lots < 1: raise ValueError("Lots must be at least 1.")
    dmin=float(body.get("delta_min",0.10)); dmax=float(body.get("delta_max",0.25))
    if not (0.01 <= dmin < dmax <= 0.80): raise ValueError("Delta band must satisfy 0.01 ≤ minimum < maximum ≤ 0.80.")
    width=float(body.get("wing_width") or 100)
    if not 25 <= width <= 5000: raise ValueError("Wing width must be between 25 and 5,000 index points.")
    manual_raw=body.get("manual_strikes") or {}
    if not isinstance(manual_raw,dict): raise ValueError("Manual strikes must be supplied as a strike selection object.")
    manual_strikes={}
    for key in ("call_strike","put_strike","center_strike","call_wing","put_wing","lower_wing","upper_wing"):
        value=manual_raw.get(key)
        if value in (None, "", False): continue
        try: value=float(value)
        except (TypeError,ValueError): raise ValueError(f"Manual {key.replace('_',' ')} must be a valid strike number.")
        if not math.isfinite(value) or value<=0: raise ValueError(f"Manual {key.replace('_',' ')} must be greater than zero.")
        manual_strikes[key]=value
    sym,_key,contracts,rows=option_desk._chain(symbol,expiry)
    spots=[float(r.get("underlying_spot_price")) for r in rows if r.get("underlying_spot_price")]
    if not spots: raise ValueError("Underlying spot is unavailable from the option chain.")
    spot=spots[0]
    now=datetime.now(IST); market_open=_customer_strategy_market_open(now)
    _customer_strategy_iv_table()
    # Persist current session IVs. When the market is closed, do not overwrite
    # the last trading-session cache with a newly fetched after-hours timestamp.
    if market_open:
        with _db() as c:
            for row in rows:
                strike=float(row.get("strike_price") or 0)
                if strike<=0: continue
                for side in ("CE","PE"):
                    opt=option_desk._opt(row,side) or {}
                    iv=_customer_strategy_valid_iv(opt.get("iv"))
                    if iv:
                        c.execute(f"INSERT OR REPLACE INTO {CUSTOMER_STRATEGY_IV_TABLE}(symbol,expiry,strike,option_type,iv,captured_at,trading_date) VALUES(?,?,?,?,?,?,?)",
                                  (symbol,expiry,strike,side,iv,now.isoformat(),now.date().isoformat()))
    rate=float(os.getenv("STRATEGY_RISK_FREE_RATE","0.06"))
    expiry_date=date.fromisoformat(expiry)
    dte=max((expiry_date-now.date()).days,0)
    cache_before=now.date().isoformat() if not market_open else None
    raw_options={"CE":[],"PE":[]}
    for row in rows:
        strike=float(row.get("strike_price") or 0)
        if strike<=0: continue
        for side in ("CE","PE"):
            opt=option_desk._opt(row,side) or {}
            iv=_customer_strategy_valid_iv(opt.get("iv"))
            iv_source="Live option-chain IV" if market_open and iv else ("Broker last available IV snapshot" if iv else None)
            saved=_customer_strategy_saved_iv(symbol,expiry,strike,side,cache_before)
            if not market_open and saved:
                iv=float(saved["iv"]); iv_source=f"Last trading-session cache · {saved['trading_date']}"
            elif not iv and saved:
                iv=float(saved["iv"]); iv_source=f"Saved session IV · {saved['trading_date']}"
            if not iv:
                # For a missing exact strike IV, use the nearest cached same-side
                # contract from this expiry. This is labelled as an approximation.
                with _db() as c:
                    q=c.execute(f"SELECT strike,iv,trading_date FROM {CUSTOMER_STRATEGY_IV_TABLE} WHERE symbol=? AND expiry=? AND option_type=? AND trading_date<? ORDER BY ABS(strike-?),trading_date DESC LIMIT 1",
                                (symbol,expiry,side,now.date().isoformat(),strike)).fetchone()
                if q:
                    iv=float(q["iv"]); iv_source=f"Nearest-strike last-session IV · {q['trading_date']}"
            if not iv:
                continue
            try:
                delta=float(opt.get("delta")) if opt.get("delta") is not None else _customer_strategy_bs_delta(spot,strike,max(dte,0)/365.0,iv,side,rate)
            except (TypeError,ValueError):
                delta=_customer_strategy_bs_delta(spot,strike,max(dte,0)/365.0,iv,side,rate)
            try:
                lot,_meta=option_desk._lot_and_meta(contracts,expiry,strike,side)
            except Exception:
                continue
            try:
                # Quotes are indicative only. When the market is closed, the
                # provider may return its last available LTP/bid/ask snapshot.
                buy_price,buy_src=_customer_strategy_premium(opt,"BUY")
                sell_price,sell_src=_customer_strategy_premium(opt,"SELL")
            except ValueError:
                continue
            volume=float(opt.get("volume") or 0); oi=float(opt.get("oi") or 0)
            bid=float(opt.get("bid") or 0); ask=float(opt.get("ask") or 0); ltp=float(opt.get("ltp") or 0)
            spread_ok=not (bid>0 and ask>0) or ((ask-bid)/max(ask,0.01) <= float(getattr(option_desk,"SPREAD_LIMIT",0.25)))
            liquid=(oi>0 and (volume>0 or not market_open) and spread_ok and (ltp>0 or (bid>0 and ask>0)))
            if not liquid:
                continue
            raw_options[side].append({"strike":strike,"type":side,"iv":iv,"iv_source":iv_source or "Unavailable",
                "delta":delta,"gamma":opt.get("gamma"),"theta":opt.get("theta"),"vega":opt.get("vega"),
                "bid":bid,"ask":ask,"ltp":ltp,
                "buy_price":buy_price,"sell_price":sell_price,"buy_price_source":buy_src,"sell_price_source":sell_src,
                "volume":volume,"oi":oi,"lot_size":int(lot)})
    if not raw_options["CE"] or not raw_options["PE"]:
        raise ValueError("Usable option quotes, liquidity data and IV are not available for both sides. If the market is closed and no last-trading-session IV has been cached yet, run a preview during the next market session first; the saved IV will then support after-hours heat maps.")
    target=(dmin+dmax)/2
    calls=[x for x in raw_options["CE"] if x["strike"]>spot and dmin<=abs(x["delta"])<=dmax]
    puts=[x for x in raw_options["PE"] if x["strike"]<spot and dmin<=abs(x["delta"])<=dmax]
    calls.sort(key=lambda x:abs(abs(x["delta"])-target)); puts.sort(key=lambda x:abs(abs(x["delta"])-target))
    # Use a common strike for ATM structures; customers may override it manually.
    common_strikes=set(x["strike"] for x in raw_options["CE"]) & set(x["strike"] for x in raw_options["PE"])
    if manual_strikes.get("center_strike") is not None:
        atm_strike=manual_strikes["center_strike"]
        if not any(abs(k-atm_strike)<0.001 for k in common_strikes):
            raise ValueError(f"Manual centre strike {atm_strike:g} is not available for both CE and PE in this expiry.")
    else:
        atm_strike=min(common_strikes,key=lambda x:abs(x-spot)) if common_strikes else None
    if atm_strike is not None:
        atm_ce=next(x for x in raw_options["CE"] if abs(x["strike"]-atm_strike)<0.001)
        atm_pe=next(x for x in raw_options["PE"] if abs(x["strike"]-atm_strike)<0.001)
    else:
        atm_ce=min(raw_options["CE"],key=lambda x:abs(x["strike"]-spot))
        atm_pe=min(raw_options["PE"],key=lambda x:abs(x["strike"]-spot))
    legs=[]
    def add(opt,action,role,qty_lots=1):
        if opt["lot_size"]<=0: raise ValueError("Contract lot size unavailable.")
        price=opt["buy_price"] if action=="BUY" else opt["sell_price"]
        price_src=opt["buy_price_source"] if action=="BUY" else opt["sell_price_source"]
        legs.append({"strike":opt["strike"],"type":opt["type"],"action":action,"role":role,
            "price":round(float(price),2),"quantity":opt["lot_size"]*lots*qty_lots,"lot_size":opt["lot_size"],
            "delta":round(float(opt["delta"]),4),"iv":float(opt["iv"]),"iv_source":opt["iv_source"],
            "theta":opt.get("theta"),"vega":opt.get("vega"),"gamma":opt.get("gamma"),"quote_source":price_src,
            "volume":opt["volume"],"oi":opt["oi"]})
    def nearest(side,strike,condition=lambda x:True):
        pool=[x for x in raw_options[side] if condition(x) and ((x["bid"]>0 and x["ask"]>0) or x["ltp"]>0)]
        if not pool: raise ValueError(f"No usable {side} contract available for required strategy leg.")
        return min(pool,key=lambda x:abs(x["strike"]-strike))
    def choose(side,key,default,condition=lambda x:True):
        manual=manual_strikes.get(key)
        if manual is not None:
            pool=[x for x in raw_options[side] if abs(x["strike"]-manual)<0.001]
            if not pool:
                raise ValueError(f"Manual {key.replace('_',' ')} strike {manual:g} is not available with usable quotes and IV for {side} in {expiry}.")
            if not condition(pool[0]):
                raise ValueError(f"Manual {key.replace('_',' ')} strike {manual:g} is on the wrong side of the selected strategy leg.")
            return pool[0]
        if default is None:
            raise ValueError(f"No automatic {side} candidate in the selected delta band {dmin:.2f}–{dmax:.2f}; enter a manual strike or adjust the delta range.")
        return nearest(side,default["strike"] if isinstance(default,dict) else float(default),condition)
    def otm_pair():
        if not calls and manual_strikes.get("call_strike") is None: raise ValueError(f"No liquid OTM call candidates in absolute delta band {dmin:.2f}–{dmax:.2f}; enter a manual call strike or adjust the delta range.")
        if not puts and manual_strikes.get("put_strike") is None: raise ValueError(f"No liquid OTM put candidates in absolute delta band {dmin:.2f}–{dmax:.2f}; enter a manual put strike or adjust the delta range.")
        ce=choose("CE","call_strike",calls[0] if calls else None)
        pe=choose("PE","put_strike",puts[0] if puts else None)
        return ce,pe
    def wings(short_call=None,short_put=None,center=None):
        wc=choose("CE","call_wing",(short_call["strike"]+width) if short_call else None,
                  (lambda x:x["strike"]>short_call["strike"]) if short_call else (lambda x:True)) if short_call else None
        wp=choose("PE","put_wing",(short_put["strike"]-width) if short_put else None,
                  (lambda x:x["strike"]<short_put["strike"]) if short_put else (lambda x:True)) if short_put else None
        return wc,wp
    if structure in ("IRON_CONDOR","SHORT_STRANGLE","LONG_STRANGLE"):
        ce,pe=otm_pair()
        if structure=="IRON_CONDOR":
            wc,wp=wings(ce,pe)
            if len({ce["lot_size"],pe["lot_size"],wc["lot_size"],wp["lot_size"]})!=1: raise ValueError("Selected contracts have inconsistent lot sizes.")
            add(wp,"BUY","Protective put wing"); add(wc,"BUY","Protective call wing"); add(pe,"SELL","Short put"); add(ce,"SELL","Short call")
        else:
            action="SELL" if structure=="SHORT_STRANGLE" else "BUY"
            add(pe,action,"OTM put"); add(ce,action,"OTM call")
    elif structure in ("SHORT_STRADDLE","LONG_STRADDLE"):
        if atm_strike is None: raise ValueError("Common ATM call/put strike is unavailable.")
        action="SELL" if structure=="SHORT_STRADDLE" else "BUY"
        add(atm_pe,action,"ATM put"); add(atm_ce,action,"ATM call")
    elif structure=="IRON_BUTTERFLY":
        if atm_strike is None: raise ValueError("Common ATM call/put strike is unavailable.")
        wc=choose("CE","call_wing",atm_strike+width,lambda x:x["strike"]>atm_strike)
        wp=choose("PE","put_wing",atm_strike-width,lambda x:x["strike"]<atm_strike)
        if len({atm_ce["lot_size"],atm_pe["lot_size"],wc["lot_size"],wp["lot_size"]})!=1: raise ValueError("Selected contracts have inconsistent lot sizes.")
        add(wp,"BUY","Protective put wing"); add(wc,"BUY","Protective call wing"); add(atm_pe,"SELL","ATM short put"); add(atm_ce,"SELL","ATM short call")
    elif structure in ("CALL_CREDIT_SPREAD","PUT_CREDIT_SPREAD","CALL_DEBIT_SPREAD","PUT_DEBIT_SPREAD"):
        side="CE" if structure.startswith("CALL") else "PE"
        credit=structure.endswith("CREDIT_SPREAD")
        if credit:
            pool=calls if side=="CE" else puts
            key="call_strike" if side=="CE" else "put_strike"
            if not pool and manual_strikes.get(key) is None: raise ValueError(f"No liquid {side} short option candidate in the selected delta band; enter a manual strike or adjust the delta range.")
            short=choose(side,key,pool[0] if pool else None)
            wing_key="call_wing" if side=="CE" else "put_wing"
            wing=choose(side,wing_key,short["strike"]+(width if side=="CE" else -width),lambda x:x["strike"]>short["strike"] if side=="CE" else x["strike"]<short["strike"])
            add(wing,"BUY","Protective long wing"); add(short,"SELL","Short option")
        else:
            key="call_strike" if side=="CE" else "put_strike"
            long=choose(side,key,atm_ce if side=="CE" else atm_pe)
            wing_key="call_wing" if side=="CE" else "put_wing"
            wing=choose(side,wing_key,long["strike"]+(width if side=="CE" else -width),lambda x:x["strike"]>long["strike"] if side=="CE" else x["strike"]<long["strike"])
            add(long,"BUY","Long option"); add(wing,"SELL","Short option")
        if len({x["lot_size"] for x in legs})!=1: raise ValueError("Selected contracts have inconsistent lot sizes.")
    elif structure in ("LONG_CALL","LONG_PUT","SHORT_CALL","SHORT_PUT"):
        side="CE" if structure.endswith("CALL") else "PE"
        pool=calls if side=="CE" else puts
        key="call_strike" if side=="CE" else "put_strike"
        if not pool and manual_strikes.get(key) is None: raise ValueError(f"No OTM {side} candidate in the selected delta band; enter a manual strike or adjust the delta range.")
        selected=choose(side,key,pool[0] if pool else None)
        action="BUY" if structure.startswith("LONG") else "SELL"
        add(selected,action,"Selected single-leg option")
    elif structure in ("CALL_BUTTERFLY","PUT_BUTTERFLY"):
        side="CE" if structure.startswith("CALL") else "PE"
        mid=atm_ce if side=="CE" else atm_pe
        lower=choose(side,"lower_wing",mid["strike"]-width,lambda x:x["strike"]<mid["strike"])
        upper=choose(side,"upper_wing",mid["strike"]+width,lambda x:x["strike"]>mid["strike"])
        if len({lower["lot_size"],mid["lot_size"],upper["lot_size"]})!=1: raise ValueError("Selected contracts have inconsistent lot sizes.")
        add(lower,"BUY","Lower protective wing"); add(mid,"SELL","Short middle strike",2); add(upper,"BUY","Upper protective wing")
    if not legs: raise ValueError("No strategy legs could be constructed.")
    lot_sizes={x["lot_size"] for x in legs}
    if len(lot_sizes)!=1: raise ValueError("Strategy legs have inconsistent contract lot sizes.")
    lot_size=next(iter(lot_sizes))
    net_credit_points=sum((x["price"] if x["action"]=="SELL" else -x["price"])*(x["quantity"]/lot_size/lots) for x in legs)
    total_qty=lot_size*lots
    curve=_customer_strategy_curve(legs,spot)
    roots=_customer_strategy_breakevens(curve)
    # Analytic risk labels for the structures supported above.
    debit=max(-net_credit_points*total_qty,0.0); credit=max(net_credit_points*total_qty,0.0)
    widths=[abs(a["strike"]-b["strike"]) for a,b in zip(sorted(legs,key=lambda x:x["strike"]),sorted(legs,key=lambda x:x["strike"])[1:])]
    if structure in ("IRON_CONDOR","IRON_BUTTERFLY"):
        if net_credit_points <= 0: raise ValueError("Selected iron strategy does not produce a positive net credit at the current snapshot.")
        call_short=next((x for x in legs if x["type"]=="CE" and x["action"]=="SELL"),None)
        call_long=next((x for x in legs if x["type"]=="CE" and x["action"]=="BUY"),None)
        put_short=next((x for x in legs if x["type"]=="PE" and x["action"]=="SELL"),None)
        put_long=next((x for x in legs if x["type"]=="PE" and x["action"]=="BUY"),None)
        wing_risk=max(abs(call_long["strike"]-call_short["strike"]),abs(put_short["strike"]-put_long["strike"]))
        max_profit=credit; max_loss=max(0.0,wing_risk-net_credit_points)*total_qty
    elif structure.endswith("CREDIT_SPREAD"):
        if net_credit_points <= 0: raise ValueError("Selected credit spread does not produce a positive net credit at the current snapshot.")
        spread_width=abs(legs[0]["strike"]-legs[1]["strike"])
        max_profit=credit; max_loss=max(0.0,spread_width-net_credit_points)*total_qty
    elif structure.endswith("DEBIT_SPREAD"):
        spread_width=abs(legs[0]["strike"]-legs[1]["strike"])
        max_loss=debit; max_profit=max(0.0,spread_width*total_qty-debit)
    elif structure in ("CALL_BUTTERFLY","PUT_BUTTERFLY"):
        middle=next(x for x in legs if x["action"]=="SELL")
        wings_selected=[x for x in legs if x["action"]=="BUY"]
        butterfly_width=min(abs(x["strike"]-middle["strike"]) for x in wings_selected)
        max_loss=debit; max_profit=max(0.0,(butterfly_width+net_credit_points)*total_qty)
    elif structure in ("LONG_CALL","LONG_STRADDLE","LONG_STRANGLE"):
        max_loss=debit; max_profit=None
    elif structure=="LONG_PUT":
        max_loss=debit; max_profit=max(0.0,(legs[0]["strike"]-debit/max(total_qty,1))*total_qty)
    elif structure in ("SHORT_CALL","SHORT_PUT","SHORT_STRADDLE","SHORT_STRANGLE"):
        max_profit=credit; max_loss=None if structure in ("SHORT_CALL","SHORT_STRADDLE","SHORT_STRANGLE") else max(0.0,(legs[0]["strike"]-net_credit_points)*total_qty)
    else:
        max_profit=round(max(x["pnl"] for x in curve),2); max_loss=abs(min(x["pnl"] for x in curve))
    # Use each selected leg's exact or last-session IV in the time model.
    sources=sorted(set(x["iv_source"] for x in legs))
    iv_note="; ".join(sources)
    time_model=_customer_strategy_time_model(legs,spot,expiry,iv_note)
    return {"symbol":symbol,"expiry":expiry,"structure":structure,"spot":round(spot,2),"lots":lots,"lot_size":lot_size,
        "dte":dte,"legs":legs,"net_credit_points":round(net_credit_points,4),"net_premium_cashflow":round(net_credit_points*total_qty,2),
        "max_profit":None if max_profit is None else round(max_profit,2),"max_loss":None if max_loss is None else round(max_loss,2),
        "breakevens":roots,"expiry_payoff":curve,"time_model":time_model,
        "net_delta":round(sum((x["delta"] if x["action"]=="BUY" else -x["delta"])*x["quantity"] for x in legs),4),
        "net_theta":round(sum((float(x.get("theta") or 0)*(1 if x["action"]=="BUY" else -1))*x["quantity"] for x in legs),4),
        "net_vega":round(sum((float(x.get("vega") or 0)*(1 if x["action"]=="BUY" else -1))*x["quantity"] for x in legs),4),
        "market_status":"OPEN SESSION WINDOW" if market_open else "MARKET CLOSED / LAST AVAILABLE SNAPSHOT",
        "as_of":now.isoformat(),"liquidity_screen":"Open session: positive OI and volume with spread filter. Closed session: latest available OI and quote snapshots with spread filter.",
        "iv_sources":sources,"manual_strikes":manual_strikes,"preview_only":True,"order_execution":False,
        "note":"Research-only scenario. No target accounts are selected, no customer broker positions are read, and no order API is called."}


@app.post("/api/customer/strategy/preview")
def customer_strategy_preview(body: dict, customer: dict = Depends(_customer_auth)):
    """Customer-authenticated, read-only multi-leg quantitative strategy preview."""
    try:
        return _customer_strategy_preview(body)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)[:300])


@app.get("/api/customer/global-indices")
def customer_global_indices(_: dict = Depends(_customer_auth)):
    payload = global_indices(_=None)
    safe_rows = []
    for item in payload.get("indices", []):
        safe_rows.append({k: item.get(k) for k in (
            "name", "country", "segment", "last_price", "net_change", "percent_change",
            "latency", "status", "source", "start_time", "end_time") if k in item})
    indicators = {}
    for name, item in (payload.get("indicators") or {}).items():
        indicators[name] = {k: item.get(k) for k in (
            "name", "last_price", "net_change", "percent_change", "latency", "status", "source") if k in item}
    return {"updated_at": payload.get("updated_at"), "indices": safe_rows,
            "indicators": indicators, "quoted_count": payload.get("quoted_count"),
            "instrument_count": payload.get("instrument_count")}



@app.get("/api/customer/market-overview")
def customer_market_overview(_: dict = Depends(_customer_auth)):
    """Customer-safe public market snapshot; contains no administrator or other-customer data."""
    def safe_quote(item, extra=()):
        if not isinstance(item, dict):
            return None
        fields = ("last_price", "change", "change_pct", "timestamp", "as_of", "source",
                  "feed_latency", "frequency", "error", "note", "expiry", "trading_symbol") + tuple(extra)
        return {k: item.get(k) for k in fields if item.get(k) is not None}

    try:
        indices_payload = global_indices(_=None)
    except Exception as exc:
        indices_payload = {"indices": [], "indicators": {}, "error": f"{type(exc).__name__}: {str(exc)[:160]}"}
    try:
        macro_payload = macro_quotes(_=None)
    except Exception as exc:
        macro_payload = {"gift_nifty": {"error": f"{type(exc).__name__}: {str(exc)[:160]}"},
                         "crude_oil": None, "usd_inr": None}
    try:
        global_macro_payload = global_macro_quotes(_=None)
    except Exception as exc:
        global_macro_payload = {"us10y": {"error": f"{type(exc).__name__}: {str(exc)[:160]}"}}

    safe_indices = []
    for item in indices_payload.get("indices", []):
        safe_indices.append({k: item.get(k) for k in (
            "name", "country", "segment", "last_price", "change", "change_pct",
            "timestamp", "source", "latency", "status") if item.get(k) is not None})
    # Prefer the Upstox USDINR futures quote when it is valid. If that feed
    # is missing/unavailable, use the read-only Yahoo Finance USD/INR spot
    # snapshot already fetched by global_macro_quotes(). The source and
    # provider delay/frequency remain visible to the customer.
    upstox_usdinr = macro_payload.get("usd_inr")
    yahoo_usdinr = global_macro_payload.get("usd_inr")
    selected_usdinr = upstox_usdinr if isinstance(upstox_usdinr, dict) and upstox_usdinr.get("last_price") is not None else yahoo_usdinr

    return {
        "updated_at": datetime.now(IST).isoformat(),
        "gift_nifty": safe_quote(macro_payload.get("gift_nifty")),
        "crude_oil": safe_quote(macro_payload.get("crude_oil")),
        "usd_inr": safe_quote(selected_usdinr),
        "us10y": safe_quote(global_macro_payload.get("us10y")),
        "indices": safe_indices,
        "index_error": indices_payload.get("error"),
    }



# ---------------------------------------------------------------------------
# Customer workspace: isolated broker read-only connections + paper ledger.
# Credentials are encrypted at rest and are scoped to the authenticated customer.
# This module intentionally contains no broker order/write API calls.
# ---------------------------------------------------------------------------

def _customer_broker_tables():
    _customer_tables()
    with _db() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS portal_customer_brokers(
            customer_id INTEGER NOT NULL,
            broker TEXT NOT NULL CHECK(broker IN ('UPSTOX','ZERODHA')),
            credentials_ciphertext TEXT NOT NULL,
            account_label TEXT,
            connected_at TEXT NOT NULL,
            last_validated_at TEXT,
            last_error TEXT,
            active INTEGER NOT NULL DEFAULT 1,
            PRIMARY KEY(customer_id,broker),
            FOREIGN KEY(customer_id) REFERENCES portal_customers(customer_id)
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS portal_customer_paper_positions(
            position_id INTEGER PRIMARY KEY AUTOINCREMENT,
            customer_id INTEGER NOT NULL,
            symbol TEXT NOT NULL,
            exchange TEXT NOT NULL DEFAULT 'NFO',
            instrument_type TEXT NOT NULL DEFAULT 'OPTION',
            side TEXT NOT NULL CHECK(side IN ('LONG','SHORT')),
            quantity REAL NOT NULL,
            entry_price REAL NOT NULL,
            mark_price REAL NOT NULL,
            expiry TEXT,
            status TEXT NOT NULL DEFAULT 'OPEN' CHECK(status IN ('OPEN','CLOSED')),
            realised_pnl REAL,
            created_at TEXT NOT NULL,
            updated_at TEXT,
            FOREIGN KEY(customer_id) REFERENCES portal_customers(customer_id)
        )""")
        # Backward-compatible migration for databases created by earlier releases.
        paper_cols = {row[1] for row in c.execute("PRAGMA table_info(portal_customer_paper_positions)").fetchall()}
        if "updated_at" not in paper_cols:
            c.execute("ALTER TABLE portal_customer_paper_positions ADD COLUMN updated_at TEXT")
        if "realised_pnl" not in paper_cols:
            c.execute("ALTER TABLE portal_customer_paper_positions ADD COLUMN realised_pnl REAL")
        c.execute("""CREATE TABLE IF NOT EXISTS portal_customer_paper_orders(
            paper_order_id TEXT PRIMARY KEY,
            customer_id INTEGER NOT NULL,
            account_key TEXT NOT NULL,
            account_label TEXT NOT NULL,
            symbol TEXT NOT NULL,
            expiry TEXT NOT NULL,
            strike REAL NOT NULL,
            option_type TEXT NOT NULL CHECK(option_type IN ('CE','PE')),
            action TEXT NOT NULL CHECK(action IN ('BUY','SELL')),
            lots INTEGER NOT NULL,
            order_type TEXT NOT NULL CHECK(order_type IN ('LIMIT','MARKET')),
            limit_price REAL NOT NULL,
            quote_ltp REAL,
            status TEXT NOT NULL DEFAULT 'PAPER_ACCEPTED_NOT_FILLED',
            created_at TEXT NOT NULL,
            FOREIGN KEY(customer_id) REFERENCES portal_customers(customer_id)
        )""")


def _customer_fernet():
    key = os.getenv('CUSTOMER_BROKER_ENCRYPTION_KEY', '').strip()
    if not key:
        raise HTTPException(status_code=503, detail='Broker connections are not configured yet. Please contact support.')
    try:
        from cryptography.fernet import Fernet
        return Fernet(key.encode('ascii'))
    except Exception:
        raise HTTPException(status_code=503, detail='Broker credential encryption is unavailable. Please contact support.')


def _customer_encrypt_credentials(data: dict) -> str:
    return _customer_fernet().encrypt(json.dumps(data, separators=(',', ':')).encode()).decode()


def _customer_decrypt_credentials(ciphertext: str) -> dict:
    try:
        return json.loads(_customer_fernet().decrypt(ciphertext.encode()).decode())
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=503, detail='Saved broker credentials cannot be decrypted. Contact support.')


def _customer_broker_http(broker: str, credentials: dict, path: str) -> dict:
    # Strict GET-only allowlist. Never accept a URL or method from the browser.
    allowed = {
        'UPSTOX': {'/v2/user/profile', '/v2/portfolio/short-term-positions', '/v2/portfolio/long-term-holdings'},
        'ZERODHA': {'/user/profile', '/portfolio/positions', '/portfolio/holdings'},
    }
    if path not in allowed.get(broker, set()):
        raise HTTPException(status_code=403, detail='This broker operation is not available in customer mode.')
    if broker == 'UPSTOX':
        token = credentials.get('analytics_token', '')
        host = 'https://api.upstox.com'
        headers = {'Authorization': f'Bearer {token}', 'Accept': 'application/json', 'Api-Version': '2.0'}
    else:
        api_key, token = credentials.get('api_key', ''), credentials.get('access_token', '')
        host = 'https://api.kite.trade'
        headers = {'Authorization': f'token {api_key}:{token}', 'X-Kite-Version': '3', 'Accept': 'application/json'}
    if not token:
        raise HTTPException(status_code=400, detail='Broker credentials are incomplete.')
    req = urllib.request.Request(host + path, headers=headers, method='GET')
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            payload = json.loads(resp.read().decode('utf-8'))
        if broker == 'UPSTOX' and payload.get('status') not in (None, 'success'):
            raise HTTPException(status_code=502, detail='Broker did not return a successful response.')
        return payload.get('data', payload)
    except HTTPError as exc:
        # Do not forward raw provider response or credentials to the browser/log.
        if exc.code in (401, 403):
            raise HTTPException(status_code=401, detail='Broker token is invalid or expired. Update it in Profile.')
        raise HTTPException(status_code=502, detail=f'Broker service returned HTTP {exc.code}. Try again later.')
    except (URLError, TimeoutError, ValueError):
        raise HTTPException(status_code=502, detail='Unable to retrieve broker data. Check the connection and try again.')


def _customer_broker_row(customer_id: int, broker: str):
    _customer_broker_tables()
    with _db() as c:
        return c.execute('SELECT * FROM portal_customer_brokers WHERE customer_id=? AND broker=? AND active=1',
                         (customer_id, broker)).fetchone()


@app.get('/api/customer/profile')
def customer_profile(customer: dict = Depends(_customer_auth)):
    _customer_broker_tables()
    with _db() as c:
        rows = c.execute('SELECT broker,account_label,connected_at,last_validated_at,last_error,active FROM portal_customer_brokers WHERE customer_id=?',
                         (customer['customer_id'],)).fetchall()
    brokers = {r['broker']: {'connected': bool(r['active']), 'account_label': r['account_label'],
                              'connected_at': r['connected_at'], 'last_validated_at': r['last_validated_at'],
                              'last_error': r['last_error']} for r in rows}
    return {'customer': {'full_name': customer['full_name'], 'email': customer['email']}, 'brokers': brokers,
            'zerodha_token_note': 'Kite access tokens normally expire daily; update after broker login.'}


@app.put('/api/customer/broker/{broker}')
def customer_save_broker(broker: str, body: dict, customer: dict = Depends(_customer_auth)):
    broker = broker.upper()
    if broker not in ('UPSTOX','ZERODHA'):
        raise HTTPException(status_code=404, detail='Supported brokers: Upstox and Zerodha.')
    if broker == 'UPSTOX':
        creds = {'analytics_token': str(body.get('analytics_token') or '').strip()}
        if len(creds['analytics_token']) < 20:
            raise HTTPException(status_code=400, detail='Enter your Upstox Analytics Token.')
        profile = _customer_broker_http(broker, creds, '/v2/user/profile')
        label = str(profile.get('user_name') or profile.get('user_id') or 'Upstox account')[:100]
    else:
        creds = {'api_key': str(body.get('api_key') or '').strip(),
                 'access_token': str(body.get('access_token') or '').strip()}
        if not creds['api_key'] or len(creds['access_token']) < 20:
            raise HTTPException(status_code=400, detail='Enter your Zerodha API Key and current Access Token.')
        profile = _customer_broker_http(broker, creds, '/user/profile')
        label = str(profile.get('user_name') or profile.get('user_id') or 'Zerodha account')[:100]
    now = datetime.now(IST).isoformat()
    encrypted = _customer_encrypt_credentials(creds)
    _customer_broker_tables()
    with _db() as c:
        c.execute("""INSERT INTO portal_customer_brokers(customer_id,broker,credentials_ciphertext,account_label,connected_at,last_validated_at,last_error,active)
                     VALUES(?,?,?,?,?,?,NULL,1)
                     ON CONFLICT(customer_id,broker) DO UPDATE SET credentials_ciphertext=excluded.credentials_ciphertext,
                     account_label=excluded.account_label,connected_at=excluded.connected_at,last_validated_at=excluded.last_validated_at,
                     last_error=NULL,active=1""",
                  (customer['customer_id'], broker, encrypted, label, now, now))
    return {'ok': True, 'broker': broker, 'account_label': label, 'connected': True,
            'message': 'Broker connection validated and saved securely.'}


@app.delete('/api/customer/broker/{broker}')
def customer_disconnect_broker(broker: str, customer: dict = Depends(_customer_auth)):
    broker = broker.upper()
    if broker not in ('UPSTOX','ZERODHA'):
        raise HTTPException(status_code=404, detail='Supported brokers: Upstox and Zerodha.')
    _customer_broker_tables()
    with _db() as c:
        c.execute('DELETE FROM portal_customer_brokers WHERE customer_id=? AND broker=?',
                  (customer['customer_id'], broker))
    return {'ok': True, 'broker': broker, 'connected': False}


@app.get('/api/customer/broker-positions')
def customer_broker_positions(customer: dict = Depends(_customer_auth)):
    result = {'brokers': [], 'updated_at': datetime.now(IST).isoformat()}
    for broker in ('UPSTOX','ZERODHA'):
        row = _customer_broker_row(customer['customer_id'], broker)
        if not row:
            result['brokers'].append({'broker': broker, 'status': 'NOT_CONNECTED', 'positions': []})
            continue
        creds = _customer_decrypt_credentials(row['credentials_ciphertext'])
        try:
            raw = _customer_broker_http(broker, creds,
                '/v2/portfolio/short-term-positions' if broker == 'UPSTOX' else '/portfolio/positions')
            if broker == 'UPSTOX':
                positions = raw if isinstance(raw, list) else []
                items = [{'symbol': p.get('trading_symbol'), 'exchange': p.get('exchange'),
                          'quantity': p.get('quantity'), 'average_price': p.get('average_price'),
                          'ltp': p.get('last_price'), 'unrealised': p.get('unrealised'),
                          'realised': p.get('realised'), 'pnl': p.get('pnl'), 'product': p.get('product')}
                         for p in positions]
            else:
                net = raw.get('net', []) if isinstance(raw, dict) else []
                items = [{'symbol': p.get('tradingsymbol'), 'exchange': p.get('exchange'),
                          'quantity': p.get('quantity'), 'average_price': p.get('average_price'),
                          'ltp': p.get('last_price'), 'unrealised': p.get('unrealised'),
                          'realised': p.get('realised'), 'pnl': p.get('pnl'), 'product': p.get('product')}
                         for p in net]
            result['brokers'].append({'broker': broker, 'status': 'OK', 'account_label': row['account_label'], 'positions': items})
            with _db() as c:
                c.execute('UPDATE portal_customer_brokers SET last_validated_at=?,last_error=NULL WHERE customer_id=? AND broker=?',
                          (datetime.now(IST).isoformat(), customer['customer_id'], broker))
        except HTTPException as exc:
            result['brokers'].append({'broker': broker, 'status': 'ERROR', 'positions': [], 'error': exc.detail})
            with _db() as c:
                c.execute('UPDATE portal_customer_brokers SET last_error=? WHERE customer_id=? AND broker=?',
                          (str(exc.detail)[:200], customer['customer_id'], broker))
    return result


@app.get('/api/customer/paper-positions')
def customer_paper_positions(customer: dict = Depends(_customer_auth)):
    _customer_broker_tables()
    with _db() as c:
        rows = c.execute('SELECT * FROM portal_customer_paper_positions WHERE customer_id=? ORDER BY status,created_at DESC',
                         (customer['customer_id'],)).fetchall()
    items=[]
    for r in rows:
        d=dict(r)
        d['unrealised_pnl'] = ((float(d['mark_price'])-float(d['entry_price'])) * float(d['quantity']) * (1 if d['side']=='LONG' else -1)) if d['status']=='OPEN' else 0.0
        items.append(d)
    return {'positions': items}


@app.post('/api/customer/paper-positions')
def customer_add_paper_position(body: dict, customer: dict = Depends(_customer_auth)):
    symbol=str(body.get('symbol') or '').strip().upper()
    side=str(body.get('side') or 'LONG').upper()
    try:
        qty=float(body.get('quantity')); entry=float(body.get('entry_price')); mark=float(body.get('mark_price', entry))
    except (TypeError,ValueError):
        raise HTTPException(status_code=400, detail='Enter valid quantity and prices.')
    if not symbol or len(symbol)>80 or side not in ('LONG','SHORT') or qty<=0 or entry<=0 or mark<0 or qty>10000000:
        raise HTTPException(status_code=400, detail='Check symbol, side, quantity and prices.')
    now=datetime.now(IST).isoformat(); _customer_broker_tables()
    with _db() as c:
        cur=c.execute("""INSERT INTO portal_customer_paper_positions(customer_id,symbol,exchange,instrument_type,side,quantity,entry_price,mark_price,expiry,status,created_at,updated_at)
                         VALUES(?,?,?,?,?,?,?,?,?,'OPEN',?,?)""",
                      (customer['customer_id'],symbol,str(body.get('exchange') or 'NFO')[:10],str(body.get('instrument_type') or 'OPTION')[:20],side,qty,entry,mark,str(body.get('expiry') or '')[:20],now,now))
        pid=cur.lastrowid
    return {'ok':True,'position_id':pid}


@app.put('/api/customer/paper-positions/{position_id}/mark')
def customer_mark_paper_position(position_id: int, body: dict, customer: dict = Depends(_customer_auth)):
    try: mark=float(body.get('mark_price'))
    except (TypeError,ValueError): raise HTTPException(status_code=400,detail='Enter a valid mark price.')
    if mark<0: raise HTTPException(status_code=400,detail='Mark price cannot be negative.')
    _customer_broker_tables()
    with _db() as c:
        cur=c.execute("UPDATE portal_customer_paper_positions SET mark_price=?,updated_at=? WHERE position_id=? AND customer_id=? AND status='OPEN'",
                      (mark,datetime.now(IST).isoformat(),position_id,customer['customer_id']))
        if cur.rowcount!=1: raise HTTPException(status_code=404,detail='Open paper position not found.')
    return {'ok':True}


@app.post('/api/customer/paper-positions/{position_id}/close')
def customer_close_paper_position(position_id: int, body: dict, customer: dict = Depends(_customer_auth)):
    try: close=float(body.get('close_price'))
    except (TypeError,ValueError): raise HTTPException(status_code=400,detail='Enter a valid close price.')
    if close<0: raise HTTPException(status_code=400,detail='Close price cannot be negative.')
    _customer_broker_tables()
    with _db() as c:
        row=c.execute("SELECT * FROM portal_customer_paper_positions WHERE position_id=? AND customer_id=? AND status='OPEN'",
                      (position_id,customer['customer_id'])).fetchone()
        if not row: raise HTTPException(status_code=404,detail='Open paper position not found.')
        pnl=(close-float(row['entry_price']))*float(row['quantity'])*(1 if row['side']=='LONG' else -1)
        c.execute("UPDATE portal_customer_paper_positions SET status='CLOSED',mark_price=?,realised_pnl=?,updated_at=? WHERE position_id=? AND customer_id=?",
                  (close,pnl,datetime.now(IST).isoformat(),position_id,customer['customer_id']))
    return {'ok':True,'realised_pnl':pnl}


@app.post('/api/customer/order-preview')
def customer_order_preview(body: dict, customer: dict = Depends(_customer_auth)):
    # A display-only calculator. It does not call any broker or order endpoint.
    try:
        qty=float(body.get('quantity')); price=float(body.get('limit_price'))
    except (TypeError,ValueError): raise HTTPException(status_code=400,detail='Enter a valid quantity and limit price.')
    side=str(body.get('side') or 'BUY').upper()
    if side not in ('BUY','SELL') or qty<=0 or price<=0 or qty>10000000:
        raise HTTPException(status_code=400,detail='Check order side, quantity and price.')
    return {'preview_only':True,'symbol':str(body.get('symbol') or '')[:80], 'side':side,
            'quantity':qty,'limit_price':price,'estimated_value':qty*price,
            'message':'Preview only. No broker request was sent. Customer order execution is disabled.'}


@app.get('/api/customer/paper-orders')
def customer_paper_orders(customer: dict = Depends(_customer_auth)):
    _customer_broker_tables()
    with _db() as c:
        rows=c.execute("""SELECT paper_order_id,account_key,account_label,symbol,expiry,strike,option_type,
            action,lots,order_type,limit_price,quote_ltp,status,created_at
            FROM portal_customer_paper_orders WHERE customer_id=? ORDER BY created_at DESC LIMIT 100""",
            (customer['customer_id'],)).fetchall()
    return {'orders':[dict(r) for r in rows], 'updated_at':datetime.now(IST).isoformat(),
            'note':'Customer-scoped paper ledger. PAPER_ACCEPTED_NOT_FILLED is a simulation record, not an exchange fill.'}


@app.post('/api/customer/paper-orders')
def customer_create_paper_order(body: dict, customer: dict = Depends(_customer_auth)):
    # Deliberately paper-only: this endpoint never imports, invokes, or calls a broker order API.
    if str(body.get('execution_mode') or '').lower() != 'paper':
        raise HTTPException(status_code=403, detail='Live execution is disabled in the customer workspace.')
    symbol=str(body.get('symbol') or '').upper().replace(' ','')
    if symbol not in ('NIFTY','BANKNIFTY'):
        raise HTTPException(status_code=400, detail='Supported underlyings: NIFTY and BANKNIFTY.')
    expiry=str(body.get('expiry') or '')
    try:
        if not re.fullmatch(r'\d{4}-\d{2}-\d{2}',expiry): raise ValueError()
        date.fromisoformat(expiry)
        strike=float(body.get('strike')); lots=int(body.get('lots')); price=float(body.get('limit_price'))
    except (TypeError,ValueError):
        raise HTTPException(status_code=400, detail='Enter a valid expiry, strike, whole-number lots and price.')
    option_type=str(body.get('option_type') or '').upper(); action=str(body.get('action') or '').upper()
    order_type=str(body.get('order_type') or 'LIMIT').upper(); targets=body.get('targets')
    if option_type not in ('CE','PE') or action not in ('BUY','SELL') or order_type not in ('LIMIT','MARKET'):
        raise HTTPException(status_code=400, detail='Check option type, action and order type.')
    if strike<=0 or lots<1 or lots>1000 or price<=0 or price>10000000:
        raise HTTPException(status_code=400, detail='Check strike, lots and price limits.')
    if not isinstance(targets,list) or not targets or len(set(map(str,targets)))!=len(targets):
        raise HTTPException(status_code=400, detail='Select at least one unique target account.')
    _customer_broker_tables()
    with _db() as c:
        rows=c.execute('SELECT broker,account_label FROM portal_customer_brokers WHERE customer_id=? AND active=1',
                       (customer['customer_id'],)).fetchall()
        allowed={r['broker']:r['account_label'] or r['broker'] for r in rows}
        allowed['PAPER_LEDGER']='Finandata Paper Ledger'
        unknown=[str(t).upper() for t in targets if str(t).upper() not in allowed]
        if unknown: raise HTTPException(status_code=403, detail='One or more selected accounts are not connected to this customer.')
        ids=[]; now=datetime.now(IST).isoformat()
        for target in targets:
            key=str(target).upper(); pid=secrets.token_hex(4).upper(); ids.append(pid)
            c.execute("""INSERT INTO portal_customer_paper_orders(paper_order_id,customer_id,account_key,account_label,
                symbol,expiry,strike,option_type,action,lots,order_type,limit_price,quote_ltp,status,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,'PAPER_ACCEPTED_NOT_FILLED',?)""",
                (pid,customer['customer_id'],key,allowed[key],symbol,expiry,strike,option_type,action,lots,
                 order_type,price,body.get('quote_ltp'),now))
    return {'ok':True,'paper_order_ids':ids,'paper_order_id':ids[0],
            'message':f'{len(ids)} paper order record(s) saved locally. No broker request was sent; no fill is implied.'}


@app.get("/healthz")
def healthz():
    return {"ok": True, "service": "finandata-web-terminal", "time": datetime.now(IST).isoformat()}


@app.get("/login")
def web_login_page():
    return FileResponse(STATIC_DIR / "login.html", headers={"Cache-Control": "no-store"})


@app.post("/api/web/session")
def web_session_create(body: dict, request: Request):
    """Authenticate the browser and issue an HttpOnly, revocable session cookie."""
    if not WEB_USERNAME or not WEB_PASSWORD:
        raise HTTPException(status_code=503, detail="Web terminal credentials are not configured.")
    username = str(body.get("username") or "")
    password = str(body.get("password") or "")
    remote_addr = request.client.host if request.client else "unknown"
    _mobile_session_table()
    with _db() as c:
        c.execute("DELETE FROM mobile_login_attempts WHERE attempted_at < ?", (time.time() - 86400,))
        failures = c.execute(
            "SELECT COUNT(*) FROM mobile_login_attempts WHERE remote_addr=? AND success=0 AND attempted_at>=?",
            (remote_addr, time.time() - 900),
        ).fetchone()[0]
    if failures >= 8:
        raise HTTPException(status_code=429, detail="Too many sign-in attempts. Wait 15 minutes before trying again.")
    if not (hmac.compare_digest(username.encode(), WEB_USERNAME.encode())
            and hmac.compare_digest(password.encode(), WEB_PASSWORD.encode())):
        with _db() as c:
            c.execute("INSERT INTO mobile_login_attempts(remote_addr,attempted_at,success) VALUES(?,?,0)",
                      (remote_addr, time.time()))
        raise HTTPException(status_code=401, detail="Incorrect username or password.")
    with _db() as c:
        c.execute("DELETE FROM mobile_login_attempts WHERE remote_addr=?", (remote_addr,))
    token = secrets.token_urlsafe(48)
    remember = bool(body.get("remember_me"))
    session_seconds = 30 * 24 * 60 * 60 if remember else 12 * 60 * 60
    expires_at = time.time() + session_seconds
    _mobile_session_table()
    with _db() as c:
        c.execute("DELETE FROM mobile_sessions WHERE expires_at < ? OR revoked=1", (time.time() - 86400,))
        c.execute("INSERT INTO mobile_sessions(token_hash,username,created_at,expires_at,device_name) VALUES(?,?,?,?,?)",
                  (hashlib.sha256(token.encode()).hexdigest(), username, datetime.now(IST).isoformat(),
                   expires_at, "Finandata Web"))
    response = JSONResponse({"ok": True, "username": username, "expires_in": session_seconds})
    response.set_cookie("finandata_session", token, max_age=session_seconds, httponly=True,
                        secure=True, samesite="lax", path="/")
    return response


@app.post("/api/web/logout")
def web_session_logout(request: Request, username: str = Depends(_auth)):
    token = request.cookies.get("finandata_session")
    if token:
        digest = hashlib.sha256(token.encode()).hexdigest()
        _mobile_session_table()
        with _db() as c:
            c.execute("UPDATE mobile_sessions SET revoked=1 WHERE token_hash=? AND username=?", (digest, username))
    response = JSONResponse({"ok": True, "message": "Signed out successfully."})
    response.delete_cookie("finandata_session", path="/", secure=True, httponly=True, samesite="lax")
    return response


@app.get("/")
def public_landing_page():
    """Serve the public Finandata marketing homepage."""
    return FileResponse(
        STATIC_DIR / "landing.html",
        headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
                 "Pragma": "no-cache", "Expires": "0"},
    )



@app.get("/backtest")
def admin_backtesting_page(_: str = Depends(_auth)):
    """Private admin-only historical options backtesting workspace."""
    page = STATIC_DIR / "backtest.html"
    if not page.exists():
        raise HTTPException(status_code=404, detail="Backtesting workspace is not installed.")
    return FileResponse(page, media_type="text/html")

@app.get("/app")
def admin_terminal_page(request: Request):
    """Keep the administrator terminal behind the existing session check."""
    if not WEB_USERNAME or not WEB_PASSWORD:
        raise HTTPException(status_code=503, detail="Web terminal credentials are not configured.")
    token = request.cookies.get("finandata_session")
    if not _mobile_username_from_token(token):
        return RedirectResponse("/login", status_code=303)
    return FileResponse(
        STATIC_DIR / "index.html",
        headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
                 "Pragma": "no-cache", "Expires": "0"},
    )


def _ensure_news_epoch_schema():
    """Keep the web process compatible during a rolling worker/web deployment."""
    with _db() as c:
        columns = {row[1] for row in c.execute("PRAGMA table_info(news)").fetchall()}
        if "published_epoch" not in columns:
            c.execute("ALTER TABLE news ADD COLUMN published_epoch REAL")
        c.execute("CREATE INDEX IF NOT EXISTS idx_news_published_epoch ON news(published_epoch DESC)")
        # SQLite handles common ISO/RFC-compatible values; the bot performs full parsing on ingest.
        c.execute("UPDATE news SET published_epoch=strftime('%s',published) "
                  "WHERE published_epoch IS NULL AND COALESCE(published,'')<>''")


def _ensure_news_summaries(limit=8):
    """Populate cached article-grounded summaries for the newest headlines before rendering."""
    try:
        import main as news_service
        with _db() as c:
            rows = c.execute("SELECT * FROM news ORDER BY COALESCE(julianday(published),julianday(collected_at),0) DESC, rowid DESC LIMIT ?",
                             (max(1, min(int(limit), 20)),)).fetchall()
        for row in rows:
            if not row["summary"] or not row["sentiment_label"] or not row["market_impact"]:
                try:
                    news_service.summarise_news_row(row)
                except Exception:
                    # Keep the headline visible even when the publisher or AI summariser is unavailable.
                    pass
    except Exception:
        pass


@app.get("/api/overview")
def overview(_: str = Depends(_auth)):
    _ensure_news_epoch_schema()
    _ensure_news_summaries(5)
    with _db() as c:
        news_count = c.execute("SELECT COUNT(*) FROM news").fetchone()[0]
        cutoff = datetime.now(IST).timestamp() - 48 * 3600
        latest = c.execute("SELECT published,published_epoch,collected_at,title,source,summary,sentiment_label,market_impact,impact_direction,importance,impact_reason,COALESCE(resolved_url,link) AS link FROM news WHERE published_epoch>=? ORDER BY published_epoch DESC, rowid DESC LIMIT 5", (cutoff,)).fetchall()
        copy_orders = c.execute("SELECT copy_state,COUNT(*) n FROM copy_master_orders GROUP BY copy_state").fetchall()
        copy_maps = c.execute("SELECT broker,status,COUNT(*) n FROM copy_mappings GROUP BY broker,status").fetchall()
        risk = c.execute("SELECT ts,account_key,daily_realised,unrealised,total_daily,coverage FROM risk_snapshots ORDER BY id DESC LIMIT 4").fetchall()
    return {
        "time": datetime.now(IST).isoformat(), "accounts": _account_config(),
        "mode": os.getenv("TRADING_MODE", "paper").upper(),
        "manual_live_gate": (
            os.getenv("MANUAL_TRADE_LIVE_ENABLED", "false").lower() == "true"
            and os.getenv("LIVE_TRADING_ENABLED", "false").lower() == "true"
            and os.getenv("TRADING_MODE", "paper").lower() == "live"
            and os.getenv("UPSTOX_SSH_TUNNEL_ENABLED", "false").lower() == "true"
            and bool(os.getenv("TELEGRAM_ALLOWED_CHAT_IDS", "").strip())
        ),
        "copy_mode": copy_trading.MODE.upper(), "copy_live_gate": copy_trading.LIVE_ENABLED,
        "kill_switch": _kill_switch_on(), "news_count": news_count,
        "news": [dict(x) for x in latest],
        "copy_orders": [dict(x) for x in copy_orders], "copy_mappings": [dict(x) for x in copy_maps],
        "risk": [dict(x) for x in risk],
    }




def _table_exists(c, name):
    return c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def _realised_summary(c):
    """Combine imported historical realised P&L with non-overlapping daily captures.

    Daily rows that fall inside an imported report period for the same account
    and segment are excluded to avoid counting the same realised trades twice.
    """
    historical_rows = []
    daily_rows = []
    if _table_exists(c, "pnl_reports"):
        historical_rows = [dict(r) for r in c.execute("""SELECT account_id,account_name,broker,segment,
            period_start,period_end,net_pnl,charges,source_file FROM pnl_reports""").fetchall()]
    if _table_exists(c, "daily_pnl"):
        daily_rows = [dict(r) for r in c.execute("""SELECT account_id,account_name,broker,trade_date,segment,
            net_pnl,coverage_status FROM daily_pnl ORDER BY trade_date""").fetchall()]

    if not historical_rows and not daily_rows:
        return {"known_net": None, "historical_net": 0.0, "current_net": 0.0,
                "combined_net": None, "complete": False, "accounts": [],
                "note": "No historical imports or daily realised P&L captures are available."}

    def account_bucket(account_id, account_name, broker):
        key = str(account_id)
        if key not in by_account:
            by_account[key] = {"account_id": key, "account_name": account_name or key,
                "broker": broker or "Unknown", "historical_net": 0.0, "current_net": 0.0,
                "known_net": 0.0, "historical_reports": 0, "daily_records": 0,
                "incomplete": 0}
        return by_account[key]

    by_account = {}
    report_windows = {}
    historical_net = 0.0
    for row in historical_rows:
        amount = float(row.get("net_pnl") or 0)
        historical_net += amount
        bucket = account_bucket(row.get("account_id"), row.get("account_name"), row.get("broker"))
        bucket["historical_net"] += amount
        bucket["historical_reports"] += 1
        report_windows.setdefault((str(row.get("account_id")), str(row.get("segment")).upper()), []).append(
            (str(row.get("period_start") or ""), str(row.get("period_end") or "")))

    current_net = 0.0
    excluded_overlap_rows = 0
    for row in daily_rows:
        account_id = str(row.get("account_id"))
        segment = str(row.get("segment") or "").upper()
        trade_date = str(row.get("trade_date") or "")
        overlaps = any(start <= trade_date <= end for start, end in report_windows.get((account_id, segment), []))
        if overlaps:
            excluded_overlap_rows += 1
            continue
        bucket = account_bucket(account_id, row.get("account_name"), row.get("broker"))
        bucket["daily_records"] += 1
        if row.get("net_pnl") is None or str(row.get("coverage_status") or "").upper() not in ("COMPLETE", "OK", "SUCCESS"):
            bucket["incomplete"] += 1
        else:
            amount = float(row["net_pnl"])
            bucket["current_net"] += amount
            current_net += amount

    for bucket in by_account.values():
        bucket["known_net"] = bucket["historical_net"] + bucket["current_net"]
    accounts = sorted(by_account.values(), key=lambda x: x["account_name"])
    expected_ids = {"53CXHB", "743256", os.getenv("FOLLOWER2_UPSTOX_ACCOUNT_ID", os.getenv("PERF_UPSTOX2_ACCOUNT_ID", "UPSTOX2")), "ES1839"}
    observed_ids = {str(a["account_id"]) for a in accounts}
    missing_ids = sorted(expected_ids - observed_ids)
    daily_incomplete = sum(int(a["incomplete"]) for a in accounts)
    complete = bool(accounts) and not missing_ids and daily_incomplete == 0
    combined_net = historical_net + current_net
    note = "Combined realised P&L = imported historical net + daily-captured net outside imported report periods. "
    if excluded_overlap_rows:
        note += f"Excluded {excluded_overlap_rows} daily rows that overlap imported report periods to prevent double counting. "
    if complete:
        note += "All four account IDs are represented and captured daily rows have complete net coverage."
    else:
        note += "Coverage is partial: missing accounts " + (", ".join(missing_ids) if missing_ids else "none") + ". "
        if daily_incomplete:
            note += f"{daily_incomplete} daily rows have incomplete net coverage. "
        note += "The displayed combined figure is the known total, not a fully reconciled four-account total."
    return {"known_net": combined_net, "historical_net": historical_net, "current_net": current_net,
            "combined_net": combined_net, "complete": complete, "accounts": accounts,
            "missing_account_ids": missing_ids, "excluded_overlap_rows": excluded_overlap_rows,
            "note": note}


@app.get("/api/performance")
def performance_summary(_: str = Depends(_auth)):
    with _db() as c:
        realised = _realised_summary(c)
        reports = []
        if _table_exists(c, "pnl_reports"):
            rows = c.execute("""SELECT account_id,account_name,broker,segment,period_start,period_end,
                net_pnl,charges,source_file,imported_at FROM pnl_reports
                ORDER BY period_end DESC, account_name LIMIT 30""").fetchall()
            reports = [dict(r) for r in rows]
    return {"realised": realised, "historical_reports": reports,
            "updated_at": datetime.now(IST).isoformat()}



_GLOBAL_MACRO_CACHE = {"loaded_at": 0.0, "payload": None}
_GLOBAL_MACRO_LOCK = threading.Lock()


def _yahoo_chart_snapshot(symbol: str, display_name: str, scale: float = 1.0):
    """Fetch a read-only Yahoo Finance chart snapshot; values may be delayed."""
    url = "https://query1.finance.yahoo.com/v8/finance/chart/" + urllib.parse.quote(symbol, safe="") + "?range=1d&interval=1m"
    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 Finandata/9.9", "Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=8) as response:
        payload = json.loads(response.read().decode("utf-8"))
    chart = payload.get("chart", {})
    if chart.get("error"):
        raise RuntimeError(str(chart["error"])[:160])
    result = (chart.get("result") or [None])[0]
    if not result:
        raise RuntimeError("No market quote returned")
    meta = result.get("meta") or {}
    price = meta.get("regularMarketPrice")
    previous = meta.get("chartPreviousClose") or meta.get("previousClose")
    if price is None:
        quotes = ((result.get("indicators") or {}).get("quote") or [{}])[0]
        closes = [x for x in (quotes.get("close") or []) if isinstance(x, (int, float))]
        price = closes[-1] if closes else None
    if price is None:
        raise RuntimeError("Latest price unavailable")
    price = float(price) * scale
    previous = float(previous) * scale if previous not in (None, 0) else None
    change = price - previous if previous is not None else None
    change_pct = (change / previous * 100.0) if previous else None
    stamp = meta.get("regularMarketTime")
    as_of = datetime.fromtimestamp(stamp, IST).isoformat() if stamp else datetime.now(IST).isoformat()
    return {"last_price": price, "previous_close": previous, "change": change,
            "change_pct": change_pct, "as_of": as_of, "source": "Yahoo Finance market quote",
            "frequency": "Snapshot; provider may delay quotes", "symbol": display_name}


def _yahoo_usdinr_latest():
    """Return the latest published USD/INR spot observation when futures data is absent.

    Uses Yahoo Finance's daily chart history so a quote remains available outside
    market hours; the observation timestamp and delayed/non-live status are explicit.
    """
    symbol = "USDINR=X"
    url = ("https://query1.finance.yahoo.com/v8/finance/chart/"
           + urllib.parse.quote(symbol, safe="") + "?range=5d&interval=1d")
    request = urllib.request.Request(
        url, headers={"User-Agent": "Mozilla/5.0 Finandata/9.9", "Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=8) as response:
        payload = json.loads(response.read().decode("utf-8"))
    chart = payload.get("chart", {})
    if chart.get("error"):
        raise RuntimeError(str(chart["error"])[:160])
    result = (chart.get("result") or [None])[0]
    if not result:
        raise RuntimeError("Yahoo Finance returned no USD/INR history")
    timestamps = result.get("timestamp") or []
    quote = ((result.get("indicators") or {}).get("quote") or [{}])[0]
    closes = quote.get("close") or []
    observations = [(ts, float(close)) for ts, close in zip(timestamps, closes)
                    if ts is not None and isinstance(close, (int, float))]
    if not observations:
        # Some Yahoo responses expose the current snapshot but omit daily candles.
        meta = result.get("meta") or {}
        price = meta.get("regularMarketPrice")
        stamp = meta.get("regularMarketTime")
        if price is None:
            raise RuntimeError("No recent USD/INR price is available from Yahoo Finance")
        observations = [(stamp or int(time.time()), float(price))]
    stamp, price = observations[-1]
    previous = observations[-2][1] if len(observations) > 1 else None
    change = price - previous if previous is not None else None
    change_pct = (change / previous * 100.0) if previous else None
    return {
        "last_price": price, "previous_close": previous, "change": change,
        "change_pct": change_pct,
        "as_of": datetime.fromtimestamp(stamp, IST).isoformat(),
        "timestamp": datetime.fromtimestamp(stamp, IST).isoformat(),
        "source": "Yahoo Finance · USD/INR spot",
        "frequency": "Latest available daily spot quote; delayed and not a real-time futures price",
        "symbol": "USD/INR spot (USDINR=X)",
        "note": "Showing the latest available spot price because the Upstox USDINR futures quote is unavailable."
    }


def _fred_dgs10_latest():
    """Fallback to the official daily FRED DGS10 series; never label it intraday."""
    url = "https://fred.stlouisfed.org/graph/fredgraph.csv?id=DGS10"
    request = urllib.request.Request(url, headers={"User-Agent": "Finandata/9.9 macro-dashboard"})
    with urllib.request.urlopen(request, timeout=8) as response:
        rows = response.read().decode("utf-8-sig").strip().splitlines()
    observations = []
    for row in rows[1:]:
        parts = row.split(",", 1)
        if len(parts) == 2:
            try:
                observations.append((parts[0], float(parts[1])))
            except ValueError:
                continue
    if not observations:
        raise RuntimeError("No published DGS10 observation available")
    day, value = observations[-1]
    prior = observations[-2][1] if len(observations) > 1 else None
    return {"last_price": value, "previous_close": prior,
            "change": value-prior if prior is not None else None,
            "change_pct": ((value-prior)/prior*100.0) if prior else None,
            "as_of": day, "source": "FRED · Federal Reserve H.15 (DGS10)",
            "frequency": "Official daily observation; not an intraday live quote", "symbol": "US 10-Year Treasury"}


@app.get("/api/global-macro-quotes")
def global_macro_quotes(_: str = Depends(_auth)):
    """USD/INR and US 10Y market snapshots, with explicit source/frequency labels."""
    now = time.time()
    with _GLOBAL_MACRO_LOCK:
        cached = _GLOBAL_MACRO_CACHE.get("payload")
        if cached and now - _GLOBAL_MACRO_CACHE.get("loaded_at", 0) < 60:
            return cached
        result = {"updated_at": datetime.now(IST).isoformat(), "us10y": None, "usd_inr": None}
        try:
            result["usd_inr"] = _yahoo_usdinr_latest()
        except Exception as exc:
            result["usd_inr"] = {"error": f"{type(exc).__name__}: {str(exc)[:160]}",
                                 "source": "Yahoo Finance · USD/INR spot",
                                 "frequency": "Latest available quote unavailable"}
        try:
            result["us10y"] = _yahoo_chart_snapshot("^TNX", "US 10-Year Treasury", scale=0.1)
        except Exception as exc:
            try:
                result["us10y"] = _fred_dgs10_latest()
            except Exception as fallback_exc:
                result["us10y"] = {"error": f"Market quote: {type(exc).__name__}; FRED fallback: {type(fallback_exc).__name__}",
                                    "source": "Yahoo Finance / FRED", "frequency": "Unavailable"}
        _GLOBAL_MACRO_CACHE.update({"loaded_at": now, "payload": result})
        return result


_GLOBAL_INSTRUMENTS_CACHE = {"loaded_at": 0.0, "items": []}
_GLOBAL_INSTRUMENTS_LOCK = threading.Lock()
_GLOBAL_INDICES_QUOTES_CACHE = {"loaded_at": 0.0, "payload": None}
_GLOBAL_INDICES_QUOTES_LOCK = threading.Lock()


def _load_global_instruments(force=False):
    """Load valid Upstox global index/indicator instruments from the daily master."""
    now = time.time()
    with _GLOBAL_INSTRUMENTS_LOCK:
        if (not force and _GLOBAL_INSTRUMENTS_CACHE["items"]
                and now - _GLOBAL_INSTRUMENTS_CACHE["loaded_at"] < 6 * 60 * 60):
            return list(_GLOBAL_INSTRUMENTS_CACHE["items"])
        url = "https://assets.upstox.com/market-quote/instruments/exchange/global.json.gz"
        request = urllib.request.Request(url, headers={"User-Agent": "Finandata/9.9 global-indices"})
        with urllib.request.urlopen(request, timeout=15) as response:
            raw = response.read()
        try:
            raw = gzip.decompress(raw)
        except OSError:
            pass
        payload = json.loads(raw.decode("utf-8-sig"))
        rows = payload if isinstance(payload, list) else payload.get("data", payload.get("instruments", []))
        items, seen = [], set()
        if isinstance(rows, list):
            for row in rows:
                if not isinstance(row, dict):
                    continue
                key = str(row.get("instrument_key") or "").strip()
                # Reject malformed master rows such as the bare "GLOBAL_INDICATOR|"
                # that caused the whole V3 request to fail with HTTP 400.
                if not key or key in seen or "|" not in key:
                    continue
                segment, token = key.split("|", 1)
                if segment not in ("GLOBAL_INDEX", "GLOBAL_INDICATOR") or not token.strip():
                    continue
                if row.get("segment") not in (None, segment):
                    continue
                row = dict(row)
                row["segment"] = segment
                row["instrument_key"] = key
                items.append(row)
                seen.add(key)
        if not items:
            raise RuntimeError("Upstox Global Instruments file contained no valid global instruments.")
        _GLOBAL_INSTRUMENTS_CACHE.update({"loaded_at": now, "items": items})
        return list(items)


def _global_quote_for(data, instrument):
    """Match V3 quote payloads by key, token, or normalised key."""
    key = str(instrument.get("instrument_key") or "")
    if not isinstance(data, dict):
        return None
    for candidate in (key, key.replace("|", ":")):
        item = data.get(candidate)
        if isinstance(item, dict):
            return item
    for item in data.values():
        if isinstance(item, dict) and (item.get("instrument_token") == key
                or item.get("instrument_key") == key):
            return item
    return None


@app.get("/api/global-indices")
def global_indices(_: str = Depends(_auth)):
    """Read-only Upstox global indices and commodity indicator quotes."""
    now = time.time()
    with _GLOBAL_INDICES_QUOTES_LOCK:
        cached = _GLOBAL_INDICES_QUOTES_CACHE.get("payload")
        if cached and now - _GLOBAL_INDICES_QUOTES_CACHE.get("loaded_at", 0) < 15:
            return cached
        try:
            import main as market_service
            instruments = _load_global_instruments()
            # Small batches keep query strings short. If one batch is rejected,
            # retry its members individually so one bad symbol cannot blank the page.
            data, quote_errors = {}, {}
            keys = [x["instrument_key"] for x in instruments]
            for offset in range(0, len(keys), 20):
                batch_keys = keys[offset:offset + 20]
                try:
                    response = market_service.up_get(
                        "/v3/market-quote/quotes", params={"instrument_key": ",".join(batch_keys)}
                    )
                    batch = response.get("data", response) if isinstance(response, dict) else {}
                    if isinstance(batch, dict):
                        data.update(batch)
                except Exception as batch_exc:
                    for key in batch_keys:
                        try:
                            response = market_service.up_get(
                                "/v3/market-quote/quotes", params={"instrument_key": key}
                            )
                            single = response.get("data", response) if isinstance(response, dict) else {}
                            if isinstance(single, dict):
                                data.update(single)
                        except Exception as single_exc:
                            quote_errors[key] = f"{type(single_exc).__name__}: {str(single_exc)[:140]}"
            indices, indicators = [], {}
            for instrument in instruments:
                item = _global_quote_for(data, instrument)
                name = str(instrument.get("name") or instrument.get("trading_symbol") or instrument["instrument_key"])
                symbol = str(instrument.get("trading_symbol") or "")
                underlying = str(instrument.get("underlying_symbol") or "")
                row = {
                    "name": name,
                    "country": instrument.get("country") or "Other",
                    "segment": instrument.get("segment"),
                    "instrument_key": instrument["instrument_key"],
                    "trading_symbol": instrument.get("trading_symbol"),
                    "latency": instrument.get("latency") or "Provider interval not specified",
                    "start_time": instrument.get("start_time"),
                    "end_time": instrument.get("end_time"),
                    "week_days": instrument.get("week_days"),
                }
                if item and item.get("last_price") is not None:
                    row.update(_normalise_market_quote(item))
                    row["source"] = "Upstox Global Instruments"
                    row["status"] = "QUOTED"
                else:
                    row.update({"status": "ERROR" if instrument["instrument_key"] in quote_errors else "NO_QUOTE",
                                "error": quote_errors.get(instrument["instrument_key"], "No quote returned by Upstox for this instrument.")})
                if instrument.get("segment") == "GLOBAL_INDEX":
                    indices.append(row)
                else:
                    searchable = " ".join((name, symbol, underlying, instrument["instrument_key"])).lower()
                    if any(x in searchable for x in ("wti", "clusd", "crude oil")):
                        indicators["wti"] = row
            indices.sort(key=lambda x: (x.get("country", ""), x.get("name", "")))
            result = {
                "updated_at": datetime.now(IST).isoformat(),
                "source": "Upstox Global Instruments · Full Market Quotes V3",
                "indices": indices,
                "indicators": indicators,
                "instrument_count": len(instruments),
                "quoted_count": sum(1 for x in indices if x.get("status") == "QUOTED"),
                "instrument_master_as_of": datetime.fromtimestamp(
                    _GLOBAL_INSTRUMENTS_CACHE["loaded_at"], IST
                ).isoformat(),
                "note": "Each instrument refreshes at its own provider latency; the dashboard polling interval does not make delayed data real-time.",
            }
        except Exception as exc:
            result = {"updated_at": datetime.now(IST).isoformat(), "source": "Upstox Global Instruments",
                      "indices": [], "indicators": {}, "instrument_count": 0, "quoted_count": 0,
                      "error": f"{type(exc).__name__}: {str(exc)[:220]}"}
        _GLOBAL_INDICES_QUOTES_CACHE.update({"loaded_at": now, "payload": result})
        return result


@app.get("/api/macro-quotes")
def macro_quotes(_: str = Depends(_auth)):
    """Read-only GIFT NIFTY and nearest-expiry MCX CRUDEOIL futures quotes."""
    try:
        import main as market_service
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Market service unavailable: {type(exc).__name__}: {str(exc)[:160]}")
    gift_key = os.getenv("GIFT_NIFTY_INSTRUMENT_KEY", "GLOBAL_INDEX|SGX NIFTY").strip()
    result = {"updated_at": datetime.now(IST).isoformat(), "gift_nifty": None, "crude_oil": None, "usd_inr": None}
    try:
        item = _quote_payload(market_service, gift_key)
        result["gift_nifty"] = {**_normalise_market_quote(item), "instrument_key": gift_key,
            "symbol": "GIFT NIFTY", "source": "Upstox Global Index",
            "feed_latency": "Provider instrument refresh is approximately 120 seconds"}
    except Exception as exc:
        result["gift_nifty"] = {"error": f"{type(exc).__name__}: {str(exc)[:180]}", "instrument_key": gift_key}
    try:
        contract = _resolve_mcx_crude_instrument()
        item = _quote_payload(market_service, contract["instrument_key"])
        result["crude_oil"] = {**_normalise_market_quote(item), **contract,
            "symbol": "MCX CRUDEOIL", "source": "Upstox MCX futures"}
    except Exception as exc:
        result["crude_oil"] = {"error": f"{type(exc).__name__}: {str(exc)[:180]}",
            "note": "Set CRUDEOIL_INSTRUMENT_KEY in Render to override instrument-master resolution."}
    try:
        contract = _resolve_mcx_usdinr_instrument()
        item = _quote_payload(market_service, contract["instrument_key"])
        result["usd_inr"] = {**_normalise_market_quote(item), **contract,
            "symbol": "MCX USDINR FUT", "source": "Upstox MCX futures"}
    except Exception as exc:
        result["usd_inr"] = {"error": f"{type(exc).__name__}: {str(exc)[:180]}",
            "note": "Set USDINR_INSTRUMENT_KEY in Render to override instrument-master resolution."}
    return result

@app.get("/api/index-ticker")
def index_ticker(_: str = Depends(_auth)):
    """Broker-sourced NIFTY, BANK NIFTY and India VIX snapshots for the global page header."""
    keys = {
        "nifty": os.getenv("NIFTY_INSTRUMENT_KEY", "NSE_INDEX|Nifty 50").strip(),
        "banknifty": os.getenv("BANKNIFTY_INSTRUMENT_KEY", "NSE_INDEX|Nifty Bank").strip(),
        "india_vix": os.getenv("INDIA_VIX_INSTRUMENT_KEY", "NSE_INDEX|India VIX").strip(),
    }
    result = {"updated_at": datetime.now(IST).isoformat(), "source": "Upstox market-quote snapshot", "quotes": {}}
    try:
        import main as market_service
        response = market_service.up_get(
            "/v2/market-quote/quotes", params={"instrument_key": ",".join(keys.values())}
        )
        data = response.get("data", response) if isinstance(response, dict) else {}
        for name, key in keys.items():
            item = _extract_market_quote(data, key)
            if item and item.get("last_price") is not None:
                # Some Upstox index quote snapshots provide LTP but omit both
                # net_change and OHLC close. In that case use the prior
                # trading-session close from the daily-candle endpoint.
                normalized = _normalise_market_quote(item)
                if normalized.get("change") is None:
                    try:
                        daily = market_service.fetch_daily_candles(key, lookback_days=7) or []
                        # fetch_daily_candles returns oldest-to-newest. The
                        # penultimate close is the previous session's close.
                        if len(daily) >= 2:
                            prior_close = float(daily[-2][4])
                            normalized = _normalise_market_quote(item, fallback_previous_close=prior_close)
                    except Exception as candle_exc:
                        normalized["change_error"] = f"Daily close fallback unavailable: {type(candle_exc).__name__}"
                result["quotes"][name] = {**normalized, "instrument_key": key}
            else:
                result["quotes"][name] = {"error": "No quote returned for this index.", "instrument_key": key}
    except Exception as exc:
        message = f"{type(exc).__name__}: {str(exc)[:180]}"
        for name, key in keys.items():
            result["quotes"][name] = {"error": message, "instrument_key": key}
    return result


def _customer_technical_indicators(candles, volume_candles=None):
    """Calculate OHLCV indicators; use aligned futures volume for index VWAP proxy."""
    closes = [float(x["close"]) for x in candles]
    highs = [float(x["high"]) for x in candles]
    lows = [float(x["low"]) for x in candles]
    opens = [float(x["open"]) for x in candles]
    raw_volumes = [max(0.0, float(x.get("volume") or 0)) for x in candles]
    proxy_volumes = ([max(0.0, float(x.get("volume") or 0)) for x in volume_candles]
                     if volume_candles and len(volume_candles) == len(candles) else [])
    if proxy_volumes and sum(proxy_volumes) > 0:
        volumes = proxy_volumes
        volume_source = "Upstox index-futures volume proxy"
    elif sum(raw_volumes) > 0:
        volumes = raw_volumes
        volume_source = "Upstox index candle volume"
    else:
        volumes = raw_volumes
        volume_source = "Unavailable: index candles report zero volume; configure the current futures instrument key"
    n = len(closes)

    def sma(values, period):
        return sum(values[-period:]) / period if len(values) >= period else None

    def ema_series(values, period):
        out = [None] * len(values)
        if len(values) < period:
            return out
        value = sum(values[:period]) / period
        out[period - 1] = value
        alpha = 2.0 / (period + 1.0)
        for i in range(period, len(values)):
            value = alpha * values[i] + (1.0 - alpha) * value
            out[i] = value
        return out

    def last_valid(values):
        return next((x for x in reversed(values) if x is not None), None)

    def rsi_value(values, period=14):
        if len(values) <= period:
            return None
        changes = [values[i] - values[i-1] for i in range(1, len(values))]
        gains = [max(x, 0.0) for x in changes]
        losses = [max(-x, 0.0) for x in changes]
        avg_gain = sum(gains[:period]) / period
        avg_loss = sum(losses[:period]) / period
        for i in range(period, len(gains)):
            avg_gain = (avg_gain * (period - 1) + gains[i]) / period
            avg_loss = (avg_loss * (period - 1) + losses[i]) / period
        if avg_loss == 0:
            return 100.0 if avg_gain else 50.0
        return 100.0 - 100.0 / (1.0 + avg_gain / avg_loss)

    def true_ranges():
        out=[]
        for i in range(n):
            prev = closes[i-1] if i else closes[i]
            out.append(max(highs[i]-lows[i], abs(highs[i]-prev), abs(lows[i]-prev)))
        return out

    tr = true_ranges()
    def wilder_last(values, period):
        if len(values) < period:
            return None
        value = sum(values[:period]) / period
        for x in values[period:]:
            value = (value * (period - 1) + x) / period
        return value

    atr14 = wilder_last(tr, 14)
    # Trend averages
    trend = {f"sma{p}": sma(closes, p) for p in (20, 50, 100, 200)}
    ema_values = {p: last_valid(ema_series(closes, p)) for p in (9, 20, 21, 50, 100, 200)}
    trend.update({f"ema{p}": value for p, value in ema_values.items()})

    # MACD (12, 26, 9)
    e12, e26 = ema_series(closes, 12), ema_series(closes, 26)
    macd_series = [((a-b) if a is not None and b is not None else None) for a,b in zip(e12,e26)]
    valid_macd = [x for x in macd_series if x is not None]
    macd_signal_series = ema_series(valid_macd, 9)
    macd_line = valid_macd[-1] if valid_macd else None
    macd_signal = last_valid(macd_signal_series)
    macd_hist = macd_line - macd_signal if macd_line is not None and macd_signal is not None else None

    # Stochastic oscillator
    stoch_k = stoch_d = None
    if n >= 14:
        ks=[]
        for i in range(max(13, n-2), n):
            hh=max(highs[i-13:i+1]); ll=min(lows[i-13:i+1])
            ks.append(50.0 if hh == ll else 100.0*(closes[i]-ll)/(hh-ll))
        stoch_k = ks[-1] if ks else None
        stoch_d = sum(ks[-3:])/len(ks[-3:]) if len(ks)>=3 else None

    # CCI(20), Williams %R(14), ROC(12)
    cci = None
    if n >= 20:
        typical=[(highs[i]+lows[i]+closes[i])/3 for i in range(n-20,n)]
        mean=sum(typical)/20
        md=sum(abs(x-mean) for x in typical)/20
        cci=(typical[-1]-mean)/(0.015*md) if md else 0.0
    williams = None
    if n >= 14:
        hh=max(highs[-14:]); ll=min(lows[-14:])
        williams=-50.0 if hh == ll else -100.0*(hh-closes[-1])/(hh-ll)
    roc = (closes[-1]/closes[-13]-1.0)*100.0 if n >= 13 and closes[-13] else None

    # Money Flow Index(14)
    mfi = None
    if n >= 15 and sum(volumes[-15:]) > 0:
        pos=neg=0.0
        for i in range(n-14,n):
            tp=(highs[i]+lows[i]+closes[i])/3
            prev_tp=(highs[i-1]+lows[i-1]+closes[i-1])/3
            flow=tp*volumes[i]
            if tp > prev_tp: pos += flow
            elif tp < prev_tp: neg += flow
        mfi=100.0 if neg == 0 and pos > 0 else (50.0 if neg == 0 else 100.0-100.0/(1.0+pos/neg))

    # Directional movement / ADX (14), using Wilder smoothing.
    adx = plus_di = minus_di = None
    if n >= 28:
        plus_dm=[]; minus_dm=[]
        for i in range(1,n):
            up=highs[i]-highs[i-1]; down=lows[i-1]-lows[i]
            plus_dm.append(up if up > down and up > 0 else 0.0)
            minus_dm.append(down if down > up and down > 0 else 0.0)
        sm_tr=sum(tr[1:15]); sm_plus=sum(plus_dm[:14]); sm_minus=sum(minus_dm[:14])
        dx=[]
        for j in range(14,len(plus_dm)):
            if j > 14:
                sm_tr=sm_tr-sm_tr/14+tr[j+1]
                sm_plus=sm_plus-sm_plus/14+plus_dm[j]
                sm_minus=sm_minus-sm_minus/14+minus_dm[j]
            pdi=100.0*sm_plus/sm_tr if sm_tr else 0.0
            mdi=100.0*sm_minus/sm_tr if sm_tr else 0.0
            dx.append(100.0*abs(pdi-mdi)/(pdi+mdi) if pdi+mdi else 0.0)
        if len(dx) >= 14:
            adx=wilder_last(dx,14)
            plus_di=100.0*sm_plus/sm_tr if sm_tr else 0.0
            minus_di=100.0*sm_minus/sm_tr if sm_tr else 0.0

    # Bollinger Bands (20, 2)
    bb_mid=bb_upper=bb_lower=bb_percent_b=bb_width_pct=None
    if n >= 20:
        sample=closes[-20:]; bb_mid=sum(sample)/20
        variance=sum((x-bb_mid)**2 for x in sample)/20
        sd=math.sqrt(variance); bb_upper=bb_mid+2*sd; bb_lower=bb_mid-2*sd
        bb_percent_b=(closes[-1]-bb_lower)/(bb_upper-bb_lower) if bb_upper != bb_lower else 0.5
        bb_width_pct=(bb_upper-bb_lower)/bb_mid*100 if bb_mid else None

    # On-Balance Volume and relative volume (20 bars)
    obv_value=0.0
    for i in range(1,n):
        if closes[i] > closes[i-1]: obv_value += volumes[i]
        elif closes[i] < closes[i-1]: obv_value -= volumes[i]
    obv=obv_value if sum(volumes)>0 else None
    avg_vol=sma(volumes[:-1],20) if len(volumes)>20 else None
    relative_volume=volumes[-1]/avg_vol if avg_vol and avg_vol>0 else None

    # Session VWAP: spot typical prices weighted by timestamp-matched futures volume.
    latest_session=str(candles[-1]["time"])[:10]
    session_indices=[i for i,x in enumerate(candles) if str(x["time"])[:10] == latest_session]
    vwap_den=sum(volumes[i] for i in session_indices)
    vwap=(sum(((highs[i]+lows[i]+closes[i])/3)*volumes[i] for i in session_indices)/vwap_den) if vwap_den else None
    vwap_source=("NIFTY spot price weighted by matching futures volume (proxy)"
                 if vwap is not None and volume_source.startswith("Upstox index-futures")
                 else "Index candle volume" if vwap is not None
                 else "Unavailable: index feed volume is zero and no matching futures volume was returned")
    vwap_position=("Above VWAP" if closes[-1] > vwap else "Below VWAP" if closes[-1] < vwap else "At VWAP") if vwap is not None else "VWAP unavailable"

    # Supertrend(10, 3), final direction and line.
    supertrend=supertrend_direction=None
    if n >= 10:
        atr10=wilder_last(tr,10)
        if atr10 is not None:
            basic_upper=(highs[-1]+lows[-1])/2+3*atr10
            basic_lower=(highs[-1]+lows[-1])/2-3*atr10
            # Determine direction from the latest close relative to the previous trend band.
            prev_atr=wilder_last(tr[:-1],10) if n>10 else atr10
            prev_upper=(highs[-2]+lows[-2])/2+3*(prev_atr or atr10)
            prev_lower=(highs[-2]+lows[-2])/2-3*(prev_atr or atr10)
            if closes[-1] > prev_upper:
                supertrend_direction="Bullish"; supertrend=basic_lower
            elif closes[-1] < prev_lower:
                supertrend_direction="Bearish"; supertrend=basic_upper
            else:
                supertrend_direction="Bullish" if closes[-1] >= (prev_lower+prev_upper)/2 else "Bearish"
                supertrend=basic_lower if supertrend_direction=="Bullish" else basic_upper

    rsi14 = rsi_value(closes,14)
    # Composite market-regime score, normalised across signals actually available.
    regime_points = 0.0
    regime_weight = 0.0
    regime_parts = []
    def add_regime(name, direction, points):
        nonlocal regime_points, regime_weight
        if direction is None:
            return
        regime_points += float(direction) * points
        regime_weight += points
        regime_parts.append({"signal": name, "direction": "Bullish" if direction > 0 else "Bearish" if direction < 0 else "Neutral"})
    e20, e50, e200 = ema_values.get(20), ema_values.get(50), ema_values.get(200)
    if e20 is not None and e50 is not None:
        add_regime("EMA20 vs EMA50", 1 if e20 > e50 else -1 if e20 < e50 else 0, 12)
    if e50 is not None and e200 is not None:
        add_regime("EMA50 vs EMA200", 1 if e50 > e200 else -1 if e50 < e200 else 0, 10)
    if e20 is not None:
        add_regime("Price vs EMA20", 1 if closes[-1] > e20 else -1 if closes[-1] < e20 else 0, 8)
    if rsi14 is not None:
        add_regime("RSI momentum", 1 if rsi14 > 55 else -1 if rsi14 < 45 else 0, 10)
    if macd_hist is not None:
        add_regime("MACD histogram", 1 if macd_hist > 0 else -1 if macd_hist < 0 else 0, 8)
    if adx is not None and adx >= 20 and plus_di is not None and minus_di is not None:
        add_regime("ADX directional confirmation", 1 if plus_di > minus_di else -1 if minus_di > plus_di else 0, 14)
    if vwap is not None:
        add_regime("Price vs VWAP", 1 if closes[-1] > vwap else -1 if closes[-1] < vwap else 0, 8)
    if supertrend_direction:
        add_regime("Supertrend", 1 if supertrend_direction == "Bullish" else -1, 8)
    if relative_volume is not None and relative_volume >= 1.2 and n >= 2:
        add_regime("High relative-volume direction", 1 if closes[-1] > closes[-2] else -1 if closes[-1] < closes[-2] else 0, 5)
    regime_score = round(100.0 * regime_points / regime_weight, 1) if regime_weight >= 20 else None
    regime = ("Bullish" if regime_score is not None and regime_score >= 20 else
              "Bearish" if regime_score is not None and regime_score <= -20 else
              "Sideways" if regime_score is not None else "Insufficient data")

    return {
        **trend,
        "rsi14": rsi14,
        "macd": macd_line, "macd_signal": macd_signal, "macd_histogram": macd_hist,
        "stochastic_k": stoch_k, "stochastic_d": stoch_d,
        "cci20": cci, "williams_r14": williams, "roc12": roc, "mfi14": mfi,
        "adx14": adx, "plus_di14": plus_di, "minus_di14": minus_di,
        "atr14": atr14, "atr_percent": (atr14/closes[-1]*100 if atr14 is not None and closes[-1] else None),
        "bb_upper": bb_upper, "bb_middle": bb_mid, "bb_lower": bb_lower,
        "bb_percent_b": bb_percent_b, "bb_width_pct": bb_width_pct,
        "obv": obv if n >= 2 else None, "relative_volume20": relative_volume,
        "last_volume": volumes[-1] if volumes else None,
        "vwap": vwap, "vwap_source": vwap_source, "vwap_position": vwap_position,
        "volume_source": volume_source,
        "supertrend": supertrend, "supertrend_direction": supertrend_direction,
        "trend": ("Bullish" if ema_values.get(20) is not None and ema_values.get(50) is not None and ema_values[20] > ema_values[50]
                  else "Bearish" if ema_values.get(20) is not None and ema_values.get(50) is not None else "Insufficient history"),
        "market_regime": regime, "market_regime_score": regime_score,
        "market_regime_confidence": abs(regime_score) if regime_score is not None else None,
        "market_regime_components": regime_parts, "market_bias": regime,
        "bars_used": n,
        "note": "VWAP is a spot-price proxy weighted by matching futures volume. Source: " + vwap_source + ". Relative volume uses " + volume_source + ". Regime score is normalised across available signals."
    }


@app.get("/api/market")
def market_data(symbol: str = "NIFTY", interval: int = 5, _: str = Depends(_auth)):
    """Read-only NIFTY/BANK NIFTY/SENSEX chart, LTP and technical indicators from Upstox."""
    symbol = symbol.upper().replace(" ", "")
    if symbol not in ("NIFTY", "BANKNIFTY", "SENSEX"):
        raise HTTPException(status_code=400, detail="Supported symbols: NIFTY, BANKNIFTY and SENSEX.")
    if interval not in (1, 5, 15):
        raise HTTPException(status_code=400, detail="Chart interval must be 1, 5 or 15 minutes.")
    try:
        import main as market_service
        key = (os.getenv("NIFTY_INSTRUMENT_KEY", "NSE_INDEX|Nifty 50") if symbol == "NIFTY" else
               os.getenv("BANKNIFTY_INSTRUMENT_KEY", "NSE_INDEX|Nifty Bank") if symbol == "BANKNIFTY" else
               os.getenv("SENSEX_INSTRUMENT_KEY", "BSE_INDEX|SENSEX"))
        intraday_raw = market_service.fetch_candles(key, interval) or []
        # Pull recent historical minute candles as well as today's intraday feed.
        # This gives longer lookbacks for EMA-200/ADX without changing the chart interval.
        history_raw = []
        try:
            encoded = urllib.parse.quote(key, safe="")
            end_date = datetime.now(IST).date()
            start_date = end_date - timedelta(days=14)
            hist_path = (f"/v3/historical-candle/{encoded}/minutes/{interval}/"
                         f"{end_date.isoformat()}/{start_date.isoformat()}")
            hist_payload = market_service.up_get(hist_path)
            history_raw = hist_payload.get("candles", []) if isinstance(hist_payload, dict) else []
        except Exception:
            history_raw = []
        # Upstox returns newest-first. Merge by timestamp, preferring intraday rows.
        merged = {}
        for row in reversed(history_raw):
            try: merged[str(row[0])] = row
            except (IndexError, TypeError): continue
        for row in reversed(intraday_raw):
            try: merged[str(row[0])] = row
            except (IndexError, TypeError): continue
        candles_all=[]
        for stamp,row in sorted(merged.items(), key=lambda item:item[0]):
            try:
                candles_all.append({"time": str(row[0]), "open": float(row[1]), "high": float(row[2]),
                                    "low": float(row[3]), "close": float(row[4]), "volume": float(row[5] or 0)})
            except (IndexError, TypeError, ValueError):
                continue
        if not candles_all:
            return {"symbol": symbol, "error": "No candles returned by the market-data provider.",
                    "candles": [], "ltp": None, "as_of": datetime.now(IST).isoformat()}
        # NIFTY index candles generally carry zero volume. Fetch matching futures
        # candles and align volume by timestamp. Spot OHLC remains the price series.
        futures_key = (getattr(market_service, "NIFTY_FUT_KEY", "") if symbol == "NIFTY" else
                       getattr(market_service, "BANKNIFTY_FUT_KEY", "") if symbol == "BANKNIFTY" else
                       os.getenv("SENSEX_FUTURES_INSTRUMENT_KEY", "").strip())
        if not futures_key:
            futures_key = os.getenv("NIFTY_FUTURES_INSTRUMENT_KEY" if symbol == "NIFTY" else
                                    "BANKNIFTY_FUTURES_INSTRUMENT_KEY" if symbol == "BANKNIFTY" else
                                    "SENSEX_FUTURES_INSTRUMENT_KEY", "").strip()
        volume_lookup = {}
        futures_candle_count = 0
        if futures_key:
            try:
                futures_raw = market_service.fetch_candles(futures_key, interval) or []
                for row in reversed(futures_raw):
                    try:
                        volume_lookup[str(row[0])] = max(0.0, float(row[5] or 0))
                    except (IndexError, TypeError, ValueError):
                        continue
                futures_candle_count = len(volume_lookup)
            except Exception as volume_exc:
                volume_lookup = {}
                log.warning("Futures volume feed unavailable for %s: %s", symbol, type(volume_exc).__name__)
        aligned_volume = ([{"time": item["time"], "volume": volume_lookup.get(item["time"], 0.0)}
                           for item in candles_all] if volume_lookup else None)
        technicals = _customer_technical_indicators(candles_all, aligned_volume)
        technicals["futures_volume_candles"] = futures_candle_count
        technicals["futures_instrument_configured"] = bool(futures_key)
        candles = candles_all[-180:]
        closes = [x["close"] for x in candles_all]
        ltp, quote_source, quote_error = None, "last candle close", None
        try:
            q = market_service.up_get("/v2/market-quote/ltp", params={"instrument_key": key})
            qdata = q.get("data", q) if isinstance(q, dict) else {}
            item = qdata.get(key) if isinstance(qdata, dict) else None
            if item is None and isinstance(qdata, dict) and qdata:
                item = next(iter(qdata.values()))
            if isinstance(item, dict) and item.get("last_price") is not None:
                ltp = float(item["last_price"]); quote_source = "Upstox LTP quote"
        except Exception as exc:
            quote_error = f"{type(exc).__name__}: {str(exc)[:180]}"
        if ltp is None: ltp = closes[-1]
        daily_levels = None
        try:
            daily = market_service.fetch_daily_candles(key, 10)
            if len(daily) >= 2:
                prev = daily[-2]
                lv = market_service.pivot_levels(float(prev[2]), float(prev[3]), float(prev[4]))
                daily_levels = {k: round(float(v),2) for k,v in lv.items()}
        except Exception:
            daily_levels = None
        return {"symbol": symbol, "instrument_key": key, "ltp": ltp, "quote_source": quote_source,
                "quote_error": quote_error, "interval": interval, "candles": candles,
                "technicals": technicals, "levels": daily_levels,
                "history_candles": len(candles_all), "volume_source": technicals.get("volume_source"),
                "as_of": datetime.now(IST).isoformat(), "candle_time": candles[-1]["time"]}
    except Exception as exc:
        return {"symbol": symbol, "error": f"{type(exc).__name__}: {str(exc)[:240]}",
                "candles": [], "ltp": None, "as_of": datetime.now(IST).isoformat()}


# Public market-only derivatives intelligence. Participant reports are NSE EOD
# snapshots; option-chain values are live broker snapshots. No account positions
# or customer-specific broker data are used by these endpoints.
_PARTICIPANT_CACHE = {"at": 0.0, "payload": None}
_PARTICIPANT_LOCK = threading.Lock()


def _participant_number(row, *names):
    normal = {re.sub(r"[^a-z0-9]", "", str(k).lower()): v for k, v in row.items()}
    for name in names:
        key = re.sub(r"[^a-z0-9]", "", name.lower())
        if key in normal:
            try:
                return float(str(normal[key]).replace(",", "").strip() or 0)
            except (TypeError, ValueError):
                return 0.0
    return 0.0


def _parse_participant_csv(raw, report_date):
    text = raw.decode("utf-8-sig", errors="replace") if isinstance(raw, bytes) else str(raw)
    rows = list(csv.reader(text.splitlines()))
    header_at = None
    for i, row in enumerate(rows):
        compact = {re.sub(r"[^a-z0-9]", "", x.lower()) for x in row}
        if "clienttype" in compact and "futureindexlong" in compact:
            header_at = i
            break
    if header_at is None:
        raise ValueError("NSE participant report did not contain the expected participant-wise OI columns.")
    headers = [x.strip().lstrip("\ufeff") for x in rows[header_at]]
    parsed = []
    for values in rows[header_at + 1:]:
        if not values or not any(str(v).strip() for v in values):
            continue
        item = dict(zip(headers, values))
        label = str(item.get("Client Type", "")).strip().upper()
        aliases = {"FII": ("FII", "FII/FPI", "FOREIGN INSTITUTIONAL INVESTORS"),
                   "PRO": ("PRO", "PROPRIETARY"),
                   "CLIENT": ("CLIENT", "CLIENTS", "RETAIL")}
        category = next((key for key, vals in aliases.items() if label in vals), None)
        if not category:
            continue
        fi_l = _participant_number(item, "Future Index Long")
        fi_s = _participant_number(item, "Future Index Short")
        call_l = _participant_number(item, "Option Index Call Long")
        put_l = _participant_number(item, "Option Index Put Long")
        call_s = _participant_number(item, "Option Index Call Short")
        put_s = _participant_number(item, "Option Index Put Short")
        parsed.append({
            "participant": category,
            "label": "Client / Retail proxy" if category == "CLIENT" else category,
            "future_index_long": fi_l, "future_index_short": fi_s,
            "future_index_net": fi_l - fi_s,
            "option_index_call_long": call_l, "option_index_put_long": put_l,
            "option_index_call_short": call_s, "option_index_put_short": put_s,
            "option_index_bullish": call_l + put_s,
            "option_index_bearish": put_l + call_s,
            "option_index_net_bias": (call_l + put_s) - (put_l + call_s),
            "option_index_total_long": call_l + put_l,
            "option_index_total_short": call_s + put_s,
            "future_stock_long": _participant_number(item, "Future Stock Long"),
            "future_stock_short": _participant_number(item, "Future Stock Short"),
        })
    if not parsed:
        raise ValueError("NSE participant report was downloaded but FII, PRO and Client rows were not found.")
    return {"report_date": report_date, "rows": parsed,
            "source": "NSE participant-wise open-interest report",
            "note": "Daily exchange-reported positions. Client is a broad client category and only a retail proxy; it is not a pure retail-only classification."}


def _participant_report(force=False):
    now_ts = time.time()
    with _PARTICIPANT_LOCK:
        cached = _PARTICIPANT_CACHE.get("payload")
        if cached and not force and now_ts - _PARTICIPANT_CACHE.get("at", 0) < 900:
            return cached
        errors = []
        today = datetime.now(IST).date()
        report = None
        # Probe recent report dates concurrently so an unpublished weekend/holiday
        # file cannot make the dashboard wait through a sequence of network timeouts.
        report_days = [today - timedelta(days=offset) for offset in range(0, 8)]
        report_days = [day for day in report_days if day.weekday() < 5]
        def _download_participant_day(day):
            stamp = day.strftime("%d%m%Y")
            url = f"https://archives.nseindia.com/content/nsccl/fao_participant_oi_{stamp}.csv"
            req = urllib.request.Request(url, headers={
                "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/120 Safari/537.36",
                "Accept": "text/csv,text/plain,*/*", "Referer": "https://www.nseindia.com/market-data/participant-wise-open-interest"})
            with urllib.request.urlopen(req, timeout=5) as response:
                raw = response.read()
            return _parse_participant_csv(raw, day.isoformat())
        successes = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
            futures = {pool.submit(_download_participant_day, day): day for day in report_days}
            for future in concurrent.futures.as_completed(futures):
                day = futures[future]
                try:
                    successes.append(future.result())
                except Exception as exc:
                    errors.append(f"{day.isoformat()}: {type(exc).__name__}")
        if successes:
            report = max(successes, key=lambda x: x["report_date"])
        if report is None:
            report = {"report_date": None, "rows": [], "source": "NSE participant-wise open-interest report",
                      "error": "Latest NSE participant-wise report could not be retrieved. " + "; ".join(errors[-3:]),
                      "note": "FII / PRO / Client positioning is an end-of-day exchange report, not live intraday data."}
        else:
            with _db() as c:
                c.execute("""CREATE TABLE IF NOT EXISTS market_participant_daily (
                    report_date TEXT NOT NULL, participant TEXT NOT NULL, payload TEXT NOT NULL,
                    updated_at TEXT NOT NULL, PRIMARY KEY(report_date, participant))""")
                for row in report["rows"]:
                    c.execute("INSERT OR REPLACE INTO market_participant_daily(report_date,participant,payload,updated_at) VALUES(?,?,?,?)",
                              (report["report_date"], row["participant"], json.dumps(row), datetime.now(IST).isoformat()))
        with _db() as c:
            c.execute("""CREATE TABLE IF NOT EXISTS market_participant_daily (
                report_date TEXT NOT NULL, participant TEXT NOT NULL, payload TEXT NOT NULL,
                updated_at TEXT NOT NULL, PRIMARY KEY(report_date, participant))""")
            hist = c.execute("SELECT report_date,participant,payload FROM market_participant_daily ORDER BY report_date DESC LIMIT 180").fetchall()
        history = {}
        for item in hist:
            history.setdefault(item["report_date"], {})[item["participant"]] = json.loads(item["payload"])
        report["history"] = [{"date": d, "rows": list(v.values())} for d, v in sorted(history.items())]
        report["as_of"] = datetime.now(IST).isoformat()
        _PARTICIPANT_CACHE.update({"at": now_ts, "payload": report})
        return report


def _market_intelligence_payload(symbol="NIFTY", expiry="", force=False):
    symbol = str(symbol or "NIFTY").upper().replace(" ", "")
    if symbol not in ("NIFTY", "BANKNIFTY", "SENSEX"):
        raise HTTPException(status_code=400, detail="Supported symbols: NIFTY, BANKNIFTY and SENSEX.")
    participant = _participant_report(force=force)
    market = market_data(symbol=symbol, interval=15, _=None)
    if market.get("error"):
        market = {**market, "market_data_status": "UNAVAILABLE"}
    else:
        market["market_data_status"] = "OK"
    chain_payload = None
    chain_error = None
    selected_expiry = expiry
    try:
        _sym, _key, expiry_dates, _contracts = option_desk.expiries(symbol)
        if selected_expiry not in expiry_dates:
            selected_expiry = expiry_dates[0]
        chain_payload = customer_chain(symbol=symbol, expiry=selected_expiry, _={})
    except Exception as exc:
        chain_error = f"{type(exc).__name__}: {str(exc)[:220]}"
    chain = []
    totals = {"call_oi": 0.0, "put_oi": 0.0, "call_volume": 0.0, "put_volume": 0.0,
              "call_oi_change": None, "put_oi_change": None}
    spot = (chain_payload or {}).get("spot") or market.get("ltp")
    if chain_payload:
        for item in chain_payload.get("rows", []):
            ce, pe = item.get("ce") or {}, item.get("pe") or {}
            strike = float(item.get("strike") or 0)
            row = {"strike": strike, "call_oi": float(ce.get("oi") or ce.get("open_interest") or 0),
                   "put_oi": float(pe.get("oi") or pe.get("open_interest") or 0),
                   "call_volume": float(ce.get("volume") or 0), "put_volume": float(pe.get("volume") or 0),
                   "call_oi_change": ce.get("oi_change"), "put_oi_change": pe.get("oi_change"),
                   "call_ltp": ce.get("ltp", ce.get("last_price")), "put_ltp": pe.get("ltp", pe.get("last_price"))}
            for k in totals:
                if row[k] is not None:
                    totals[k] = (float(totals[k] or 0) + float(row[k] or 0)) if "change" in k else float(totals[k] or 0) + float(row[k] or 0)
            chain.append(row)
    pcr = totals["put_oi"] / totals["call_oi"] if totals["call_oi"] else None
    max_call = max(chain, key=lambda x: x["call_oi"], default=None)
    max_put = max(chain, key=lambda x: x["put_oi"], default=None)
    if max_call and max_call["call_oi"] <= 0:
        max_call = None
    if max_put and max_put["put_oi"] <= 0:
        max_put = None
    max_pain = None
    if chain and sum(x["call_oi"] + x["put_oi"] for x in chain) > 0:
        payouts = []
        for candidate in chain:
            settlement = candidate["strike"]
            payout = sum(x["call_oi"] * max(settlement - x["strike"], 0) +
                         x["put_oi"] * max(x["strike"] - settlement, 0) for x in chain)
            payouts.append((payout, settlement))
        max_pain = min(payouts)[1]
    support = max((x for x in chain if spot and x["strike"] <= float(spot) and x["put_oi"] > 0), key=lambda x: x["put_oi"], default=None)
    resistance = max((x for x in chain if spot and x["strike"] >= float(spot) and x["call_oi"] > 0), key=lambda x: x["call_oi"], default=None)
    levels = market.get("levels") or {}
    tech = market.get("technicals") or {}
    bullish_trigger = (resistance or {}).get("strike") or levels.get("r1")
    bearish_trigger = (support or {}).get("strike") or levels.get("s1")
    scenarios = {
        "bullish": {"condition": f"Sustain above {bullish_trigger:,.2f}" if bullish_trigger else "Break and sustain above the next confirmed resistance",
                    "targets": [levels.get("r1"), levels.get("r2")],
                    "invalidation": bearish_trigger,
                    "basis": "Upside confirmation requires price acceptance above resistance with supportive futures/option positioning."},
        "bearish": {"condition": f"Break and sustain below {bearish_trigger:,.2f}" if bearish_trigger else "Break below the next confirmed support",
                    "targets": [levels.get("s1"), levels.get("s2")],
                    "invalidation": bullish_trigger,
                    "basis": "Downside confirmation requires price acceptance below support with supportive futures/option positioning."}}
    return {"symbol": symbol, "expiry": selected_expiry, "spot": spot, "market": market,
            "participant": participant, "option": {"rows": chain, **totals, "pcr": pcr,
            "max_call_oi_strike": (max_call or {}).get("strike"),
            "max_put_oi_strike": (max_put or {}).get("strike"), "max_pain": max_pain,
            "support_by_put_oi": (support or {}).get("strike"),
            "resistance_by_call_oi": (resistance or {}).get("strike"),
            "status": "OK" if chain else "UNAVAILABLE", "error": chain_error,
            "as_of": (chain_payload or {}).get("as_of")},
            "levels": levels, "technicals": tech, "scenarios": scenarios,
            "next_session_note": "Next-session levels are derived from the latest completed daily candle and current option-chain OI snapshot. Recheck after the next market open; these are scenarios, not predictions.",
            "as_of": datetime.now(IST).isoformat()}


@app.get("/api/market-intelligence")
def market_intelligence(symbol: str = "NIFTY", expiry: str = "", refresh: bool = False,
                        _: str = Depends(_auth)):
    return _market_intelligence_payload(symbol, expiry, refresh)


@app.get("/api/customer/market-intelligence")
def customer_market_intelligence(symbol: str = "NIFTY", expiry: str = "", refresh: bool = False,
                                 _: dict = Depends(_customer_auth)):
    # Market-only allowlist: no account, broker, margin, P&L or position data.
    return _market_intelligence_payload(symbol, expiry, refresh)


@app.get("/api/risk")
def risk_summary(_: str = Depends(_auth)):
    """Fresh read-only portfolio risk snapshot. Unknown broker coverage stays unknown."""
    try:
        import main as market_service
        snap = market_service.risk_collect_snapshot()
        evaluation = risk_engine.evaluate(DB_PATH, snap)
        configured = {scope: risk_engine.setting(DB_PATH, "capital_" + scope) for scope in ("COMBINED", "MASTER", "UPSTOX", "UPSTOX2", "ZERODHA")}
        return {"snapshot": snap, "evaluation": evaluation, "capital_baselines": configured,
                "risk_lock": risk_engine.setting(DB_PATH, "risk_lock", "0") == "1",
                "updated_at": datetime.now(IST).isoformat(),
                "drawdown_note": "Baseline drawdown is estimated from the configured capital and P&L recorded since the baseline date. It is not peak-to-trough maximum drawdown; that requires a complete historical equity curve."}
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Risk snapshot unavailable: {type(exc).__name__}: {str(exc)[:220]}")



@app.post("/api/risk/capital", dependencies=[Depends(_auth), Depends(_write_guard)])
async def risk_configure_capital(request: Request):
    """Set an explicit starting-capital baseline; no capital amount is inferred."""
    try:
        payload = await request.json()
        scope = str(payload.get("scope", "")).upper().strip()
        amount = float(payload.get("amount", 0))
        risk_engine.configure_capital(DB_PATH, scope, amount)
        return {"ok": True, "scope": scope, "amount": amount,
                "baseline_date": datetime.now(IST).date().isoformat(),
                "note": "Capital baseline saved. Drawdown remains unavailable until required P&L history is complete."}
    except (ValueError, TypeError, risk_engine.RiskError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/api/expiries")
def get_expiries(symbol: str = "NIFTY", _: str = Depends(_auth)):
    sym, _, dates, _contracts = option_desk.expiries(symbol)
    return {"symbol": sym, "expiries": dates, "as_of": datetime.now(IST).isoformat()}


@app.get("/api/chain")
def get_chain(symbol: str = "NIFTY", expiry: str = "", _: str = Depends(_auth)):
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", expiry or ""):
        raise HTTPException(status_code=400, detail="Choose a valid expiry date first.")
    sym, _key, _contracts, rows = option_desk._chain(symbol, expiry)
    spot_values = [float(r.get("underlying_spot_price")) for r in rows if r.get("underlying_spot_price")]
    data = []
    for row in sorted(rows, key=lambda x: float(x.get("strike_price") or 0)):
        strike = float(row.get("strike_price") or 0)
        ce, pe = option_desk._opt(row, "CE"), option_desk._opt(row, "PE")
        data.append({"strike": strike, "ce": ce, "pe": pe})
    return {"symbol": sym, "expiry": expiry, "spot": spot_values[0] if spot_values else None,
            "as_of": datetime.now(IST).isoformat(), "rows": data}




def _bs_option_value(spot, strike, years, volatility, option_type, rate=0.06):
    """European Black-Scholes value used only for indicative time-decay scenarios."""
    spot, strike = max(float(spot), 0.0), float(strike)
    if years <= 0 or volatility <= 0 or spot <= 0:
        return max(spot - strike, 0.0) if option_type == "CE" else max(strike - spot, 0.0)
    sigma_sqrt_t = volatility * math.sqrt(years)
    d1 = (math.log(spot / strike) + (rate + 0.5 * volatility * volatility) * years) / sigma_sqrt_t
    d2 = d1 - sigma_sqrt_t
    cdf = lambda z: 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))
    if option_type == "CE":
        return spot * cdf(d1) - strike * math.exp(-rate * years) * cdf(d2)
    return strike * math.exp(-rate * years) * cdf(-d2) - spot * cdf(-d1)


def _time_decay_curves(legs, spot, expiry, points=61):
    """Scenario P&L curves at selected days elapsed, holding IV/rates constant."""
    ivs = []
    for leg in legs:
        try:
            iv = float(leg.get("iv") or 0)
        except (TypeError, ValueError):
            iv = 0.0
        if iv > 3:
            iv /= 100.0  # Upstox option_greeks.iv is commonly expressed in percent.
        if iv <= 0 or iv > 5:
            return [], "Time-decay view unavailable: valid implied volatility is missing for one or more selected legs."
        ivs.append(iv)
    try:
        expiry_date = date.fromisoformat(str(expiry)[:10])
    except ValueError:
        return [], "Time-decay view unavailable: expiry date could not be parsed."
    days_left = max((expiry_date - datetime.now(IST).date()).days, 0)
    # A compact set of useful snapshots, with the expiry curve always included.
    elapsed_days = sorted({0, min(1, days_left), min(3, days_left), min(7, days_left), max(0, days_left // 2), days_left})
    strikes = [float(x.get("strike") or 0) for x in legs if float(x.get("strike") or 0) > 0]
    center = float(spot)
    span = max(center * 0.06, (max(strikes) - min(strikes)) * 1.5 if strikes else 0, 100.0)
    lo, hi = max(0.0, center - span), center + span
    rate = float(os.getenv("STRATEGY_RISK_FREE_RATE", "0.06"))
    scenarios = []
    for elapsed in elapsed_days:
        remaining = max(days_left - elapsed, 0)
        years = remaining / 365.0
        curve = []
        for i in range(points):
            terminal = lo + (hi - lo) * i / (points - 1)
            pnl = 0.0
            for leg, iv in zip(legs, ivs):
                strike = float(leg["strike"])
                typ = str(leg.get("type") or leg.get("option_type") or "").upper()
                action = str(leg.get("action") or "SELL").upper()
                entry = float(leg.get("price", leg.get("average_price", 0)) or 0)
                qty = abs(float(leg.get("quantity") or 0))
                theoretical = _bs_option_value(terminal, strike, years, iv, typ, rate)
                pnl += ((entry - theoretical) if action == "SELL" else (theoretical - entry)) * qty
            curve.append({"underlying": round(terminal, 2), "pnl": round(pnl, 2)})
        label = "Expiry" if remaining == 0 else f"{elapsed} day(s) elapsed · {remaining} DTE"
        scenarios.append({"days_elapsed": elapsed, "days_remaining": remaining,
                          "label": label, "payoff": curve, "breakevens": _payoff_breakevens(curve)})
    return scenarios, "Indicative Black-Scholes scenarios: spot varies across the x-axis; implied volatility and interest rate are held constant, with zero dividend yield. Not a live MTM forecast."


def _payoff_curve(legs, spot, points=61, span_pct=0.06):
    strikes = [float(x.get("strike") or 0) for x in legs if float(x.get("strike") or 0) > 0]
    if not strikes or not spot or float(spot) <= 0:
        raise ValueError("A valid spot and option strikes are required to calculate payoff.")
    center = float(spot)
    span = max(center * span_pct, (max(strikes) - min(strikes)) * 1.5, 100.0)
    lo, hi = max(0.0, center - span), center + span
    xs = [lo + (hi - lo) * i / (points - 1) for i in range(points)]
    curve = []
    for terminal in xs:
        pnl = 0.0
        for leg in legs:
            strike = float(leg["strike"])
            typ = str(leg.get("type") or leg.get("option_type") or "").upper()
            action = str(leg.get("action") or "").upper()
            price = float(leg.get("price", leg.get("average_price", 0)) or 0)
            qty = float(leg.get("quantity") or 0)
            intrinsic = max(terminal - strike, 0.0) if typ == "CE" else max(strike - terminal, 0.0)
            qty = abs(qty)
            pnl += (intrinsic - price) * qty if action == "BUY" else (price - intrinsic) * qty
        curve.append({"underlying": round(terminal, 2), "pnl": round(pnl, 2)})
    return curve



def _payoff_breakevens(curve):
    """Interpolate zero-P&L crossings from an expiry payoff curve."""
    points = sorted(
        [(float(x["underlying"]), float(x["pnl"])) for x in curve],
        key=lambda item: item[0],
    )
    roots = []
    for (x1, y1), (x2, y2) in zip(points, points[1:]):
        if y1 == 0:
            roots.append(x1)
        elif y1 * y2 < 0:
            roots.append(x1 + (0.0 - y1) * (x2 - x1) / (y2 - y1))
    if points and points[-1][1] == 0:
        roots.append(points[-1][0])
    unique = []
    for value in roots:
        if not unique or abs(value - unique[-1]) > 0.01:
            unique.append(round(value, 2))
    return unique


def _position_greeks(enriched, quantity):
    """Convert per-contract option Greeks into signed position Greeks."""
    raw = enriched.get("_greeks") if isinstance(enriched, dict) else None
    out = {}
    for key in ("delta", "gamma", "vega", "theta"):
        try:
            value = raw.get(key) if isinstance(raw, dict) else None
            out[key] = round(float(value) * float(quantity), 6) if value is not None else None
        except (TypeError, ValueError):
            out[key] = None
    return out

def _position_lot_size(symbol, position=None, enriched=None):
    """Resolve exchange lot size from broker/analysis metadata, with NIFTY fallback."""
    for source in (position, enriched):
        if isinstance(source, dict):
            for key in ("lot_size", "lotsize", "lotSize", "quantity_per_lot", "contract_size"):
                try:
                    value = int(float(source.get(key)))
                    if value > 0:
                        return value
                except (TypeError, ValueError):
                    pass
    name = str(symbol or "").upper().replace("_", " ")
    if "BANKNIFTY" in name:
        return 30
    if re.search(r"(?:^|\W)NIFTY", name) and "FINNIFTY" not in name and "MIDCPNIFTY" not in name:
        return 65
    return None


def _position_lot_greeks(enriched):
    """Return the broker/option-analysis Greeks in their native one-lot units.

    Do not scale these values by contract lot size or the number of lots. The
    position-level Greeks are reported separately and remain quantity-adjusted.
    """
    raw = enriched.get("_greeks") if isinstance(enriched, dict) else None
    out = {}
    for key in ("delta", "gamma", "vega", "theta"):
        try:
            value = raw.get(key) if isinstance(raw, dict) else None
            out[key] = round(float(value), 6) if value is not None else None
        except (TypeError, ValueError):
            out[key] = None
def _parse_option_position(position):
    """Parse open NIFTY/BANKNIFTY option positions without confusing strike digits for expiry.

    Supported forms include:
      NIFTY26DEC25300PE       (monthly: last Tuesday of Dec 2026)
      NIFTY26DEC2925300PE     (explicit day: 29 Dec 2026)
      NIFTY26D2224500PE       (compact weekly: 22 Dec 2026)
      NIFTY-2026-12-29-25300-PE and 29DEC2026-style dated symbols.
    """
    name = str(position.get("trading_symbol") or position.get("tradingsymbol") or position.get("symbol") or "").upper().replace("_", " ")
    name = re.sub(r"\s+", " ", name).strip()
    compact_name = re.sub(r"\s+", "", name).replace("-", "")
    underlying = "BANKNIFTY" if "BANKNIFTY" in compact_name else ("NIFTY" if "NIFTY" in compact_name else None)
    side_match = re.search(r"(CE|PE)$", compact_name)
    if not underlying or not side_match:
        return None

    expiry = None
    strike_value = None
    option_type = side_match.group(1)
    root = r"^(NIFTY|BANKNIFTY)"
    month_names = {"JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5, "JUN": 6,
                   "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12}

    # Three-letter month symbols. Parse the tail by length so the first strike
    # digits in a monthly symbol can never be mistaken for a day/year.
    m = re.match(root + r"(\d{2})(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)(\d{4,6})(CE|PE)$", compact_name)
    if m:
        yy, month, strike = int(m.group(2)), month_names[m.group(3)], m.group(4)
        year = 2000 + yy
        # Monthly contract: expiry is the last Tuesday for NIFTY and last
        # Wednesday for BANKNIFTY under the current index-expiry convention.
        expiry_weekday = 1 if m.group(1) == "NIFTY" else 2
        last_day = calendar.monthrange(year, month)[1]
        last_date = date(year, month, last_day)
        expiry_date = last_date - timedelta(days=(last_date.weekday() - expiry_weekday) % 7)
        expiry = expiry_date.isoformat()
        strike_value = float(strike)
    else:
        # Three-letter month with explicit day, e.g. NIFTY26DEC2925300PE.
        m = re.match(root + r"(\d{2})(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)(\d{1,2})(\d{4,6})(CE|PE)$", compact_name)
        if m:
            year, month, day_num = 2000 + int(m.group(2)), month_names[m.group(3)], int(m.group(4))
            try:
                expiry = date(year, month, day_num).isoformat()
            except ValueError:
                return None
            strike_value = float(m.group(5))
        else:
            # NSE compact weekly symbol: YY + month code + DD + strike.
            # Month codes 1-9 represent Jan-Sep; O/N/D represent Oct-Dec.
            m = re.match(root + r"(\d{2})([1-9OND])(\d{1,2})(\d{4,6})(CE|PE)$", compact_name)
            if m:
                month_code = m.group(3)
                month = int(month_code) if month_code.isdigit() else {"O": 10, "N": 11, "D": 12}[month_code]
                try:
                    expiry = date(2000 + int(m.group(2)), month, int(m.group(4))).isoformat()
                except ValueError:
                    return None
                strike_value = float(m.group(5))
            else:
                # Delimited ISO date or conventional 29DEC2026 / 29DEC26 symbol.
                iso = re.search(r"(20\d{2}-\d{2}-\d{2})", name)
                dated = re.search(r"(\d{1,2})(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)(\d{2,4})", compact_name)
                strike_match = re.search(r"(\d{4,6})(?:CE|PE)$", compact_name)
                if not strike_match or not (iso or dated):
                    return None
                try:
                    if iso:
                        expiry = datetime.strptime(iso.group(1), "%Y-%m-%d").date().isoformat()
                    else:
                        yy = int(dated.group(3))
                        year = yy if yy >= 100 else 2000 + yy
                        expiry = date(year, month_names[dated.group(2)], int(dated.group(1))).isoformat()
                except ValueError:
                    return None
                strike_value = float(strike_match.group(1))

    try:
        qty = float(position.get("quantity", position.get("net_quantity", 0)) or 0)
        avg_raw = position.get("average_price")
        if avg_raw in (None, "", 0, "0"):
            avg_raw = position.get("sell_price") if qty < 0 else position.get("buy_price")
        avg = float(avg_raw or 0)
    except (TypeError, ValueError):
        return None
    if qty == 0 or avg <= 0 or not strike_value or strike_value <= 0:
        return None
    return {"underlying": underlying, "expiry": expiry, "strike": strike_value,
            "type": option_type, "quantity": qty, "average_price": avg}

@app.post("/api/strategy/preview")
def strategy_preview(body: dict, _: str = Depends(_auth)):
    """Read-only strategy lab calculation. Does not create an order preview or call a broker order API."""
    symbol = str(body.get("symbol") or "NIFTY").upper()
    expiry = str(body.get("expiry") or "")
    targets = body.get("targets") or []
    allowed_targets = {"MASTER", "UPSTOX", "UPSTOX2", "ZERODHA"}
    if not isinstance(targets, list) or not targets or any(x not in allowed_targets for x in targets) or len(set(targets)) != len(targets):
        raise HTTPException(status_code=400, detail="Select one or more valid target accounts.")
    try:
        lots = int(body.get("lots") or 1)
        structure = str(body.get("structure") or "").upper()
        candidate_args = {
            "delta_min": body.get("delta_min", 0.10),
            "delta_max": body.get("delta_max", 0.25),
            "allow_naked": bool(body.get("allow_naked", False)),
        }
        if structure == "SINGLE_LEG":
            candidate_args["leg_side"] = str(body.get("leg_side") or "").upper()
        candidate = option_desk._delta_candidate(symbol, expiry, lots, **candidate_args)
        curve = _payoff_curve(candidate["legs"], candidate["spot"])
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    candidate["payoff_per_account"] = curve
    candidate["payoff"] = [{"underlying": x["underlying"], "pnl": round(x["pnl"] * len(targets), 2)} for x in curve]
    time_scenarios, time_model_note = _time_decay_curves(candidate["legs"], candidate["spot"], expiry)
    for scenario in time_scenarios:
        scenario["payoff"] = [{"underlying": x["underlying"], "pnl": round(x["pnl"] * len(targets), 2)} for x in scenario["payoff"]]
        scenario["breakevens"] = _payoff_breakevens(scenario["payoff"])
    candidate["time_decay_scenarios"] = time_scenarios
    candidate["time_decay_note"] = time_model_note
    candidate["targets"] = targets
    candidate["selected_account_count"] = len(targets)
    candidate["max_profit_per_account"] = candidate["max_profit"]
    candidate["max_profit_selected_accounts"] = round(candidate["max_profit"] * len(targets), 2)
    candidate["max_loss_selected_accounts"] = None if candidate["max_loss"] is None else round(candidate["max_loss"] * len(targets), 2)
    candidate["net_delta_selected_accounts"] = round(candidate["net_delta"] * len(targets), 4)
    candidate["max_loss_label"] = "Unlimited theoretical loss" if candidate["max_loss"] is None else candidate["max_loss"]
    candidate["preview_only"] = True
    return candidate




def _payoff_value_at(curve, underlying):
    """Linearly interpolate expiry P&L at a requested underlying level."""
    if underlying is None or not curve:
        return None
    pts = sorted((float(x["underlying"]), float(x["pnl"])) for x in curve)
    x = float(underlying)
    if x < pts[0][0] or x > pts[-1][0]:
        return None
    for (x1, y1), (x2, y2) in zip(pts, pts[1:]):
        if x1 <= x <= x2:
            return round(y1 if x2 == x1 else y1 + (y2-y1) * (x-x1) / (x2-x1), 2)
    return round(pts[-1][1], 2) if x == pts[-1][0] else None


def _positions_payoff_market_snapshot(underlying, expiry):
    """Fetch spot and per-contract IVs; fall back to the direct index quote if
    Upstox's option-chain rows omit underlying_spot_price.
    """
    ivs = {}
    chain_error = None
    spot = None
    source = "Upstox option chain"
    instrument_key = None
    try:
        _symbol, instrument_key, _contracts, rows = option_desk._chain(underlying, expiry)
        for row in rows:
            raw_spot = row.get("underlying_spot_price")
            try:
                candidate = float(raw_spot) if raw_spot not in (None, "", 0, "0") else 0.0
                if math.isfinite(candidate) and candidate > 0:
                    spot = candidate
                    break
            except (TypeError, ValueError, OverflowError):
                continue
        for row in rows:
            try:
                strike = round(float(row.get("strike_price") or 0), 4)
            except (TypeError, ValueError, OverflowError):
                continue
            if strike <= 0:
                continue
            for side in ("CE", "PE"):
                try:
                    opt = option_desk._opt(row, side) or {}
                    raw_iv = opt.get("iv", opt.get("implied_volatility"))
                    iv = float(raw_iv) if raw_iv not in (None, "") else 0.0
                    if iv > 3:
                        iv /= 100.0
                    if math.isfinite(iv) and 0.01 < iv <= 5:
                        ivs[(strike, side)] = iv
                except (TypeError, ValueError, AttributeError, OverflowError):
                    continue
    except Exception as exc:
        chain_error = f"{type(exc).__name__}: {exc}"
        try:
            _symbol, instrument_key = option_desk._underlying(underlying)
        except Exception:
            instrument_key = None

    quote_error = None
    # Upstox option-chain rows can omit underlying_spot_price. Query the
    # underlying index directly rather than failing the daily MTM calculation.
    if not spot and instrument_key:
        try:
            quotes = option_desk._quote_rows([instrument_key])
            quote = quotes.get(instrument_key) or {}
            ohlc = quote.get("ohlc") if isinstance(quote.get("ohlc"), dict) else {}
            for raw in (quote.get("last_price"), quote.get("ltp"), ohlc.get("close")):
                try:
                    candidate = float(raw) if raw not in (None, "") else 0.0
                    if math.isfinite(candidate) and candidate > 0:
                        spot = candidate
                        source = "Upstox underlying index quote"
                        break
                except (TypeError, ValueError, OverflowError):
                    continue
        except Exception as exc:
            quote_error = f"{type(exc).__name__}: {exc}"

    if spot:
        return {"spot": spot, "ivs": ivs, "source": source, "error": None}

    if chain_error and quote_error:
        detail = f"Option-chain request failed: {chain_error}; direct index quote failed: {quote_error}"
    elif chain_error:
        detail = f"Option-chain request failed: {chain_error}; direct index quote returned no valid spot."
    elif quote_error:
        detail = f"Option chain returned no spot; direct index quote failed: {quote_error}"
    else:
        detail = "Upstox option chain and direct index quote returned no valid spot."
    return {"spot": None, "ivs": ivs, "source": "Unavailable", "error": detail}


def _positions_daily_time_scenarios(legs, spot, expiry, iv_shift=0.0, points=121):
    """Daily Black-Scholes MTM curves using per-leg option-chain IV snapshots."""
    if not spot or float(spot) <= 0:
        return [], "Daily MTM unavailable: current underlying spot could not be retrieved."
    try:
        expiry_date = date.fromisoformat(str(expiry)[:10])
    except (TypeError, ValueError):
        return [], "Daily MTM unavailable: expiry date could not be parsed."
    today = datetime.now(IST).date()
    if expiry_date < today:
        return [], "Daily MTM unavailable: the selected expiry has passed."
    days_left = (expiry_date - today).days
    if days_left > 120:
        return [], "Daily MTM unavailable: selected expiry is more than 120 calendar days away."
    try:
        shift = float(iv_shift or 0.0) / 100.0
    except (TypeError, ValueError):
        return [], "Daily MTM unavailable: IV change must be numeric."
    model_legs = []
    missing = []
    for leg in legs:
        try:
            iv = float(leg.get("iv") or 0.0) + shift
        except (TypeError, ValueError):
            iv = 0.0
        if not math.isfinite(iv) or iv <= 0.01 or iv > 5.0:
            missing.append(f"{leg.get('symbol') or leg.get('strike')} {leg.get('type')}")
            continue
        model_legs.append((leg, iv))
    if missing:
        return [], "Daily MTM unavailable: valid option-chain IV is missing for " + ", ".join(missing[:8]) + (" and more legs." if len(missing) > 8 else ".")
    strikes = [float(x.get("strike") or 0) for x in legs if float(x.get("strike") or 0) > 0]
    center = float(spot)
    span = max(center * 0.06, (max(strikes) - min(strikes)) * 1.5 if strikes else 0, 100.0)
    lo, hi = max(0.0, center - span), center + span
    rate = float(os.getenv("STRATEGY_RISK_FREE_RATE", "0.06"))
    scenarios = []
    for elapsed in range(days_left + 1):
        scenario_date = today + timedelta(days=elapsed)
        remaining = max((expiry_date - scenario_date).days, 0)
        years = remaining / 365.0
        curve = []
        for i in range(points):
            underlying = lo + (hi - lo) * i / (points - 1)
            pnl = 0.0
            for leg, iv in model_legs:
                theoretical = _bs_option_value(underlying, float(leg["strike"]), years, iv,
                                              str(leg.get("type") or "").upper(), rate)
                entry = float(leg.get("price", leg.get("average_price", 0)) or 0)
                qty = abs(float(leg.get("quantity") or 0))
                pnl += ((entry - theoretical) if str(leg.get("action") or "SELL").upper() == "SELL"
                        else (theoretical - entry)) * qty
            curve.append({"underlying": round(underlying, 2), "pnl": round(pnl, 2)})
        scenarios.append({"date": scenario_date.isoformat(), "days_elapsed": elapsed,
                          "days_remaining": remaining,
                          "label": f"{scenario_date.strftime('%d %b %Y')} · {remaining} calendar DTE",
                          "payoff": curve, "breakevens": _payoff_breakevens(curve),
                          "pnl_at_spot": _payoff_value_at(curve, spot)})
    return scenarios, ("Indicative daily Black–Scholes MTM. Upstox option-chain IV is held constant for each leg, "
                       "with the selected IV shift applied. Risk-free rate uses STRATEGY_RISK_FREE_RATE (default 6%); "
                       "zero dividend yield. Calendar dates include weekends; charges, slippage and IV/skew changes are excluded. "
                       "This is a model estimate, not a live MTM forecast.")

@app.get("/api/positions/payoff")
def positions_payoff(iv_shift: float = 0.0, _: str = Depends(_auth)):
    """Expiry payoff plus daily indicative MTM scenarios for open option legs."""
    if not math.isfinite(float(iv_shift)) or abs(float(iv_shift)) > 100:
        raise HTTPException(status_code=400, detail="IV change must be between -100 and +100 percentage points.")
    snap = copy_trading.positions_snapshot("ALL")
    grouped = {}
    account_groups = {}
    series = []
    unmatched = []
    individual_index = 0
    market_cache = {}

    def market_snapshot(underlying, expiry):
        key = (underlying, expiry)
        if key not in market_cache:
            market_cache[key] = _positions_payoff_market_snapshot(underlying, expiry)
        return market_cache[key]

    def current_spot(underlying, expiry):
        return market_snapshot(underlying, expiry).get("spot")

    for account in snap.get("accounts", []):
        account_key = account.get("key") or "UNKNOWN"
        account_label = account.get("label") or account_key
        analysis_rows = snap.get("analyses", {}).get(account_key, {}).get("positions", [])
        for position in account.get("rows", []):
            quantity = position.get("quantity", position.get("net_quantity", 0))
            try:
                quantity = float(quantity or 0)
            except (TypeError, ValueError):
                quantity = 0
            if quantity == 0:
                continue
            parsed = _parse_option_position(position)
            symbol = (position.get("trading_symbol") or position.get("tradingsymbol")
                      or position.get("instrument_key") or position.get("instrument_token")
                      or "Unknown instrument")
            if not parsed:
                unmatched.append({"account": account_label, "symbol": str(symbol)})
                continue

            enriched = next((row for row in analysis_rows
                             if str(row.get("trading_symbol") or row.get("tradingsymbol") or row.get("symbol")
                                    or row.get("instrument_key") or "") == str(symbol)
                             and abs(float(row.get("_quantity", row.get("quantity", row.get("net_quantity", 0))) or 0) - quantity) < 1e-8), {})
            pos_greeks = _position_greeks(enriched, quantity)
            leg = {
                **parsed,
                "price": parsed["average_price"],
                "action": "BUY" if quantity > 0 else "SELL",
                "account_key": account_key,
                "account": account_label,
                "symbol": str(symbol),
                "position_greeks": pos_greeks,
                "iv": market_snapshot(parsed["underlying"], parsed["expiry"])["ivs"].get(
                    (round(float(parsed["strike"]), 4), parsed["type"])),
            }
            key = (parsed["underlying"], parsed["expiry"])
            group = grouped.setdefault(key, {
                "underlying": parsed["underlying"], "expiry": parsed["expiry"],
                "legs": [], "accounts": set(),
            })
            group["legs"].append(leg)
            group["accounts"].add(account_label)

            account_group = account_groups.setdefault((account_key, parsed["underlying"], parsed["expiry"]), {
                "underlying": parsed["underlying"], "expiry": parsed["expiry"],
                "account_key": account_key, "account": account_label, "legs": [],
            })
            account_group["legs"].append(leg)

            individual_index += 1
            individual_curve = _payoff_curve([leg], parsed["strike"], points=81, span_pct=0.06)
            individual_breakevens = _payoff_breakevens(individual_curve)
            position_spot = current_spot(parsed["underlying"], parsed["expiry"])
            series.append({
                "id": f"POSITION-{individual_index}",
                "kind": "position",
                "label": f"{account_label} · {symbol} · Qty {quantity:g}",
                "underlying": parsed["underlying"], "expiry": parsed["expiry"],
                "account": account_label, "account_key": account_key,
                "legs_count": 1, "legs": [leg], "payoff": individual_curve,
                "breakevens": individual_breakevens,
                "spot": position_spot,
                "pnl_at_spot": _payoff_value_at(individual_curve, position_spot),
                "max_profit_in_sample": round(max(x["pnl"] for x in individual_curve), 2),
                "max_loss_in_sample": round(min(x["pnl"] for x in individual_curve), 2),
                "greeks": pos_greeks,
                "daily_scenarios": [], "daily_model_note": "",
                "iv_shift": float(iv_shift),
                "note": "Single-position expiry payoff estimate using current net quantity and average price. Excludes charges, slippage and exercise costs.",
            })

    results = []
    for group in grouped.values():
        strikes = [x["strike"] for x in group["legs"]]
        mid = (min(strikes) + max(strikes)) / 2
        span = max((max(strikes) - min(strikes)) * 1.5, mid * 0.06, 100)
        lo, hi = max(0, min(strikes) - span), max(strikes) + span
        curve = _payoff_curve(group["legs"], (lo + hi) / 2, points=121, span_pct=0.0)
        breakevens = _payoff_breakevens(curve)
        group_spot = current_spot(group["underlying"], group["expiry"])
        result = {
            "underlying": group["underlying"], "expiry": group["expiry"],
            "spot": group_spot, "pnl_at_spot": _payoff_value_at(curve, group_spot),
            "accounts": sorted(group["accounts"]), "legs_count": len(group["legs"]),
            "legs": group["legs"], "payoff": curve, "breakevens": breakevens,
            "max_profit_in_sample": round(max(x["pnl"] for x in curve), 2),
            "max_loss_in_sample": round(min(x["pnl"] for x in curve), 2),
            "daily_scenarios": [], "daily_model_note": "", "iv_shift": float(iv_shift),
            "note": "Expiry payoff estimate from current net quantities and average prices; charges, slippage, exercise costs and non-option positions are excluded.",
        }
        results.append(result)
        series.append({
            **result,
            "id": f"ALL-{group['underlying']}-{group['expiry']}",
            "kind": "portfolio",
            "label": f"All accounts · {group['underlying']} · {group['expiry']}",
            "greeks": None,
        })

    for (account_key, underlying, expiry), group in account_groups.items():
        strikes = [x["strike"] for x in group["legs"]]
        mid = (min(strikes) + max(strikes)) / 2
        span = max((max(strikes) - min(strikes)) * 1.5, mid * 0.06, 100)
        curve = _payoff_curve(group["legs"], (max(0, min(strikes)-span) + max(strikes)+span) / 2,
                              points=121, span_pct=0.0)
        account_spot = current_spot(underlying, expiry)
        series.append({
            "id": f"ACCOUNT-{account_key}-{underlying}-{expiry}",
            "kind": "account",
            "label": f"{group['account']} · {underlying} · {expiry}",
            "underlying": underlying, "expiry": expiry,
            "account": group["account"], "account_key": account_key,
            "legs_count": len(group["legs"]), "legs": group["legs"],
            "payoff": curve, "breakevens": _payoff_breakevens(curve),
            "spot": account_spot, "pnl_at_spot": _payoff_value_at(curve, account_spot),
            "max_profit_in_sample": round(max(x["pnl"] for x in curve), 2),
            "max_loss_in_sample": round(min(x["pnl"] for x in curve), 2),
            "greeks": None, "daily_scenarios": [], "daily_model_note": "",
            "iv_shift": float(iv_shift),
            "note": "Account-specific expiry payoff estimate; excludes charges, slippage and exercise costs.",
        })

    for item in series:
        item["daily_scenarios"], item["daily_model_note"] = _positions_daily_time_scenarios(
            item.get("legs") or [], item.get("spot"), item.get("expiry"), iv_shift=float(iv_shift), points=121)
        if not item.get("spot"):
            diagnostic = market_snapshot(item.get("underlying"), item.get("expiry")).get("error")
            if diagnostic:
                item["daily_model_note"] += " Market-data diagnostic: " + diagnostic

    return {
        "groups": results, "series": series, "unmatched": unmatched,
        "updated_at": snap.get("updated_at"),
        "note": "Only identifiable NIFTY/BANKNIFTY option positions are charted. Breakevens are interpolated from the displayed expiry payoff curve; in-sample extrema are not guaranteed maximum profit/loss.",
    }


@app.post("/api/positions/trade-preview", dependencies=[Depends(_auth), Depends(_write_guard)])
def position_trade_preview(body: dict):
    """Create a single-account, reduce-only preview for an existing option position."""
    account = str(body.get("account") or "").upper().strip()
    allowed_accounts = {"MASTER", "UPSTOX", "UPSTOX2", "ZERODHA"}
    if account not in allowed_accounts:
        raise HTTPException(status_code=400, detail="Choose a valid broker account.")
    symbol = str(body.get("symbol") or "").strip()
    if not symbol:
        raise HTTPException(status_code=400, detail="Position symbol is required.")
    try:
        lots = int(body.get("lots"))
        if lots <= 0 or lots > option_desk.MAX_LOTS:
            raise ValueError
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail=f"Lots must be a whole number between 1 and {option_desk.MAX_LOTS}.")
    order_type = str(body.get("order_type") or "LIMIT").upper().strip()
    if order_type not in ("LIMIT", "MARKET"):
        raise HTTPException(status_code=400, detail="Order type must be LIMIT or MARKET.")
    limit_price = None
    if order_type == "LIMIT":
        try:
            limit_price = float(body.get("limit_price"))
            if not 0 < limit_price < 1_000_000:
                raise ValueError
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="Enter a valid positive limit price.")

    # Re-read the broker position immediately before preview; never trust browser quantity.
    snap = copy_trading.positions_snapshot("ALL")
    account_snapshot = next((a for a in snap.get("accounts", []) if a.get("key") == account), None)
    if not account_snapshot or account_snapshot.get("status") != "OK":
        raise HTTPException(status_code=409, detail="Selected account positions are unavailable; no preview created.")
    raw_position = next((p for p in account_snapshot.get("rows", [])
                         if str(p.get("trading_symbol") or p.get("tradingsymbol") or p.get("instrument_key") or p.get("instrument_token") or "") == symbol), None)
    if not raw_position:
        raise HTTPException(status_code=409, detail="This position is no longer open in the selected account. Refresh positions.")
    try:
        net_qty = int(float(raw_position.get("quantity", raw_position.get("net_quantity", 0)) or 0))
    except (TypeError, ValueError):
        net_qty = 0
    if net_qty == 0:
        raise HTTPException(status_code=409, detail="Position quantity is zero. Refresh positions.")
    parsed = _parse_option_position(raw_position)
    if not parsed:
        raise HTTPException(status_code=400, detail="Direct position trading currently supports identifiable NIFTY/BANKNIFTY option positions only.")
    try:
        sym, _, contracts, chain_rows = option_desk._chain(parsed["underlying"], parsed["expiry"])
        lot_size, meta = option_desk._lot_and_meta(contracts, parsed["expiry"], parsed["strike"], parsed["type"])
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Could not resolve the live contract: {exc}")
    max_lots = abs(net_qty) // lot_size
    if max_lots < 1 or lots > max_lots or abs(net_qty) % lot_size:
        raise HTTPException(status_code=400, detail=f"Requested lots exceed the open position. Available whole lots: {max_lots}.")
    matches = [r for r in chain_rows if abs(float(r.get("strike_price") or 0) - parsed["strike"]) < 0.001]
    if len(matches) != 1:
        raise HTTPException(status_code=409, detail="Contract is not uniquely available in the live option chain.")
    quote = option_desk._opt(matches[0], parsed["type"])
    if not quote.get("instrument_key"):
        raise HTTPException(status_code=409, detail="Live contract instrument key is missing.")
    action = "SELL" if net_qty > 0 else "BUY"  # reduce-only: close/reduce the existing net position
    qty = lots * lot_size
    quote_reference = float(quote["bid"] if action == "SELL" else quote["ask"])
    if quote_reference <= 0:
        raise HTTPException(status_code=409, detail="Executable bid/ask is unavailable; no preview created.")
    price = float(limit_price) if order_type == "LIMIT" else 0.0
    broker = "ZERODHA" if account == "ZERODHA" else "UPSTOX"
    product = str(raw_position.get("product") or ("NRML" if broker == "ZERODHA" else copy_trading.PRODUCT_UPSTOX_DEFAULT))
    payload = {
        "symbol": sym, "expiry": parsed["expiry"], "strike": parsed["strike"], "option_type": parsed["type"],
        "transaction_type": action, "quantity": qty, "upstox_quantity": qty,
        "instrument_key": quote["instrument_key"], "tradingsymbol": meta.get("trading_symbol") or meta.get("tradingsymbol") or symbol,
        "exchange": "NSE", "segment": "NSE_FO", "lot_size": lot_size,
        "tick_size": float(meta.get("tick_size") or 0.05), "limit_price": price, "order_type": order_type,
        "quote_reference_price": quote_reference, "bid": quote["bid"], "ask": quote["ask"], "ltp": quote["ltp"],
        "targets": [account], "execution_mode": "live", "close_position": True,
        "source_position_symbol": symbol, "source_position_quantity": net_qty,
        "product_upstox": product if broker == "UPSTOX" else os.getenv("MANUAL_UPSTOX_PRODUCT", copy_trading.PRODUCT_UPSTOX_DEFAULT),
        "product_zerodha": product if broker == "ZERODHA" else os.getenv("MANUAL_ZERODHA_PRODUCT", copy_trading.PRODUCT_KITE_DEFAULT),
    }
    pid = hashlib.sha256((WEB_CHAT_ID + datetime.now(IST).isoformat() + json.dumps(payload, sort_keys=True)).encode()).hexdigest()[:8].upper()
    created = datetime.now(IST); expires = created + timedelta(seconds=option_desk.PREVIEW_SECONDS)
    with _db() as conn:
        conn.execute("INSERT INTO option_trade_previews(preview_id,chat_id,payload,status,created_at,expires_at) VALUES(?,?,?,?,?,?)",
                     (pid, WEB_CHAT_ID, json.dumps(payload), "PREVIEW", created.isoformat(), expires.isoformat()))
    price_text = f"LIMIT ₹{price:.2f}" if order_type == "LIMIT" else "MARKET (broker executes at available price)"
    return {"preview_id": pid, "message": (f"REDUCE-ONLY POSITION ORDER PREVIEW {pid}\n{account} · {action} {symbol}\n"
            f"Size: {lots} lot(s) × {lot_size} = {qty} units\nOrder: {order_type} · {price_text}\n"
            f"Quote: bid ₹{quote['bid']:.2f} · ask ₹{quote['ask']:.2f} · LTP ₹{quote['ltp']:.2f}\n"
            f"Open net quantity: {net_qty} · This order can only reduce the selected position.\n"
            f"Preview expires: {expires.strftime('%H:%M:%S')} IST\nNo order has been placed. Explicit confirmation and all live broker/risk gates still apply.")}


@app.post("/api/positions/manual-realised", dependencies=[Depends(_auth), Depends(_write_guard)])
def save_manual_zerodha_realised(body: dict):
    """Save or replace today's manually reconciled Zerodha realised P&L."""
    try:
        amount = float(body.get("amount"))
        if not math.isfinite(amount) or abs(amount) > 1_000_000_000_000:
            raise ValueError
    except (TypeError, ValueError, OverflowError):
        raise HTTPException(status_code=400, detail="Enter a valid finite realised P&L amount.")
    note = str(body.get("note") or "").strip()[:240]
    trade_day = datetime.now(IST).date().isoformat()
    updated_at = datetime.now(IST).isoformat()
    with _db() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS manual_daily_realised_pnl(
            trade_date TEXT NOT NULL, account_key TEXT NOT NULL, amount REAL NOT NULL,
            note TEXT, updated_at TEXT NOT NULL,
            PRIMARY KEY(trade_date, account_key))""")
        c.execute("""INSERT INTO manual_daily_realised_pnl(trade_date,account_key,amount,note,updated_at)
            VALUES(?, 'ZERODHA', ?, ?, ?)
            ON CONFLICT(trade_date,account_key) DO UPDATE SET
            amount=excluded.amount,note=excluded.note,updated_at=excluded.updated_at""",
            (trade_day, amount, note, updated_at))
    return {"ok": True, "trade_date": trade_day, "account_key": "ZERODHA",
            "amount": amount, "note": note, "updated_at": updated_at,
            "message": "Today's manual Zerodha realised P&L was saved (replaces any earlier entry)."}


@app.get("/api/positions")
def positions(_: str = Depends(_auth)):
    snap = copy_trading.positions_snapshot("ALL")
    accounts = []
    all_accounts_ok = True
    combined_open = 0.0
    for acc in snap.get("accounts", []):
        rows = []
        account_pnl = 0.0
        pnl_complete = acc.get("status") == "OK"
        analysis_rows = snap.get("analyses", {}).get(acc.get("key"), {}).get("positions", [])
        for p in acc.get("rows", []):
            pnl = copy_trading._position_pnl(p)
            if pnl is None:
                pnl_complete = False
            else:
                account_pnl += float(pnl)
            symbol = p.get("trading_symbol") or p.get("tradingsymbol") or p.get("instrument_key") or p.get("instrument_token")
            quantity = p.get("quantity", p.get("net_quantity"))
            enriched = next((row for row in analysis_rows
                             if str(row.get("trading_symbol") or row.get("tradingsymbol") or row.get("symbol")
                                    or row.get("instrument_key") or "") == str(symbol)
                             and abs(float(row.get("_quantity", row.get("quantity", row.get("net_quantity", 0))) or 0)
                                     - float(quantity or 0)) < 1e-8), {})
            position_greeks = _position_greeks(enriched, quantity or 0)
            lot_size = _position_lot_size(symbol, p, enriched)
            lots = (float(quantity or 0) / lot_size) if lot_size else None
            rows.append({
                "symbol": symbol,
                "instrument_key": p.get("instrument_key"),
                "quantity": quantity,
                "lot_size": lot_size,
                "lots": round(lots, 4) if lots is not None else None,
                "average_price": p.get("average_price", p.get("buy_price")),
                "ltp": p.get("last_price", p.get("ltp")),
                "pnl": pnl,
                "product": p.get("product"),
                "position_greeks": position_greeks,
                "one_lot_greeks": _position_lot_greeks(enriched),
            })
        if not pnl_complete:
            all_accounts_ok = False
        else:
            combined_open += account_pnl
        accounts.append({"key": acc.get("key"), "label": acc.get("label"), "role": acc.get("role"),
                         "status": acc.get("status"), "error": acc.get("error"), "positions": rows,
                         "open_pnl": account_pnl if pnl_complete else None,
                         "pnl_complete": pnl_complete,
                         "greeks": snap.get("analyses", {}).get(acc.get("key"), {}).get("greeks")})

    # Closed / realised positions: fetch each account's day-position data
    # independently. This is read-only and does not interact with order routes.
    def _cp_num(value, default=0.0):
        try:
            return float(value) if value is not None and str(value).strip() != "" else default
        except (TypeError, ValueError):
            return default

    def _cp_normalize(items, source):
        output = []
        for item in items if isinstance(items, list) else []:
            if not isinstance(item, dict):
                continue
            net_qty = _cp_num(item.get("quantity", item.get("net_quantity")))
            buy_qty = _cp_num(item.get("buy_quantity"))
            sell_qty = _cp_num(item.get("sell_quantity"))
            realised = _cp_num(item.get("realised", item.get("realized_pnl", item.get("realised_pnl"))))
            total_pnl = _cp_num(item.get("pnl"))
            closed_evidence = ((buy_qty > 0 and sell_qty > 0)
                               or (net_qty == 0 and (buy_qty + sell_qty > 0 or total_pnl != 0)))
            if not closed_evidence and realised == 0:
                continue
            booked = realised if realised != 0 else (total_pnl if net_qty == 0 else 0.0)
            output.append({
                "symbol": item.get("trading_symbol") or item.get("tradingsymbol") or item.get("symbol") or "—",
                "exchange": item.get("exchange") or "—", "product": item.get("product") or "—",
                "buy_quantity": buy_qty if item.get("buy_quantity") is not None else None,
                "sell_quantity": sell_qty if item.get("sell_quantity") is not None else None,
                "buy_price": item.get("buy_price", item.get("average_buy_price")),
                "sell_price": item.get("sell_price", item.get("average_sell_price")),
                "net_quantity": net_qty, "realised_pnl": booked,
                "fully_closed": abs(net_qty) < 1e-9, "source": source,
            })
        return output

    def _cp_kite_tradebook_rows(trades):
        grouped = {}
        for trade in trades if isinstance(trades, list) else []:
            if not isinstance(trade, dict):
                continue
            symbol = trade.get("tradingsymbol") or trade.get("symbol")
            exchange = trade.get("exchange") or "—"
            product = trade.get("product") or "—"
            side = str(trade.get("transaction_type") or trade.get("side") or "").upper()
            qty = abs(_cp_num(trade.get("quantity")))
            price = _cp_num(trade.get("average_price", trade.get("price")))
            if not symbol or side not in ("BUY", "SELL") or qty <= 0 or price <= 0:
                continue
            grouped.setdefault((str(exchange), str(symbol), str(product)), []).append(
                {"side": side, "qty": qty, "price": price,
                 "ts": str(trade.get("exchange_timestamp") or trade.get("fill_timestamp") or trade.get("order_timestamp") or "")})
        result = []
        for (exchange, symbol, product), trades_for_symbol in grouped.items():
            trades_for_symbol.sort(key=lambda x: x["ts"])
            queue = []
            buy_qty = sell_qty = buy_value = sell_value = closed_qty = realised = 0.0
            for trade in trades_for_symbol:
                qty, price, side = trade["qty"], trade["price"], trade["side"]
                if side == "BUY":
                    buy_qty += qty; buy_value += qty * price; signed = qty
                else:
                    sell_qty += qty; sell_value += qty * price; signed = -qty
                remaining = abs(signed)
                while remaining > 1e-9 and queue and queue[0][0] * signed < 0:
                    lot_qty, lot_price = queue[0]
                    matched = min(abs(lot_qty), remaining)
                    realised += ((price - lot_price) if lot_qty > 0 else (lot_price - price)) * matched
                    closed_qty += matched
                    lot_qty -= matched if lot_qty > 0 else -matched
                    remaining -= matched
                    if abs(lot_qty) < 1e-9: queue.pop(0)
                    else: queue[0][0] = lot_qty
                if remaining > 1e-9: queue.append([remaining if signed > 0 else -remaining, price])
            if closed_qty <= 0: continue
            net_qty = buy_qty - sell_qty
            result.append({"symbol": symbol, "exchange": exchange, "product": product,
                "buy_quantity": buy_qty, "sell_quantity": sell_qty,
                "buy_price": buy_value / buy_qty if buy_qty else None,
                "sell_price": sell_value / sell_qty if sell_qty else None,
                "net_quantity": net_qty, "realised_pnl": realised,
                "fully_closed": abs(net_qty) < 1e-9, "source": "Kite tradebook FIFO estimate"})
        return result

    closed_positions_by_account = []
    upstox_tokens = {"MASTER": copy_trading.MASTER_TOKEN,
                     "UPSTOX": copy_trading.UPSTOX_FOLLOWER_TOKEN,
                     "UPSTOX2": copy_trading.UPSTOX_FOLLOWER2_TOKEN}
    for cfg in _account_config():
        key = cfg["key"]
        entry = {"key": key, "label": cfg["label"], "broker": cfg["broker"],
                 "status": "UNAVAILABLE", "rows": [], "source": None, "error": None}
        try:
            if cfg["broker"] == "Upstox":
                token = upstox_tokens.get(key)
                if not token: raise RuntimeError("Upstox access token is not configured for this account.")
                payload = copy_trading._upstox_request("GET", "/v2/portfolio/short-term-positions", token,
                                                       broker_label=f"UPSTOX_{key}")
                position_rows = payload if isinstance(payload, list) else (payload.get("data", []) if isinstance(payload, dict) else [])
                entry["rows"] = _cp_normalize(position_rows, "Upstox positions")
                entry["source"] = "Upstox short-term positions"
                entry["raw_rows"] = len(position_rows) if isinstance(position_rows, list) else 0
            else:
                kite_payload = copy_trading._kite_request("GET", "/portfolio/positions")
                if isinstance(kite_payload, dict) and isinstance(kite_payload.get("data"), dict):
                    kite_payload = kite_payload["data"]
                if not isinstance(kite_payload, dict) or not isinstance(kite_payload.get("day"), list):
                    raise RuntimeError("Kite positions response did not contain a day list.")
                day_rows = kite_payload["day"]
                entry["rows"] = _cp_normalize(day_rows, "Kite day positions")
                entry["source"] = "Kite day positions"
                entry["raw_rows"] = len(day_rows)
                try:
                    trades = copy_trading._kite_request("GET", "/trades")
                    tradebook_rows = _cp_kite_tradebook_rows(trades)
                    entry["tradebook_rows"] = len(trades) if isinstance(trades, list) else 0
                    existing = {(str(r.get("exchange")), str(r.get("symbol")), str(r.get("product"))) for r in entry["rows"]}
                    for trade_row in tradebook_rows:
                        k = (str(trade_row.get("exchange")), str(trade_row.get("symbol")), str(trade_row.get("product")))
                        if k not in existing:
                            entry["rows"].append(trade_row); existing.add(k)
                    if tradebook_rows: entry["source"] = "Kite day positions + tradebook reconciliation"
                    if not entry["rows"] and tradebook_rows: entry["source"] = "Kite tradebook FIFO estimate"
                except Exception as trade_exc:
                    entry["tradebook_error"] = f"{type(trade_exc).__name__}: {trade_exc}"
            entry["status"] = "OK"
        except Exception as exc:
            entry["status"] = "ERROR"
            entry["error"] = f"{type(exc).__name__}: {exc}"
        closed_positions_by_account.append(entry)

    combined = snap.get("combined", {})
    with _db() as c:
        realised = _realised_summary(c)
        trade_day = datetime.now(IST).date().isoformat()
        day_rows = [dict(r) for r in c.execute(
            "SELECT account_id,account_name,broker,segment,gross_pnl,charges,net_pnl,coverage_status,coverage_note,updated_at "
            "FROM daily_pnl WHERE trade_date=? ORDER BY account_name,segment", (trade_day,)).fetchall()] if _table_exists(c, "daily_pnl") else []
        manual_row = c.execute("SELECT amount,note,updated_at FROM manual_daily_realised_pnl WHERE trade_date=? AND account_key='ZERODHA'", (trade_day,)).fetchone() if _table_exists(c, "manual_daily_realised_pnl") else None
    manual_zerodha = dict(manual_row) if manual_row else None
    day_known = 0.0
    day_value_count = 0
    day_incomplete = not bool(day_rows)
    day_gross_only = False
    for row in day_rows:
        # Show broker-reported realised values even when the source cannot
        # reconcile charges. Previously only net_pnl was counted, making real
        # closed-position P&L appear as zero for gross-only broker rows.
        value = row.get("net_pnl") if row.get("net_pnl") is not None else row.get("gross_pnl")
        if value is not None:
            day_known += float(value)
            day_value_count += 1
        if row.get("net_pnl") is None:
            day_gross_only = True
        if row.get("net_pnl") is None or str(row.get("coverage_status") or "").upper() not in ("COMPLETE", "OK", "SUCCESS"):
            day_incomplete = True
    if manual_zerodha:
        manual_amount = float(manual_zerodha["amount"])
        day_known += manual_amount
        day_value_count += 1
        day_incomplete = day_incomplete or not bool(day_rows)
        # Add the manually reconciled Zerodha value once to the lifetime known total.
        if realised.get("known_net") is not None:
            realised["known_net"] = float(realised["known_net"]) + manual_amount
            realised["combined_net"] = realised["known_net"]
            realised["current_net"] = float(realised.get("current_net") or 0.0) + manual_amount
        else:
            realised["known_net"] = manual_amount
            realised["combined_net"] = manual_amount
            realised["current_net"] = manual_amount
        realised["note"] = str(realised.get("note") or "") + " Today's manually reconciled Zerodha P&L is included once."

    # If the daily capture table has no rows, use today's broker closed-position
    # detail as a fallback. Do not add it when daily_pnl already supplied values,
    # because that would double-count the same realised trades.
    closed_fallback_count = 0
    if day_value_count == 0:
        for account_entry in closed_positions_by_account:
            if account_entry.get("status") != "OK":
                continue
            for closed_row in account_entry.get("rows", []):
                value = closed_row.get("realised_pnl")
                if value is not None:
                    day_known += float(value)
                    day_value_count += 1
                    closed_fallback_count += 1
        if closed_fallback_count:
            day_incomplete = len([a for a in closed_positions_by_account if a.get("status") == "OK"]) < len(closed_positions_by_account)

    open_value = combined_open if all_accounts_ok and len(accounts) == 4 else None
    # Lifetime total = reconciled historical/current realised P&L + current open P&L.
    # Keep it unavailable if either component is unavailable; do not treat missing
    # realised history as zero.
    realised_known_value = realised.get("known_net")
    total_value = (float(realised_known_value) + float(open_value)) if realised_known_value is not None and open_value is not None else None
    total_complete = bool(total_value is not None and realised.get("complete", False) and all_accounts_ok and len(accounts) == 4)
    today_realised_value = day_known if day_value_count else None
    today_total_value = (float(today_realised_value) + float(open_value)) if today_realised_value is not None and open_value is not None else None
    today_total_complete = bool(today_total_value is not None and not day_incomplete and all_accounts_ok and len(accounts) == 4)
    today_total_note = ("Today's realised P&L + current open-position unrealised P&L. "
                        + ("Realised value uses closed-position detail fallback. " if closed_fallback_count else "")
                        + ("Partial coverage: check account status and daily capture. " if not today_total_complete else "Coverage complete based on returned broker data. ")
                        + "Broker-reported values may exclude charges where the source does not provide reconciled net P&L.")
    return {"updated_at": snap.get("updated_at"), "accounts": accounts,
            "closed_positions_by_account": closed_positions_by_account,
            "combined_open_pnl": open_value,
            "open_pnl_complete": all_accounts_ok and len(accounts) == 4,
            "daily_realised": {"trade_date": trade_day, "known_net": day_known if day_value_count else None,
                               "known_value": day_known if day_value_count else None,
                               "complete": bool(day_rows) and not day_incomplete, "gross_only": day_gross_only, "rows": day_rows,
                               "closed_positions_fallback_rows": closed_fallback_count,
                               "note": ("Today's realised P&L includes broker-reported closed-position values. "
                                        + ("Some account values are before charges; see coverage details. " if day_gross_only else "")
                                        + "A partial figure is shown when a broker cannot provide fully reconciled net P&L." )},
            "today_total_pnl": {"value": today_total_value, "complete": today_total_complete, "note": today_total_note},
            "total_pnl": {"value": total_value, "complete": total_complete,
                          "note": "Known realised P&L (historical imports plus non-overlapping daily captures) + current open-position P&L. Excludes charges not captured in source data."},
            "realised": realised,
            "manual_zerodha_realised": manual_zerodha,
            "combined_greeks": combined.get("greeks"), "greeks_complete": combined.get("greeks_complete", False),
            "combined_greeks_missing": combined.get("missing_greeks", []),
            "greeks_unavailable_accounts": combined.get("unavailable_accounts", [])}


def _as_float(value):
    try:
        return float(value) if value is not None and value != "" else None
    except (TypeError, ValueError):
        return None


def _upstox_margin_account(token, key):
    # V3 returns unified cash + pledged-collateral availability for all segments.
    data = copy_trading._upstox_request(
        "GET", "/v3/user/get-funds-and-margin", token,
        broker_label=f"UPSTOX_{key}")
    data = data if isinstance(data, dict) else {}
    available = data.get("available_to_trade") or {}
    cash = available.get("cash_available_to_trade") or {}
    pledge = available.get("pledge_available_to_trade") or {}
    cash_used = cash.get("margin_used") or {}
    pledge_used = pledge.get("margin_used") or {}
    used_parts = [_as_float(cash_used.get("total")), _as_float(pledge_used.get("total"))]
    used = sum(x for x in used_parts if x is not None) if any(x is not None for x in used_parts) else None
    return {
        "margin_available": _as_float(available.get("total")),
        "cash_available": _as_float(cash.get("total")),
        "margin_used": used,
        "pledge_available": _as_float(pledge.get("total")),
        "cash_margin_used": _as_float(cash_used.get("total")),
        "pledge_margin_used": _as_float(pledge_used.get("total")),
        "unsettled_profit_today": _as_float(((data.get("unavailable_to_trade") or {}).get("cash_unavailable_to_trade") or {}).get("unsettled_profit", {}).get("todays_profit")),
        "source": "Upstox Funds & Margin V3",
    }


def _zerodha_margin_account():
    data = copy_trading._kite_request("GET", "/user/margins")
    data = data if isinstance(data, dict) else {}
    segments = [v for v in (data.get("equity"), data.get("commodity")) if isinstance(v, dict) and v.get("enabled", True)]
    if not segments:
        raise RuntimeError("Zerodha returned no enabled margin segments.")
    def sum_segment(path):
        values = []
        for segment in segments:
            value = segment
            for part in path.split("."):
                value = value.get(part) if isinstance(value, dict) else None
            number = _as_float(value)
            if number is not None:
                values.append(number)
        return sum(values) if values else None
    return {
        "margin_available": sum_segment("net"),
        "cash_available": sum_segment("available.cash"),
        "margin_used": sum_segment("utilised.debits"),
        "pledge_available": sum_segment("available.collateral"),
        "cash_margin_used": None,
        "pledge_margin_used": None,
        "source": "Kite Connect User Margins",
        "segments": {name: {"margin_available": _as_float(row.get("net")),
                            "cash_available": _as_float((row.get("available") or {}).get("cash")),
                            "margin_used": _as_float((row.get("utilised") or {}).get("debits"))}
                     for name, row in ((k, data.get(k)) for k in ("equity", "commodity")) if isinstance(row, dict)},
    }


@app.get("/api/margins")
def account_margins(_: str = Depends(_auth)):
    specs = [
        ("MASTER", os.getenv("MASTER_UPSTOX_LABEL", "Rakesh — Upstox Master"), copy_trading.MASTER_TOKEN, "UPSTOX"),
        ("UPSTOX", os.getenv("FOLLOWER_UPSTOX_LABEL", "Yash — Upstox Follower 1"), copy_trading.UPSTOX_FOLLOWER_TOKEN, "UPSTOX"),
        ("UPSTOX2", os.getenv("FOLLOWER2_UPSTOX_LABEL", "Upstox Follower 2"), copy_trading.UPSTOX_FOLLOWER2_TOKEN, "UPSTOX"),
        ("ZERODHA", os.getenv("ZERODHA_ACCOUNT_LABEL", "Manisha — Zerodha"), None, "ZERODHA"),
    ]
    accounts = []
    for key, label, token, broker in specs:
        row = {"key": key, "label": label, "broker": broker, "status": "ERROR",
               "margin_available": None, "cash_available": None, "margin_used": None}
        try:
            if broker == "UPSTOX":
                if not token:
                    raise RuntimeError("Account access token is not configured.")
                row.update(_upstox_margin_account(token, key))
            else:
                if not (copy_trading.KITE_API_KEY and copy_trading.KITE_ACCESS_TOKEN):
                    raise RuntimeError("Zerodha API key/access token is not configured.")
                row.update(_zerodha_margin_account())
            row["status"] = "OK" if all(row.get(k) is not None for k in ("margin_available", "cash_available", "margin_used")) else "PARTIAL"
            if row["status"] != "OK":
                row["error"] = "Broker returned incomplete funds or margin fields; unavailable values are not estimated."
        except Exception as exc:
            row["error"] = str(exc)[:500]
        accounts.append(row)
    return {"accounts": accounts, "updated_at": datetime.now(IST).isoformat(),
            "note": "Live broker-reported balances. Cash available and total margin available are distinct; pledged collateral may contribute to total margin. Values are read-only and can change during market hours."}


@app.get("/api/broker-health")
def broker_health(_: str = Depends(_auth)):
    """Read-only per-account authentication and order-book connectivity checks."""
    specs = [
        ("MASTER", os.getenv("MASTER_UPSTOX_LABEL", "Rakesh — Upstox Master"), copy_trading.MASTER_TOKEN, "UPSTOX", "Master"),
        ("UPSTOX", os.getenv("FOLLOWER_UPSTOX_LABEL", "Yash — Upstox Follower 1"), copy_trading.UPSTOX_FOLLOWER_TOKEN, "UPSTOX", "Follower 1"),
        ("UPSTOX2", os.getenv("FOLLOWER2_UPSTOX_LABEL", "Garima — Upstox Follower 2"), copy_trading.UPSTOX_FOLLOWER2_TOKEN, "UPSTOX", "Follower 2"),
        ("ZERODHA", os.getenv("ZERODHA_ACCOUNT_LABEL", "Manisha — Zerodha"), None, "ZERODHA", "Follower 3"),
    ]
    results = []
    for key, label, token, broker, role in specs:
        configured = bool(token) if broker == "UPSTOX" else bool(copy_trading.KITE_API_KEY and copy_trading.KITE_ACCESS_TOKEN)
        row = {"key": key, "label": label, "broker": broker, "role": role,
               "configured": configured, "connection": "NOT_CONFIGURED" if not configured else "CHECKING",
               "profile_check": "NOT_RUN", "orderbook_check": "NOT_RUN",
               "latest_order_time": None, "latest_order_status": None, "latest_order_symbol": None,
               "order_count": None, "mapping_counts": [], "checked_at": datetime.now(IST).isoformat(), "error": None}
        if configured:
            try:
                if broker == "UPSTOX":
                    copy_trading._upstox_request("GET", "/v2/user/profile", token, broker_label=f"UPSTOX_{key}")
                else:
                    copy_trading._kite_request("GET", "/user/profile")
                row["profile_check"] = "OK"
                book = option_desk._account_order_book(key)
                orders_list = book if isinstance(book, list) else []
                row["orderbook_check"] = "OK"
                row["order_count"] = len(orders_list)
                if orders_list:
                    def _order_stamp(item):
                        return str(item.get("order_timestamp") or item.get("exchange_timestamp") or item.get("created_at") or "")
                    latest = max(orders_list, key=_order_stamp)
                    row["latest_order_time"] = _order_stamp(latest) or None
                    row["latest_order_status"] = latest.get("status")
                    row["latest_order_symbol"] = latest.get("trading_symbol") or latest.get("tradingsymbol") or latest.get("instrument_token")
                row["connection"] = "CONNECTED"
            except Exception as exc:
                row["connection"] = "FAILED"
                row["error"] = str(exc)[:350]
                if row["profile_check"] == "OK":
                    row["orderbook_check"] = "FAILED"
                else:
                    row["profile_check"] = "FAILED"
        results.append(row)
    try:
        with _db() as c:
            maps = c.execute("SELECT broker,status,COUNT(*) n FROM copy_mappings GROUP BY broker,status").fetchall()
        mapping_summary = [{"broker": x["broker"], "status": x["status"], "count": x["n"]} for x in maps]
    except Exception:
        mapping_summary = []
    return {"accounts": results, "mapping_summary": mapping_summary,
            "updated_at": datetime.now(IST).isoformat(),
            "live_gate": copy_trading.LIVE_ENABLED, "copy_mode": copy_trading.MODE.upper(),
            "note": "Connected means both broker profile authentication and read-only order-book access succeeded. This does not prove order placement permission or guarantee fills."}


@app.post("/api/copy/reconcile")
def reconcile_copy(_: str = Depends(_auth), __: None = Depends(_write_guard)):
    """Manually refresh statuses for known follower order IDs; never submits orders."""
    before = None
    with _db() as c:
        before = c.execute("SELECT COUNT(*) FROM copy_mappings WHERE status IN ('SUBMITTED','PARTIAL','OPEN','CANCEL_REQUESTED','PAPER') AND follower_order_id IS NOT NULL").fetchone()[0]
    copy_trading._reconcile(DB_PATH, lambda _message: None)
    with _db() as c:
        after = c.execute("SELECT COUNT(*) FROM copy_mappings WHERE status IN ('SUBMITTED','PARTIAL','OPEN','CANCEL_REQUESTED','PAPER') AND follower_order_id IS NOT NULL").fetchone()[0]
    return {"checked_orders": before, "still_open_or_pending": after,
            "updated_at": datetime.now(IST).isoformat(),
            "note": "Read-only broker order-status reconciliation completed. No new orders were submitted."}


@app.get("/api/orders")
def orders(_: str = Depends(_auth)):
    specs = [
        ("MASTER", "Rakesh — Upstox Master", copy_trading.MASTER_TOKEN, "UPSTOX"),
        ("UPSTOX", os.getenv("FOLLOWER_UPSTOX_LABEL", "Yash — Upstox Follower 1"), copy_trading.UPSTOX_FOLLOWER_TOKEN, "UPSTOX"),
        ("UPSTOX2", os.getenv("FOLLOWER2_UPSTOX_LABEL", "Upstox Follower 2"), copy_trading.UPSTOX_FOLLOWER2_TOKEN, "UPSTOX"),
        ("ZERODHA", os.getenv("ZERODHA_ACCOUNT_LABEL", "Manisha — Zerodha"), bool(copy_trading.KITE_API_KEY and copy_trading.KITE_ACCESS_TOKEN), "ZERODHA"),
    ]
    results = []
    for key, label, token_or_ready, broker in specs:
        if not token_or_ready:
            results.append({"key": key, "label": label, "status": "NOT_CONFIGURED", "orders": [], "error": "Credentials not configured"})
            continue
        try:
            book = option_desk._account_order_book(key)
            items = []
            for row in book if isinstance(book, list) else []:
                items.append({
                    "order_id": row.get("order_id"),
                    "symbol": row.get("trading_symbol") or row.get("tradingsymbol") or row.get("instrument_token"),
                    "side": row.get("transaction_type"),
                    "quantity": row.get("quantity"),
                    "filled": row.get("filled_quantity") or row.get("filled"),
                    "status": row.get("status"),
                    "price": row.get("price"),
                    "average_price": row.get("average_price"),
                    "timestamp": row.get("order_timestamp") or row.get("exchange_timestamp") or row.get("created_at"),
                    "order_type": row.get("order_type"),
                })
            results.append({"key": key, "label": label, "status": "OK", "orders": items[:30]})
        except Exception as exc:
            results.append({"key": key, "label": label, "status": "FAILED", "orders": [], "error": str(exc)})
    return {"accounts": results, "updated_at": datetime.now(IST).isoformat()}


@app.get("/api/paper/orders")
def paper_orders(limit: int = 100, _: str = Depends(_auth)):
    limit = max(1, min(int(limit), 500))
    with _db() as c:
        rows = c.execute("""SELECT paper_order_id,preview_id,account_key,broker,leg_index,
            symbol,expiry,strike,option_type,action,quantity,limit_price,status,created_at
            FROM manual_paper_orders ORDER BY created_at DESC, paper_order_id DESC LIMIT ?""", (limit,)).fetchall()
    return {"orders": [dict(x) for x in rows], "updated_at": datetime.now(IST).isoformat(),
            "note": "Paper ledger only. PAPER_ACCEPTED does not mean filled; no broker order was sent."}



# ---------------------------------------------------------------------------
# Upcoming market events — free official-source aggregation.
# Read-only calendar ingestion; no broker/order APIs are called here.
# ---------------------------------------------------------------------------
_EVENT_REFRESH_LOCK = threading.Lock()
_EVENT_REFRESH_THREAD = None
_EVENT_SOURCE_STATUS = {"checked_at": None, "sources": [], "last_error": None}

_EVENT_IMPACT_RULES = {
    "high": ("interest rate decision", "monetary policy", "fomc", "fed funds",
             "rbi monetary policy", "consumer price index", "cpi", "inflation",
             "pce price", "union budget", "budget statement", "gross domestic product",
             "gdp", "employment situation", "nonfarm payroll", "non-farm payroll"),
    "medium": ("pmi", "purchasing managers", "industrial production", "iip", "wpi",
               "trade balance", "unemployment", "retail sales", "producer price index",
               "ppi", "crude oil inventories", "opec", "bond auction", "minutes"),
}

_EVENT_SOURCES = {
    "BLS (US)": "https://www.bls.gov/schedule/news_release/bls.ics",
    "Federal Reserve": "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm",
    "RBI": "https://www.rbi.org.in/scripts/FS_Overview.aspx?fn=2752",
}


def _ensure_market_events_schema():
    with _db() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS market_events(
            event_key TEXT PRIMARY KEY, event_time TEXT, country TEXT, category TEXT,
            title TEXT NOT NULL, reference_period TEXT, actual TEXT, previous_value TEXT,
            forecast TEXT, importance INTEGER DEFAULT 1, impact_score INTEGER DEFAULT 0,
            impact_label TEXT DEFAULT 'LOW', currency TEXT, source TEXT,
            source_url TEXT, status TEXT DEFAULT 'SCHEDULED', updated_at TEXT NOT NULL,
            raw_json TEXT, time_known INTEGER DEFAULT 0)""")
        cols = {r[1] for r in c.execute("PRAGMA table_info(market_events)").fetchall()}
        if "time_known" not in cols:
            c.execute("ALTER TABLE market_events ADD COLUMN time_known INTEGER DEFAULT 0")
        c.execute("CREATE INDEX IF NOT EXISTS idx_market_events_time ON market_events(event_time)")


def _market_event_impact(row):
    title = str(row.get("title") or row.get("Event") or "").lower()
    category = str(row.get("category") or row.get("Category") or "").lower()
    country = str(row.get("country") or row.get("Country") or "").lower()
    text = f"{title} {category}"
    score = 35
    if any(term in text for term in _EVENT_IMPACT_RULES["high"]):
        score = 72
    elif any(term in text for term in _EVENT_IMPACT_RULES["medium"]):
        score = 52
    if country in ("india", "united states"):
        score += 8
    elif country in ("china", "euro area", "united kingdom", "japan"):
        score += 5
    score = max(0, min(100, score))
    return score, ("HIGH" if score >= 70 else "MEDIUM" if score >= 40 else "LOW")


def _event_record(title, event_dt, country, category, source, source_url,
                  time_known=False, reference_period=""):
    row = {"title": title, "country": country, "category": category}
    score, label = _market_event_impact(row)
    if event_dt.tzinfo is None:
        event_dt = event_dt.replace(tzinfo=IST)
    event_dt = event_dt.astimezone(IST)
    return {
        "event_time": event_dt.isoformat(timespec="minutes"), "country": country,
        "category": category, "title": title, "reference_period": reference_period,
        "actual": None, "previous_value": None, "forecast": None,
        "importance": 3 if label == "HIGH" else 2 if label == "MEDIUM" else 1,
        "impact_score": score, "impact_label": label, "currency": "",
        "source": source, "source_url": source_url, "status": "SCHEDULED",
        "time_known": 1 if time_known else 0,
    }


def _fetch_text(url, accept="text/plain, text/html, text/calendar, */*"):
    req = urllib.request.Request(url, headers={"User-Agent": "Finandata Market Events/1.0 (official calendar reader)", "Accept": accept})
    with urllib.request.urlopen(req, timeout=22) as response:
        return response.read().decode("utf-8", errors="replace")


def _parse_bls_ics(text):
    """Parse the official BLS iCalendar feed, including folded lines and TZID parameters."""
    rows = []
    eastern = ZoneInfo("America/New_York")
    # RFC 5545 line folding: continuation lines begin with one space or tab.
    unfolded = re.sub(r"\n[ \t]", "", str(text or "").replace("\r\n", "\n").replace("\r", "\n"))
    for block in re.findall(r"BEGIN:VEVENT(.*?)END:VEVENT", unfolded, flags=re.S | re.I):
        sm = re.search(r"^SUMMARY(?:;[^:]*)?:(.*)$", block, flags=re.M | re.I)
        dm = re.search(r"^DTSTART([^:]*)\s*:(\d{8}(?:T\d{6}Z?)?)$", block, flags=re.M | re.I)
        if not sm or not dm:
            continue
        title = sm.group(1).strip().replace(r"\,", ",").replace(r"\;", ";").replace(r"\n", " ")
        params, raw = dm.group(1), dm.group(2)
        tz_match = re.search(r"TZID=([^;]+)", params, flags=re.I)
        tzid = tz_match.group(1).strip('"') if tz_match else None
        try:
            if len(raw) == 8:
                dt = datetime.strptime(raw, "%Y%m%d").replace(tzinfo=IST)
                known = False
            elif raw.endswith("Z"):
                dt = datetime.strptime(raw, "%Y%m%dT%H%M%SZ").replace(tzinfo=ZoneInfo("UTC"))
                known = True
            else:
                dt = datetime.strptime(raw, "%Y%m%dT%H%M%S").replace(tzinfo=ZoneInfo(tzid) if tzid else eastern)
                known = True
            if dt.astimezone(IST).date() >= datetime.now(IST).date() - timedelta(days=1):
                rows.append(_event_record(title, dt, "United States", "Economic data", "BLS (US)", _EVENT_SOURCES["BLS (US)"], known))
        except Exception:
            continue
    return rows


def _parse_rbi_mpc(html):
    """Read RBI MPC schedule and the minutes release date from RBI's official page."""
    from bs4 import BeautifulSoup
    text = " ".join(BeautifulSoup(html, "html.parser").get_text(" ").split())
    rows = []
    pattern = re.compile(
        r"\b(January|February|March|April|May|June|July|August|September|October|November|December)\s+"
        r"(\d{1,2})(?:\s*,\s*(\d{1,2}))?(?:\s+and\s+(\d{1,2}))?\s*,?\s*(20\d{2})\b", re.I)
    seen = set()
    for m in pattern.finditer(text):
        month, d1, d2, d3, year = m.groups()
        around = text[max(0, m.start()-180):m.end()+180].lower()
        if "meeting" not in around and "monetary policy" not in around:
            continue
        last_day = int(d3 or d2 or d1)
        try:
            month_num = datetime.strptime(month, "%B").month
            final_day = datetime(int(year), month_num, last_day).date()
            if final_day in seen:
                continue
            seen.add(final_day)
            if final_day >= datetime.now(IST).date():
                dt = datetime.combine(final_day, datetime.min.time()).replace(tzinfo=IST)
                rows.append(_event_record("RBI Monetary Policy Committee decision (scheduled final day)", dt,
                    "India", "Central bank policy", "RBI", _EVENT_SOURCES["RBI"], False,
                    f"MPC meeting: {d1}" + (f"-{d3 or d2}" if (d3 or d2) else "") + f" {month} {year}"))
            # RBI states minutes are published at 5 PM on the 14th day after policy day.
            minutes_day = final_day + timedelta(days=14)
            if minutes_day >= datetime.now(IST).date():
                minutes_dt = datetime.combine(minutes_day, datetime.min.time()).replace(tzinfo=IST) + timedelta(hours=17)
                rows.append(_event_record("RBI MPC meeting minutes publication", minutes_dt,
                    "India", "Central bank policy", "RBI", _EVENT_SOURCES["RBI"], True,
                    f"Calculated as 14 days after policy day {final_day.isoformat()}, per RBI publication rule"))
        except ValueError:
            continue
    return rows


def _parse_fed_calendar(html):
    """Parse FOMC meeting dates and upcoming minutes from the Fed's official calendar."""
    from bs4 import BeautifulSoup
    text = " ".join(BeautifulSoup(html, "html.parser").get_text(" ").split())
    rows = []
    month_names = "January|February|March|April|May|June|July|August|September|October|November|December"
    # Standard calendar layout places the month label immediately before its day range.
    year_sections = list(re.finditer(r"\b(202[6-9])\s+FOMC Meetings\b", text, re.I))
    for idx, ym in enumerate(year_sections):
        year = int(ym.group(1))
        section_end = year_sections[idx + 1].start() if idx + 1 < len(year_sections) else min(len(text), ym.end() + 6000)
        segment = text[ym.end():section_end]
        for mm in re.finditer(rf"\b({month_names})\s+(\d{{1,2}})\s*[-–]\s*(\d{{1,2}})\b", segment, re.I):
            month, first, last = mm.groups()
            try:
                dt = datetime(year, datetime.strptime(month, "%B").month, int(last), 0, 0, tzinfo=IST)
                if dt.date() >= datetime.now(IST).date():
                    rows.append(_event_record("Federal Reserve FOMC rate decision (scheduled meeting final day)", dt,
                        "United States", "Central bank policy", "Federal Reserve", _EVENT_SOURCES["Federal Reserve"], False,
                        f"FOMC meeting: {month} {first}-{last}, {year}; decision time not specified here"))
            except ValueError:
                continue
    # The Fed page also lists near-term releases (e.g. minutes) outside the year tables.
    today = datetime.now(IST).date()
    upcoming = re.search(r"Upcoming Dates(.*?)(?:Recent Documents|Federal Open Market Committee|$)", text, re.I)
    if upcoming:
        section = upcoming.group(1)
        short_months = "January|February|March|April|May|June|July|August|September|October|November|December|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec"
        for mm in re.finditer(rf"\b({short_months})\.?\s+(\d{{1,2}})(?:\s*[-–]\s*\d{{1,2}})?\s+(.{{0,90}}?)(?=\b(?:{short_months})\.?\s+\d{{1,2}}|$)", section, re.I):
            month, day, desc = mm.groups()
            # The Fed's upcoming-dates widget commonly omits the year; infer the next occurrence only.
            year = today.year
            try:
                month_num = datetime.strptime(month[:3].title(), "%b").month
                event_day = datetime(year, month_num, int(day)).date()
                if event_day < today:
                    event_day = datetime(year + 1, event_day.month, event_day.day).date()
                if event_day < today or event_day > today + timedelta(days=180):
                    continue
                if "minute" not in desc.lower():
                    continue
                dt = datetime.combine(event_day, datetime.min.time()).replace(tzinfo=IST)
                rows.append(_event_record("Federal Reserve FOMC minutes publication", dt,
                    "United States", "Central bank policy", "Federal Reserve", _EVENT_SOURCES["Federal Reserve"], False,
                    "Publication date listed in the Fed's upcoming dates"))
            except ValueError:
                continue
    unique = {}
    for row in rows:
        unique[(row["event_time"], row["title"])] = row
    return list(unique.values())

def _refresh_market_events(days_ahead=90):
    today = datetime.now(IST).date()
    end = today + timedelta(days=max(7, min(int(days_ahead), 180)))
    sources, all_rows = [], []
    adapters = [
        ("BLS (US)", lambda: _parse_bls_ics(_fetch_text(_EVENT_SOURCES["BLS (US)"], "text/calendar"))),
        ("Federal Reserve", lambda: _parse_fed_calendar(_fetch_text(_EVENT_SOURCES["Federal Reserve"]))),
        ("RBI", lambda: _parse_rbi_mpc(_fetch_text(_EVENT_SOURCES["RBI"]))),
    ]
    for name, fetcher in adapters:
        try:
            rows = fetcher()
            rows = [r for r in rows if today <= datetime.fromisoformat(r["event_time"]).date() <= end]
            all_rows.extend(rows)
            sources.append({"source": name, "status": "OK", "events": len(rows), "message": ("Events extracted" if rows else "Source responded, but no upcoming events were extracted; check parser/source page."), "url": _EVENT_SOURCES[name]})
        except Exception as exc:
            sources.append({"source": name, "status": "ERROR", "events": 0, "url": _EVENT_SOURCES[name], "error": str(exc)[:180]})
    updated = datetime.now(IST).isoformat(timespec="seconds")
    saved = 0
    with _db() as c:
        for row in all_rows:
            key_material = "|".join((row["event_time"], row["country"].lower(), row["title"].lower(), row["source"]))
            event_key = hashlib.sha256(key_material.encode("utf-8")).hexdigest()
            c.execute("""INSERT INTO market_events(event_key,event_time,country,category,title,reference_period,
                actual,previous_value,forecast,importance,impact_score,impact_label,currency,source,source_url,status,updated_at,raw_json,time_known)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(event_key) DO UPDATE SET event_time=excluded.event_time,source_url=excluded.source_url,
                impact_score=excluded.impact_score,impact_label=excluded.impact_label,updated_at=excluded.updated_at,
                raw_json=excluded.raw_json,time_known=excluded.time_known""",
                (event_key,row["event_time"],row["country"],row["category"],row["title"],row["reference_period"],
                 None,None,None,row["importance"],row["impact_score"],row["impact_label"],row["currency"],row["source"],
                 row["source_url"],row["status"],updated,json.dumps(row,ensure_ascii=False),row["time_known"]))
            saved += 1
        # Remove stale events only from these official-source adapters.
        c.execute("DELETE FROM market_events WHERE event_time < ? AND source IN ('BLS (US)','Federal Reserve','RBI')",
                  ((today-timedelta(days=7)).isoformat(),))
    _EVENT_SOURCE_STATUS.update({"checked_at": updated, "sources": sources,
                                 "last_error": "; ".join(x.get("error", "") for x in sources if x.get("error")) or None})
    if not all_rows and all(x["status"] == "ERROR" for x in sources):
        raise RuntimeError("All official calendar sources failed: " + (_EVENT_SOURCE_STATUS["last_error"] or "unknown error"))
    return {"saved": saved, "from": today.isoformat(), "to": end.isoformat(), "updated_at": updated, "sources": sources}


def _market_event_refresh_loop():
    time.sleep(20)
    while True:
        try:
            if _EVENT_REFRESH_LOCK.acquire(blocking=False):
                try:
                    _refresh_market_events(90)
                finally:
                    _EVENT_REFRESH_LOCK.release()
        except Exception as exc:
            _EVENT_SOURCE_STATUS["last_error"] = str(exc)[:240]
        time.sleep(6 * 60 * 60)


@app.get("/api/events")
def market_events(days: int = 45, impact: str = "all", country: str = "all", _: str = Depends(_auth)):
    _ensure_market_events_schema()
    days = max(1, min(int(days), 180))
    impact = impact.upper().strip()
    if impact not in ("ALL", "HIGH", "MEDIUM", "LOW"):
        raise HTTPException(status_code=400, detail="impact must be all, high, medium or low.")
    cutoff = datetime.now(IST).date().isoformat()
    end = (datetime.now(IST).date() + timedelta(days=days)).isoformat()
    where = "substr(event_time,1,10) BETWEEN ? AND ?"
    params = [cutoff, end]
    if impact != "ALL":
        where += " AND impact_label=?"; params.append(impact)
    if country.lower().strip() not in ("", "all"):
        where += " AND LOWER(country)=LOWER(?)"; params.append(country.strip())
    with _db() as c:
        rows = c.execute(f"SELECT event_key,event_time,country,category,title,reference_period,actual,previous_value,forecast,importance,impact_score,impact_label,currency,source,source_url,status,updated_at,time_known FROM market_events WHERE {where} ORDER BY event_time ASC, impact_score DESC LIMIT 500", params).fetchall()
        meta = c.execute("SELECT MAX(updated_at) AS updated_at,COUNT(*) AS total FROM market_events").fetchone()
    return {"events": [dict(row) for row in rows], "count": len(rows), "total_stored": int(meta["total"] or 0),
            "updated_at": _EVENT_SOURCE_STATUS.get("checked_at") or meta["updated_at"], "days": days,
            "configured": True, "sources": _EVENT_SOURCE_STATUS.get("sources", []),
            "note": "Free official calendars: BLS, Federal Reserve and RBI. Event impact is a Finandata heuristic, not a directional forecast. Dates without an official release time are shown as Time TBA. Source coverage is not exhaustive; verify important events with the issuing institution."}


@app.get("/api/customer/events")
def customer_market_events(days: int = 45, impact: str = "all", country: str = "all", _: dict = Depends(_customer_auth)):
    """Read-only, customer-safe view of the official-source economic event calendar."""
    _ensure_market_events_schema()
    days = max(1, min(int(days), 180))
    impact = impact.upper().strip()
    if impact not in ("ALL", "HIGH", "MEDIUM", "LOW"):
        raise HTTPException(status_code=400, detail="impact must be all, high, medium or low.")
    cutoff = datetime.now(IST).date().isoformat()
    end = (datetime.now(IST).date() + timedelta(days=days)).isoformat()
    where = "substr(event_time,1,10) BETWEEN ? AND ?"
    params = [cutoff, end]
    if impact != "ALL":
        where += " AND impact_label=?"; params.append(impact)
    if country.lower().strip() not in ("", "all"):
        where += " AND LOWER(country)=LOWER(?)"; params.append(country.strip())
    with _db() as c:
        rows = c.execute(f"SELECT event_key,event_time,country,category,title,reference_period,actual,previous_value,forecast,importance,impact_score,impact_label,currency,source,source_url,status,updated_at,time_known FROM market_events WHERE {where} ORDER BY event_time ASC, impact_score DESC LIMIT 500", params).fetchall()
        meta = c.execute("SELECT MAX(updated_at) AS updated_at,COUNT(*) AS total FROM market_events").fetchone()
    return {"events": [dict(row) for row in rows], "count": len(rows), "total_stored": int(meta["total"] or 0),
            "updated_at": _EVENT_SOURCE_STATUS.get("checked_at") or meta["updated_at"], "days": days,
            "configured": True, "sources": _EVENT_SOURCE_STATUS.get("sources", []),
            "note": "Official-source coverage currently includes BLS (US), Federal Reserve and RBI. This is not an exhaustive India/global economic calendar. Impact labels are Finandata heuristics, not directional forecasts. Dates without an official release time are shown as Time TBA."}


@app.post("/api/events/refresh", dependencies=[Depends(_write_guard)])
def refresh_market_events(_: str = Depends(_auth)):
    _ensure_market_events_schema()
    if not _EVENT_REFRESH_LOCK.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="Calendar refresh is already running. Please wait and retry.")
    try:
        result = _refresh_market_events(90)
        return {"ok": True, **result}
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)[:300])
    finally:
        _EVENT_REFRESH_LOCK.release()

@app.get("/api/news")
def news(limit: int = 100, sort: str = "latest", hours: int = 48, scope: str = "all", _: str = Depends(_auth)):
    _ensure_news_epoch_schema()
    limit = max(1, min(int(limit), 200))
    sort = sort.lower().strip()
    scope = scope.lower().strip()
    hours = max(1, min(int(hours), 168))
    if sort not in ("latest", "oldest", "importance"):
        raise HTTPException(status_code=400, detail="sort must be latest, oldest or importance.")
    if scope not in ("all", "india", "global"):
        raise HTTPException(status_code=400, detail="scope must be all, india or global.")
    _ensure_news_summaries(min(limit, 20))
    cutoff = datetime.now(IST).timestamp() - hours * 3600
    where = "published_epoch >= ?"
    params = [cutoff]
    if scope == "india":
        where += " AND (LOWER(COALESCE(category,'')) LIKE '%india%' OR LOWER(COALESCE(category,'')) LIKE 'nse%' OR LOWER(COALESCE(category,'')) LIKE 'rbi%')"
    elif scope == "global":
        where += " AND (LOWER(COALESCE(category,'')) LIKE '%global%' OR LOWER(COALESCE(category,'')) LIKE '%world%' OR LOWER(COALESCE(category,'')) LIKE '%macro%' OR LOWER(COALESCE(category,'')) LIKE '%financial markets%' OR LOWER(COALESCE(category,'')) LIKE '%bbc / business%' OR LOWER(COALESCE(category,'')) LIKE '%cnbc%')"
    chronological = "COALESCE(published_epoch,0)"
    if sort == "oldest":
        order = f"{chronological} ASC, rowid ASC"
    elif sort == "importance":
        order = f"CASE UPPER(COALESCE(importance,'')) WHEN 'HIGH' THEN 3 WHEN 'MEDIUM' THEN 2 WHEN 'LOW' THEN 1 ELSE 0 END DESC, {chronological} DESC, rowid DESC"
    else:
        order = f"{chronological} DESC, rowid DESC"
    with _db() as c:
        rows = c.execute(f"SELECT published,published_epoch,collected_at,title,category,source,summary,sentiment_label,market_impact,impact_direction,importance,impact_reason,article_status,COALESCE(resolved_url,link) AS link FROM news WHERE {where} ORDER BY {order} LIMIT ?", (*params, limit)).fetchall()
        health = c.execute("SELECT source,status,checked_at,items_seen,error FROM news_source_health ORDER BY source").fetchall()
        last_check = c.execute("SELECT MAX(checked_at) FROM news_source_health").fetchone()[0]
        counts = c.execute("SELECT SUM(CASE WHEN published_epoch>=? THEN 1 ELSE 0 END) AS m15, SUM(CASE WHEN published_epoch>=? THEN 1 ELSE 0 END) AS h1, SUM(CASE WHEN published_epoch>=? THEN 1 ELSE 0 END) AS h24 FROM news",
                           (datetime.now(IST).timestamp()-900, datetime.now(IST).timestamp()-3600, datetime.now(IST).timestamp()-86400)).fetchone()
    items = []
    current_epoch = datetime.now(IST).timestamp()
    for row in rows:
        item = dict(row)
        epoch = item.get("published_epoch")
        item["age_minutes"] = max(0, int((current_epoch-float(epoch))/60)) if epoch is not None else None
        items.append(item)
    latest_item = min(items, key=lambda x: x.get("age_minutes") if x.get("age_minutes") is not None else float("inf")) if items else None
    freshness = {
        "window_hours": hours, "latest_published_at": latest_item.get("published") if latest_item else None,
        "latest_age_minutes": latest_item.get("age_minutes") if latest_item else None,
        "within_15m": int(counts["m15"] or 0), "within_1h": int(counts["h1"] or 0),
        "within_24h": int(counts["h24"] or 0), "last_source_check": last_check,
        "server_time": datetime.now(IST).isoformat(),
    }
    return {"items": items, "sources": [dict(x) for x in health], "sort": sort,
            "scope": scope, "hours": hours, "freshness": freshness}


@app.post("/api/trades/preview", dependencies=[Depends(_auth), Depends(_write_guard)])
def trade_preview(body: dict):
    instruction = str(body.get("instruction") or "")
    expiry = str(body.get("expiry") or "")
    targets = body.get("targets")
    if not isinstance(targets, list) or not targets:
        raise HTTPException(status_code=400, detail="Select at least one target account explicitly.")
    execution_mode = str(body.get("execution_mode") or "paper").lower()
    if execution_mode not in ("paper", "live"):
        raise HTTPException(status_code=400, detail="Execution mode must be paper or live.")
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", expiry):
        raise HTTPException(status_code=400, detail="Choose an expiry before creating an order preview.")
    try:
        parsed = option_desk.parse_instruction(instruction)
        option_desk.set_expiry(DB_PATH, WEB_CHAT_ID, parsed["symbol"], expiry)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    try:
        order_type = str(body.get("order_type") or "LIMIT").strip().upper()
        if order_type not in ("LIMIT", "MARKET"):
            raise ValueError("Order type must be LIMIT or MARKET.")
        # A MARKET order has no limit price. Ignore any stale/hidden value a
        # browser may submit and never route it through LIMIT-price validation.
        raw_limit_price = body.get("limit_price") if order_type == "LIMIT" else None
        limit_price = None if raw_limit_price in (None, "") else float(raw_limit_price)
        result = option_desk.create_preview(
            DB_PATH, WEB_CHAT_ID, instruction,
            targets=targets, execution_mode=execution_mode,
            limit_price=limit_price, order_type=order_type
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    match = re.search(r"PREVIEW\s+([A-F0-9]{8})", result)
    return {"preview_id": match.group(1) if match else None, "message": result}


@app.post("/api/delta/preview")
def delta_preview_deprecated(_: dict, __: str = Depends(_auth)):
    raise HTTPException(status_code=410, detail="The old delta order-preview route is retired. Use the read-only /api/strategy/preview endpoint; Strategy Lab cannot create or submit orders.")


@app.post("/api/trades/confirm", dependencies=[Depends(_auth), Depends(_write_guard)])
def trade_confirm(body: dict):
    preview_id = str(body.get("preview_id") or "").upper()
    if not re.fullmatch(r"[A-F0-9]{8}", preview_id):
        raise HTTPException(status_code=400, detail="Invalid preview ID.")
    try:
        # Position-tab orders are reduce-only. Reconcile the live position again at confirmation
        # so a stale preview cannot accidentally reverse a position that has since changed.
        with _db() as conn:
            preview_row = conn.execute("SELECT payload FROM option_trade_previews WHERE preview_id=? AND chat_id=?", (preview_id, WEB_CHAT_ID)).fetchone()
        if preview_row:
            preview_payload = json.loads(preview_row["payload"])
            if preview_payload.get("close_position"):
                account = (preview_payload.get("targets") or [None])[0]
                snap = copy_trading.positions_snapshot("ALL")
                acc = next((a for a in snap.get("accounts", []) if a.get("key") == account), None)
                current = next((p for p in (acc or {}).get("rows", [])
                                if str(p.get("trading_symbol") or p.get("tradingsymbol") or p.get("instrument_key") or p.get("instrument_token") or "") == preview_payload.get("source_position_symbol")), None)
                current_qty = float((current or {}).get("quantity", (current or {}).get("net_quantity", 0)) or 0)
                original_qty = float(preview_payload.get("source_position_quantity") or 0)
                order_qty = float(preview_payload.get("quantity") or 0)
                if not current or current_qty == 0 or current_qty * original_qty <= 0 or abs(current_qty) < order_qty:
                    raise RuntimeError("The open position changed after preview. Refresh Positions and create a new order preview; no order was submitted.")
        result = option_desk.confirm_web(DB_PATH, WEB_CHAT_ID, preview_id, kill_switch=_kill_switch_on())
    except Exception as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return {"result": result}


@app.post("/api/trades/continue", dependencies=[Depends(_auth), Depends(_write_guard)])
def trade_continue(body: dict):
    preview_id = str(body.get("preview_id") or "").upper()
    if not re.fullmatch(r"[A-F0-9]{8}", preview_id):
        raise HTTPException(status_code=400, detail="Invalid preview ID.")
    try:
        result = option_desk.continue_delta_trade(DB_PATH, WEB_CHAT_ID, preview_id, kill_switch=_kill_switch_on(), web_authorized=True)
    except Exception as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return {"result": result}


@app.post("/api/emergency-stop", dependencies=[Depends(_auth), Depends(_write_guard)])
def emergency_stop():
    copy_trading._set_setting(DB_PATH, "copy_kill", "1")
    risk_engine.set_setting(DB_PATH, "risk_lock", "1")
    risk_engine.audit(DB_PATH, "CRITICAL", "WEB_TERMINAL_EMERGENCY_STOP", {"time": datetime.now(IST).isoformat()})
    return {"ok": True, "message": "Emergency stop enabled: copy trading and risk lock are ON. Manual order confirmation is blocked by the risk lock."}


def start_background(db_path: str | None = None):
    """Start Uvicorn in a daemon thread; Render serves this same worker as a web service."""
    global DB_PATH
    if db_path:
        DB_PATH = db_path
    global _EVENT_REFRESH_THREAD
    if _EVENT_REFRESH_THREAD is None or not _EVENT_REFRESH_THREAD.is_alive():
        _EVENT_REFRESH_THREAD = threading.Thread(target=_market_event_refresh_loop, name="finandata-market-events", daemon=True)
        _EVENT_REFRESH_THREAD.start()
    import uvicorn
    port = int(os.getenv("PORT", "10000"))
    config = uvicorn.Config(app, host="0.0.0.0", port=port, log_level=os.getenv("LOG_LEVEL", "info").lower(), access_log=False)
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, name="finandata-web-ui", daemon=True)
    thread.start()
    return thread



_EQUITY_LOCK = threading.RLock()
_EQUITY_INSTRUMENT_LOAD_LOCK = threading.Lock()
_NIFTY500_LOAD_LOCK = threading.Lock()

_EQUITY_CACHE = {"universe_at": 0.0, "universe": [], "nifty500_at": 0.0, "nifty500": [], "scan": {}, "stock": {}, "chart": {}, "fundamentals": {}, "intelligence": {}}

_EQUITY_SEED = [
 "RELIANCE","HDFCBANK","ICICIBANK","SBIN","INFY","TCS","BHARTIARTL","ITC","LT","AXISBANK",
 "KOTAKBANK","BAJFINANCE","BAJAJFINSV","HINDUNILVR","MARUTI","SUNPHARMA","TITAN","TATAMOTORS",
 "TATASTEEL","NTPC","POWERGRID","ONGC","COALINDIA","ADANIPORTS","ADANIENT","JSWSTEEL","HCLTECH",
 "WIPRO","TECHM","ULTRACEMCO","ASIANPAINT","NESTLEIND","M&M","TATACONSUM","INDUSINDBK",
 "HINDALCO","GRASIM","DRREDDY","CIPLA","DIVISLAB","APOLLOHOSP","EICHERMOT","HEROMOTOCO",
 "BAJAJ-AUTO","TVSMOTOR","TRENT","BEL","HAL","IRFC","RECLTD","PFC","DLF","GODREJPROP",
 "PIDILITIND","DABUR","BRITANNIA","SBILIFE","HDFCLIFE","SHRIRAMFIN","CHOLAFIN","BANKBARODA",
 "PNB","CANBK","IDFCFIRSTB","FEDERALBNK","INDHOTEL","JINDALSTEL","VEDL","SAIL","IOC","BPCL",
 "HINDPETRO","PETRONET","GAIL","DMART","ZOMATO","ETERNAL","PAYTM","POLICYBZR","NYKAA",
 "IRCTC","CONCOR","INDIGO","LODHA","VOLTAS","CROMPTON","HAVELLS","POLYCAB","DIXON","MAXHEALTH"
]

_EQUITY_SECTORS = {
 "RELIANCE":"Energy","ONGC":"Energy","COALINDIA":"Energy","NTPC":"Utilities","POWERGRID":"Utilities",
 "TCS":"Technology","INFY":"Technology","HCLTECH":"Technology","WIPRO":"Technology","TECHM":"Technology",
 "HDFCBANK":"Financial Services","ICICIBANK":"Financial Services","SBIN":"Financial Services",
 "AXISBANK":"Financial Services","KOTAKBANK":"Financial Services","BAJFINANCE":"Financial Services",
 "BAJAJFINSV":"Financial Services","SHRIRAMFIN":"Financial Services","CHOLAFIN":"Financial Services",
 "HINDUNILVR":"Consumer Defensive","ITC":"Consumer Defensive","NESTLEIND":"Consumer Defensive",
 "BRITANNIA":"Consumer Defensive","DABUR":"Consumer Defensive","TATACONSUM":"Consumer Defensive",
 "MARUTI":"Consumer Cyclical","TATAMOTORS":"Consumer Cyclical","M&M":"Consumer Cyclical",
 "TITAN":"Consumer Cyclical","TRENT":"Consumer Cyclical","DMART":"Consumer Defensive",
 "SUNPHARMA":"Healthcare","DRREDDY":"Healthcare","CIPLA":"Healthcare","DIVISLAB":"Healthcare",
 "APOLLOHOSP":"Healthcare","MAXHEALTH":"Healthcare","LT":"Industrials","BEL":"Industrials",
 "HAL":"Industrials","ADANIPORTS":"Industrials","ULTRACEMCO":"Basic Materials","TATASTEEL":"Basic Materials",
 "JSWSTEEL":"Basic Materials","HINDALCO":"Basic Materials","GRASIM":"Basic Materials","VEDL":"Basic Materials",
 "ASIANPAINT":"Basic Materials","PIDILITIND":"Basic Materials","DLF":"Real Estate","GODREJPROP":"Real Estate",
 "LODHA":"Real Estate","BHARTIARTL":"Communication Services","ZOMATO":"Consumer Cyclical",
 "ETERNAL":"Consumer Cyclical","INDIGO":"Industrials","IRCTC":"Consumer Cyclical"
}

def _equity_fetch_json(url, timeout=10):
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/122 Safari/537.36",
        "Accept": "application/json,text/plain,*/*", "Accept-Language": "en-IN,en;q=0.9",
        "Connection": "close"})
    last = None
    for host_url in (url,):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as response:
                return json.loads(response.read().decode("utf-8", "replace"))
        except Exception as exc:
            last = exc
    raise RuntimeError(f"Market-data request failed: {type(last).__name__}: {str(last)[:180]}")

def _equity_universe(force=False):
    now = time.time()
    with _EQUITY_LOCK:
        if _EQUITY_CACHE["universe"] and not force and now - _EQUITY_CACHE["universe_at"] < 86400:
            return list(_EQUITY_CACHE["universe"])
    urls = [
        "https://archives.nseindia.com/content/equities/EQUITY_L.csv",
        "https://nsearchives.nseindia.com/content/equities/EQUITY_L.csv"
    ]
    rows = []
    for url in urls:
        try:
            req = urllib.request.Request(url, headers={"User-Agent":"Mozilla/5.0 Finandata/10.0","Accept":"text/csv,*/*","Referer":"https://www.nseindia.com/"})
            with urllib.request.urlopen(req, timeout=5) as r:
                raw = r.read().decode("utf-8-sig", "replace")
            reader = csv.DictReader(raw.splitlines())
            for row in reader:
                symbol = str(row.get("SYMBOL") or row.get("Symbol") or "").strip().upper()
                series = str(row.get(" SERIES") or row.get("SERIES") or row.get(" Series") or "EQ").strip().upper()
                name = str(row.get(" NAME OF COMPANY") or row.get("NAME OF COMPANY") or row.get(" COMPANY NAME") or symbol).strip()
                isin = str(row.get(" ISIN NUMBER") or row.get("ISIN NUMBER") or row.get(" ISIN") or "").strip().upper()
                face_value = row.get(" FACE VALUE") or row.get("FACE VALUE") or row.get(" PAID UP VALUE") or row.get("PAID UP VALUE")
                try: face_value = float(str(face_value).replace(",", "").strip()) if face_value not in (None, "") else None
                except (TypeError, ValueError): face_value = None
                if symbol and re.fullmatch(r"[A-Z0-9&._-]{1,30}", symbol) and series in ("EQ","BE","BZ"):
                    rows.append({"symbol":symbol,"name":name,"series":series,"isin":isin or None,"face_value":face_value,"sector":_EQUITY_SECTORS.get(symbol,"Unclassified")})
            if rows: break
        except Exception:
            continue
    if not rows:
        # Keep the search page useful during an NSE archive outage, but disclose
        # that this is a fallback list rather than a complete exchange master.
        rows = [{"symbol":s,"name":s,"series":"EQ","sector":_EQUITY_SECTORS.get(s,"Unclassified")} for s in _EQUITY_SEED]
    unique = {x["symbol"]:x for x in rows}
    result = sorted(unique.values(), key=lambda x:x["symbol"])
    with _EQUITY_LOCK:
        if result:
            _EQUITY_CACHE.update({"universe":result,"universe_at":now})
        elif _EQUITY_CACHE["universe"]:
            result = list(_EQUITY_CACHE["universe"])
    return result

def _equity_upstox_instrument(symbol):
    """Load the large NSE instrument master once, even during concurrent scans."""
    now = time.time()
    with _EQUITY_LOCK:
        cached = _EQUITY_CACHE.get("instruments")
        if cached and now - cached[0] < 86400:
            return cached[1].get(symbol)
    # Without this lock, every scanner worker can download/decompress the full
    # instrument master simultaneously when the cache is cold.
    with _EQUITY_INSTRUMENT_LOAD_LOCK:
        now = time.time()
        with _EQUITY_LOCK:
            cached = _EQUITY_CACHE.get("instruments")
            if cached and now - cached[0] < 86400:
                return cached[1].get(symbol)
        url = "https://assets.upstox.com/market-quote/instruments/exchange/NSE.json.gz"
        req = urllib.request.Request(url, headers={"User-Agent": "Finandata/10.0 equity-research"})
        with urllib.request.urlopen(req, timeout=8) as response:
            raw = gzip.decompress(response.read())
        data = json.loads(raw.decode("utf-8", "replace"))
        rows = data if isinstance(data, list) else data.get("data", [])
        mapped = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            ts = str(row.get("trading_symbol") or row.get("tradingsymbol") or "").upper()
            seg = str(row.get("segment") or "").upper()
            typ = str(row.get("instrument_type") or "").upper()
            if ts and row.get("instrument_key") and (seg == "NSE_EQ" or typ in ("EQ", "EQUITY")):
                mapped[ts] = row
        with _EQUITY_LOCK:
            _EQUITY_CACHE["instruments"] = (now, mapped)
        return mapped.get(symbol)

def _equity_upstox_chart(symbol, range_value="1y"):
    import main as market_service
    instrument=_equity_upstox_instrument(symbol)
    if not instrument: raise RuntimeError("Upstox NSE equity instrument was not found")
    key=instrument["instrument_key"]
    end=datetime.now(IST).date()
    start=end-timedelta(days=370 if range_value=="1y" else 190)
    encoded=urllib.parse.quote(key,safe="")
    path=f"/v3/historical-candle/{encoded}/days/1/{end.isoformat()}/{start.isoformat()}"
    payload=market_service.up_get(path, timeout=5)
    raw=payload.get("candles",[]) if isinstance(payload,dict) else []
    rows=[]
    for row in reversed(raw):
        try:
            stamp=row[0]
            if isinstance(stamp,(int,float)): dt=datetime.fromtimestamp(float(stamp)/1000,IST)
            else: dt=datetime.fromisoformat(str(stamp).replace("Z","+00:00")).astimezone(IST)
            rows.append({"date":dt.date().isoformat(),"time":dt.isoformat(),"open":float(row[1]),
                "high":float(row[2]),"low":float(row[3]),"close":float(row[4]),"volume":float(row[5] or 0)})
        except (IndexError,TypeError,ValueError,OverflowError): continue
    if len(rows)<2: raise RuntimeError("Upstox returned fewer than two daily candles")
    return {"candles":rows,"meta":{"currency":"INR","fullExchangeName":"NSE"},
        "last_price":rows[-1]["close"],"previous_close":rows[-2]["close"],
        "source":"Upstox historical daily candles"}

def _equity_daily_data_fresh(payload, max_age_days=7):
    """Reject historical price payloads whose latest daily candle is too old.

    A scan timestamp must never make stale market candles appear current. Seven
    calendar days allows weekends and short exchange holidays while rejecting
    materially outdated feeds. The candle date, not the fetch time, is used.
    """
    try:
        candles = payload.get("candles") or []
        if not candles:
            return False, None, "No daily candles returned"
        raw_date = candles[-1].get("date")
        if not raw_date:
            raw_time = candles[-1].get("time")
            if raw_time:
                raw_date = datetime.fromisoformat(str(raw_time).replace("Z", "+00:00")).astimezone(IST).date().isoformat()
        candle_date = date.fromisoformat(str(raw_date)[:10]) if raw_date else None
        if candle_date is None:
            return False, None, "Latest candle has no usable date"
        today = datetime.now(IST).date()
        age_days = (today - candle_date).days
        if age_days < -1:
            return False, candle_date, f"Latest candle date {candle_date} is unexpectedly in the future"
        if age_days > max_age_days:
            return False, candle_date, f"Stale daily candles: latest session {candle_date} is {age_days} calendar days old"
        return True, candle_date, None
    except Exception as exc:
        return False, None, f"Could not validate latest candle date: {type(exc).__name__}"


def _equity_chart(symbol, range_value="1y", force=False):
    """Fetch and cache daily OHLCV so scanner and research reuse one price request."""
    symbol = str(symbol or "").upper().strip()
    cache_key = f"{symbol}:{range_value}"
    now = time.time()
    with _EQUITY_LOCK:
        cached = _EQUITY_CACHE.setdefault("chart", {}).get(cache_key)
        if cached and not force and now - cached[0] < 900:
            fresh, _, _ = _equity_daily_data_fresh(cached[1])
            if fresh:
                return cached[1]

    ticker = urllib.parse.quote(symbol + ".NS", safe="")
    errors = []
    for host in ("query1.finance.yahoo.com", "query2.finance.yahoo.com"):
        url = f"https://{host}/v8/finance/chart/{ticker}?range={range_value}&interval=1d&events=div%2Csplits"
        try:
            payload = _equity_fetch_json(url, timeout=4)
            chart = payload.get("chart") or {}
            if chart.get("error"):
                raise RuntimeError(str(chart["error"])[:140])
            result = (chart.get("result") or [None])[0]
            if not result:
                raise RuntimeError("No chart result returned")
            stamps = result.get("timestamp") or []
            quote = ((result.get("indicators") or {}).get("quote") or [{}])[0]
            rows = []
            for i, ts in enumerate(stamps):
                vals = {k: (quote.get(k) or [None] * len(stamps))[i] for k in ("open", "high", "low", "close", "volume")}
                if vals["close"] is None:
                    continue
                try:
                    dt = datetime.fromtimestamp(int(ts), IST)
                    rows.append({"date": dt.date().isoformat(), "time": dt.isoformat(),
                        "open": float(vals["open"] or vals["close"]), "high": float(vals["high"] or vals["close"]),
                        "low": float(vals["low"] or vals["close"]), "close": float(vals["close"]),
                        "volume": float(vals["volume"] or 0)})
                except (TypeError, ValueError, OverflowError, IndexError):
                    continue
            if len(rows) < 2:
                raise RuntimeError("Insufficient daily candles returned")
            meta = result.get("meta") or {}
            result_payload = {"candles": rows, "meta": meta,
                "last_price": meta.get("regularMarketPrice") or rows[-1]["close"],
                "previous_close": meta.get("chartPreviousClose") or rows[-2]["close"],
                "source": "Yahoo Finance chart · delayed/indicative"}
            fresh, candle_date, freshness_error = _equity_daily_data_fresh(result_payload)
            if not fresh:
                raise RuntimeError(freshness_error or "Yahoo Finance daily candles are stale")
            result_payload["as_of"] = candle_date.isoformat()
            with _EQUITY_LOCK:
                _EQUITY_CACHE.setdefault("chart", {})[cache_key] = (time.time(), result_payload)
            return result_payload
        except Exception as exc:
            errors.append(f"{host}: {type(exc).__name__}: {str(exc)[:100]}")

    try:
        result_payload = _equity_upstox_chart(symbol, range_value)
        fresh, candle_date, freshness_error = _equity_daily_data_fresh(result_payload)
        if not fresh:
            raise RuntimeError(freshness_error or "Upstox daily candles are stale")
        result_payload["as_of"] = candle_date.isoformat()
        with _EQUITY_LOCK:
            _EQUITY_CACHE.setdefault("chart", {})[cache_key] = (time.time(), result_payload)
        return result_payload
    except Exception as exc:
        errors.append(f"Upstox fallback: {type(exc).__name__}: {str(exc)[:120]}")

    # Fail closed rather than returning stale prices as current research.
    raise RuntimeError("; ".join(errors))

def _equity_rsi(values, period=14):
    if len(values)<=period: return None
    gains=[]; losses=[]
    for a,b in zip(values[-period-1:-1],values[-period:]):
        d=b-a; gains.append(max(d,0)); losses.append(max(-d,0))
    ag=sum(gains)/period; al=sum(losses)/period
    if al==0: return 100.0 if ag>0 else 50.0
    return 100-(100/(1+ag/al))

def _equity_ema(values, period):
    if len(values)<period: return None
    k=2/(period+1); value=sum(values[:period])/period
    for x in values[period:]: value=x*k+value*(1-k)
    return value

def _equity_indicators(candles):
    closes=[float(x["close"]) for x in candles if x.get("close") is not None]
    highs=[float(x["high"]) for x in candles if x.get("high") is not None]
    lows=[float(x["low"]) for x in candles if x.get("low") is not None]
    vols=[float(x.get("volume") or 0) for x in candles]
    n=len(closes)
    if n<2: return {}
    def sma(period): return sum(closes[-period:])/period if n>=period else None
    ema={p:_equity_ema(closes,p) for p in (9,20,50,100,200)}
    rsi=_equity_rsi(closes,14)
    ema12=_equity_ema(closes,12); ema26=_equity_ema(closes,26)
    # MACD signal is computed from the complete EMA12-EMA26 sequence.
    macd_series=[]
    if n>=35:
        e12=sum(closes[:12])/12; e26=sum(closes[:26])/26; k12=2/13; k26=2/27
        for i,x in enumerate(closes):
            if i>=11: e12=x*k12+e12*(1-k12) if i>11 else e12
            if i>=25: e26=x*k26+e26*(1-k26) if i>25 else e26
            if i>=25: macd_series.append(e12-e26)
    macd=macd_series[-1] if macd_series else (ema12-ema26 if ema12 is not None and ema26 is not None else None)
    signal=_equity_ema(macd_series,9) if len(macd_series)>=9 else None
    tr=[]
    for i in range(1,n):
        tr.append(max(highs[i]-lows[i],abs(highs[i]-closes[i-1]),abs(lows[i]-closes[i-1])))
    atr=sum(tr[-14:])/14 if len(tr)>=14 else (sum(tr)/len(tr) if tr else None)
    avgvol=sum(vols[-20:])/min(20,len(vols)) if vols else 0
    high52=max(highs[-min(252,len(highs)):]); low52=min(lows[-min(252,len(lows)):])
    typical=[(float(x["high"])+float(x["low"])+float(x["close"]))/3 for x in candles]
    vol20=sum(vols[-20:]); vwap20=(sum(typical[-20+i]*vols[-20+i] for i in range(min(20,len(vols))))/vol20) if vol20>0 else None
    return {
      "sma20":sma(20),"sma50":sma(50),"sma100":sma(100),"sma200":sma(200),
      "ema9":ema[9],"ema20":ema[20],"ema50":ema[50],"ema200":ema[200],
      "rsi14":rsi,"macd":macd,"macd_signal":signal,"macd_histogram":(macd-signal if macd is not None and signal is not None else None),
      "atr14":atr,"atr_pct":(atr/closes[-1]*100 if atr and closes[-1] else None),
      "relative_volume20":(vols[-1]/avgvol if avgvol>0 else None),
      "volume_sma20":avgvol,"vwap20":vwap20,"high_52w":high52,"low_52w":low52,
      "return_1d":(closes[-1]/closes[-2]-1)*100 if n>=2 and closes[-2] else None,
      "return_1w":(closes[-1]/closes[-6]-1)*100 if n>=6 and closes[-6] else None,
      "return_1m":(closes[-1]/closes[-22]-1)*100 if n>=22 and closes[-22] else None,
      "return_3m":(closes[-1]/closes[-64]-1)*100 if n>=64 and closes[-64] else None,
      "return_6m":(closes[-1]/closes[-127]-1)*100 if n>=127 and closes[-127] else None,
      "trend":"Bullish" if ema[20] and ema[50] and closes[-1]>ema[20]>ema[50] else "Bearish" if ema[20] and ema[50] and closes[-1]<ema[20]<ema[50] else "Mixed",
      "bars_used":n
    }

def _equity_upstox_fundamentals(symbol, last_price=None):
    """Read-only company fundamentals from Upstox's official ISIN-based API."""
    instrument = _equity_upstox_instrument(symbol)
    universe_row = next((x for x in _equity_universe() if x.get("symbol") == symbol), {})
    isin = str((instrument or {}).get("isin") or (instrument or {}).get("ISIN") or universe_row.get("isin") or "").strip().upper()
    if not isin:
        raise RuntimeError("ISIN not present in Upstox instrument master or NSE equity directory")
    face_value = (instrument or {}).get("face_value") or universe_row.get("face_value")
    import main as market_service

    endpoint_errors = []
    def get(endpoint, query=""):
        path = f"/v2/fundamentals/{urllib.parse.quote(isin, safe='')}/{endpoint}"
        if query:
            path += "?" + query
        try:
            return market_service.up_get(path, timeout=5)
        except Exception as exc:
            endpoint_errors.append(f"{endpoint}: {type(exc).__name__}: {str(exc)[:130]}")
            return {} if endpoint != "key-ratios" else []

    # These endpoints are read-only company-data APIs; no order or portfolio API is used.
    profile = get("profile") or {}
    ratios = get("key-ratios") or []
    income = get("income-statement", "type=consolidated&time_period=yearly&fs=true") or {}
    balance = get("balance-sheet", "type=consolidated&fs=true") or {}
    cashflow = get("cash-flow", "type=consolidated&fs=true") or {}
    if not any((profile, ratios, income, balance, cashflow)):
        raise RuntimeError("All Upstox fundamentals endpoints returned no data" + ("; " + "; ".join(endpoint_errors) if endpoint_errors else ""))

    def number(value):
        if value is None: return None
        try:
            if isinstance(value, str):
                value = value.replace(",", "").replace("%", "").strip()
            return float(value)
        except (TypeError, ValueError):
            return None

    ratio_map = {}
    for item in ratios if isinstance(ratios, list) else []:
        if isinstance(item, dict):
            ratio_map[str(item.get("name") or "").strip().upper()] = number(item.get("company_value"))

    def statement_rows(payload):
        rows = payload.get("full_statement") or []
        out = []
        for row in rows:
            if not isinstance(row, dict): continue
            label = str(row.get("particular") or "").strip()
            hist = row.get("history") or []
            if not label or not isinstance(hist, list): continue
            vals = {}
            for h in hist:
                if isinstance(h, dict) and h.get("period"):
                    vals[str(h["period"])] = number(h.get("value"))
            out.append((label, vals))
        return out

    def find_line(rows, *needles):
        normalized = [(label, vals, re.sub(r"[^a-z0-9]+", " ", label.lower()).strip()) for label, vals in rows]
        wanted = [re.sub(r"[^a-z0-9]+", " ", n.lower()).strip() for n in needles]
        # Prefer exact line-item labels to avoid matching "non-current assets" as "current assets".
        for needle in wanted:
            for label, vals, low in normalized:
                if low == needle:
                    return label, vals
        for needle in wanted:
            for label, vals, low in normalized:
                if needle and needle in low:
                    if needle.startswith("current ") and ("non current " in low or low.startswith("non current ")):
                        continue
                    return label, vals
        return None, {}

    def first_history(payload, category):
        for item in payload.get("income_statement", []) if isinstance(payload, dict) else []:
            if str(item.get("category", "")).lower() == category:
                return item.get("history") or []
        return []

    income_rows = statement_rows(income)
    balance_rows = statement_rows(balance)
    cash_rows = statement_rows(cashflow)
    rev_hist = first_history(income, "revenue")
    op_hist = first_history(income, "operating_profit")
    profit_hist = first_history(income, "net_profit")
    latest_rev = number(rev_hist[0].get("value")) if rev_hist else None
    latest_op = number(op_hist[0].get("value")) if op_hist else None
    latest_profit = number(profit_hist[0].get("value")) if profit_hist else None
    rev_growth = number(str(rev_hist[0].get("change", "")).replace("%", ""))/100 if rev_hist and rev_hist[0].get("change") else None
    earnings_growth = number(str(profit_hist[0].get("change", "")).replace("%", ""))/100 if profit_hist and profit_hist[0].get("change") else None

    _, share_capital_values = find_line(balance_rows, "equity share capital", "share capital")
    market_cap = None
    if share_capital_values and face_value and last_price:
        share_capital_crore = next(iter(share_capital_values.values()), None)
        if share_capital_crore is not None:
            # Share capital (INR crore) / face value gives shares in crore.
            market_cap = (share_capital_crore / float(face_value)) * float(last_price) * 10000000

    eps_label, eps_values = find_line(income_rows, "eps basic", "earnings per share basic", "basic earnings per share")
    eps = next(iter(eps_values.values()), None) if eps_values else None
    if eps is None:
        eps_label, eps_values = find_line(income_rows, "eps diluted", "earnings per share diluted", "diluted earnings per share")
        eps = next(iter(eps_values.values()), None) if eps_values else None

    _, cash_values = find_line(cash_rows, "cash flow from operations", "net cash from operating activities", "cash generated from operations")
    _, capex_values = find_line(cash_rows, "capital expenditure", "purchase of property plant and equipment", "purchase of fixed assets", "payments for property plant and equipment", "purchase of property plant equipment")
    free_cash_flow = None
    if cash_values and capex_values:
        period = next(iter(cash_values), None)
        operating_cash = cash_values.get(period) if period else None
        capex = capex_values.get(period) if period else None
        if operating_cash is not None and capex is not None:
            # FCF = operating cash flow less capital expenditure; capex is normally reported as a negative outflow.
            free_cash_flow = operating_cash + capex if capex < 0 else operating_cash - capex

    # Net movement in cash during the reported period (INR crore in Upstox statements).
    _, net_cash_values = find_line(
        cash_rows,
        "net increase decrease in cash and cash equivalents",
        "net increase decrease in cash",
        "net change in cash and cash equivalents",
        "net cash flow"
    )
    net_cash_flow = next(iter(net_cash_values.values()), None) if net_cash_values else None

    _, current_assets = find_line(balance_rows, "current assets", "total current assets")
    _, current_liabilities = find_line(balance_rows, "current liabilities", "total current liabilities")
    current_ratio = None
    if current_assets and current_liabilities:
        period = next(iter(current_assets), None)
        ca = current_assets.get(period) if period else None
        cl = current_liabilities.get(period) if period else None
        if ca is not None and cl not in (None, 0): current_ratio = ca / cl

    _, debt_values = find_line(balance_rows, "total borrowings", "borrowings", "total debt")
    _, equity_values = find_line(balance_rows, "total equity", "equity attributable to owners", "shareholders funds")
    debt_to_equity = None
    if debt_values and equity_values:
        period = next(iter(debt_values), None)
        debt = debt_values.get(period) if period else None
        equity = equity_values.get(period) if period else None
        if debt is not None and equity not in (None, 0): debt_to_equity = debt / equity

    def to_period_rows(rows):
        periods = []
        all_periods = []
        for _, vals in rows:
            for period in vals:
                if period not in all_periods: all_periods.append(period)
        for period in all_periods:
            item = {"period": period}
            for label, vals in rows:
                if period in vals:
                    # Keep the reported unit explicit; Upstox statements are in INR crore.
                    item[label] = {"raw": vals[period], "fmt": (f"{vals[period]:,.2f} Cr" if vals[period] is not None else "—")}
            periods.append(item)
        return periods

    def ratio_fraction(key):
        value = ratio_map.get(key)
        return value / 100.0 if value is not None else None

    pb = ratio_map.get("P/B")
    book_value = (float(last_price) / pb) if pb and last_price else None
    profile_data = profile if isinstance(profile, dict) else {}
    return {
        "sector": profile_data.get("sector"),
        "industry": None,
        "business_summary": profile_data.get("company_profile"),
        "market_cap": market_cap,  # computed from reported share capital, face value and latest market price
        "trailing_pe": ratio_map.get("P/E"),
        "forward_pe": None,
        "price_to_book": pb,
        "eps": eps,
        "book_value": book_value,
        "dividend_yield": None,
        "beta": None,
        "revenue": latest_rev * 10000000 if latest_rev is not None else None,
        "profit_after_tax": latest_profit * 10000000 if latest_profit is not None else None,
        "revenue_growth": rev_growth,
        "earnings_growth": earnings_growth,
        "net_cash_flow": net_cash_flow * 10000000 if net_cash_flow is not None else None,
        "gross_margin": None,
        "operating_margin": (latest_op/latest_rev if latest_op is not None and latest_rev else None),
        "profit_margin": (latest_profit/latest_rev if latest_profit is not None and latest_rev else None),
        "roe": ratio_fraction("ROE"),
        "roa": ratio_fraction("ROA"),
        "debt_to_equity": debt_to_equity,
        "current_ratio": current_ratio,
        "free_cash_flow": free_cash_flow * 10000000 if free_cash_flow is not None else None,
        "financial_statements": {
            "incomeStatementHistory": to_period_rows(income_rows),
            "balanceSheetHistory": to_period_rows(balance_rows),
            "cashflowStatementHistory": to_period_rows(cash_rows),
        },
        "provider": "Upstox Company Fundamentals API",
        "source": "Upstox Company Fundamentals API · exchange/company-reported statements and key ratios",
        "statement_type": "Consolidated",
        "financial_period": (rev_hist[0].get("period") if rev_hist else None),
        "missing_fields_note": "Forward P/E, dividend yield, beta and gross margin are not supplied by the selected Upstox fundamentals endpoints. Company market cap is calculated only when reported share capital and face value are both available.",
        "provider_error": "; ".join(endpoint_errors) if endpoint_errors else None,
    }

def _equity_fundamentals(symbol, last_price=None):
    errors = []
    try:
        result = _equity_upstox_fundamentals(symbol, last_price)
        # Yahoo is a secondary fill-only source for fields not exposed by Upstox.
        yahoo = _equity_yahoo_fundamentals(symbol)
        yahoo_filled = []
        for key, value in yahoo.items():
            if key not in result or result.get(key) in (None, "", [], {}):
                if key not in ("source", "provider", "provider_status", "provider_error") and value not in (None, "", [], {}):
                    result[key] = value
                    yahoo_filled.append(key)
        result["source"] = "Upstox Company Fundamentals API" + (" · selected missing fields supplemented by Yahoo Finance" if yahoo_filled else "")
        result["provider_status"] = "Upstox fundamentals available"
        return result
    except Exception as exc:
        errors.append(f"Upstox: {type(exc).__name__}: {str(exc)[:180]}")
    try:
        result = _equity_yahoo_fundamentals(symbol)
        has_values = any(result.get(k) not in (None, "", [], {}) for k in ("market_cap", "trailing_pe", "forward_pe", "eps", "revenue", "roe", "roa"))
        result["provider_status"] = "Yahoo Finance fallback" if has_values else "Yahoo Finance returned no fundamentals"
        result["provider_error"] = "; ".join(errors)
        return result
    except Exception as exc:
        errors.append(f"Yahoo: {type(exc).__name__}: {str(exc)[:180]}")
    return {"source": "No fundamentals provider returned data", "provider_status": "Unavailable",
            "provider_error": "; ".join(errors),
            "note": "Price history is available separately. Fundamentals were not estimated."}

def _equity_yahoo_fundamentals(symbol):
    modules="price,summaryDetail,defaultKeyStatistics,financialData,assetProfile,incomeStatementHistory,balanceSheetHistory,cashflowStatementHistory"
    for host in ("query1.finance.yahoo.com", "query2.finance.yahoo.com"):
        try:
            data=_equity_fetch_json(f"https://{host}/v10/finance/quoteSummary/{urllib.parse.quote(symbol+'.NS',safe='')}?modules={modules}",timeout=9)
            result=((data.get("quoteSummary") or {}).get("result") or [None])[0]
            if not result: continue
            def val(module,key):
                obj=((result.get(module) or {}).get(key) or {})
                return obj.get("raw",obj.get("fmt"))
            profile=result.get("assetProfile") or {}
            return {
              "sector":profile.get("sector"),"industry":profile.get("industry"),"business_summary":profile.get("longBusinessSummary"),
              "market_cap":val("price","marketCap"),"trailing_pe":val("summaryDetail","trailingPE"),
              "forward_pe":val("summaryDetail","forwardPE"),"price_to_book":val("defaultKeyStatistics","priceToBook"),
              "eps":val("defaultKeyStatistics","trailingEps"),"book_value":val("defaultKeyStatistics","bookValue"),
              "dividend_yield":val("summaryDetail","dividendYield"),"beta":val("defaultKeyStatistics","beta"),
              "revenue":val("financialData","totalRevenue"),"revenue_growth":val("financialData","revenueGrowth"),
              "profit_after_tax":val("defaultKeyStatistics","netIncomeToCommon"),
              "earnings_growth":val("financialData","earningsGrowth"),"net_cash_flow":None,"gross_margin":val("financialData","grossMargins"),
              "operating_margin":val("financialData","operatingMargins"),"profit_margin":val("financialData","profitMargins"),
              "roe":val("financialData","returnOnEquity"),"roa":val("financialData","returnOnAssets"),
              "debt_to_equity":val("financialData","debtToEquity"),"current_ratio":val("financialData","currentRatio"),
              "free_cash_flow":val("financialData","freeCashflow"),
              "financial_statements":{k:(next((v for v in (result.get(k) or {}).values() if isinstance(v,list)),[]) if isinstance(result.get(k),dict) else (result.get(k) if isinstance(result.get(k),list) else [])) for k in ("incomeStatementHistory","balanceSheetHistory","cashflowStatementHistory")},
              "provider":"Yahoo Finance", "source":"Yahoo Finance quoteSummary; coverage varies by company"
            }
        except Exception:
            continue
    return {"provider": "Yahoo Finance", "source": "Yahoo Finance quoteSummary returned no usable fundamentals"}


# Official NIFTY 500 constituent directory for Equity Research autocomplete.
def _equity_nifty500_universe(force=False):
    now = time.time()
    with _EQUITY_LOCK:
        cached = list(_EQUITY_CACHE.get("nifty500") or [])
        cached_at = float(_EQUITY_CACHE.get("nifty500_at") or 0)
        if cached and not force and now - cached_at < 21600:
            return cached, "Nifty Indices official NIFTY 500 constituent CSV", cached_at
    with _NIFTY500_LOAD_LOCK:
        with _EQUITY_LOCK:
            cached = list(_EQUITY_CACHE.get("nifty500") or [])
            cached_at = float(_EQUITY_CACHE.get("nifty500_at") or 0)
            if cached and not force and now - cached_at < 21600:
                return cached, "Nifty Indices official NIFTY 500 constituent CSV", cached_at
        urls = (
            "https://www.niftyindices.com/IndexConstituent/ind_nifty500list.csv",
            "https://niftyindices.com/IndexConstituent/ind_nifty500list.csv",
        )
        last_error = None
        for url in urls:
            try:
                req = urllib.request.Request(url, headers={
                    "User-Agent": "Mozilla/5.0 Finandata Equity Research",
                    "Accept": "text/csv,*/*",
                    "Referer": "https://www.niftyindices.com/",
                    "Connection": "close",
                })
                with urllib.request.urlopen(req, timeout=8) as response:
                    raw = response.read().decode("utf-8-sig", "replace")
                reader = csv.DictReader(raw.splitlines())
                parsed = []
                for row in reader:
                    clean = {str(k or "").strip().lower(): str(v or "").strip() for k, v in row.items()}
                    symbol = (clean.get("symbol") or clean.get("ticker") or "").upper()
                    name = clean.get("company name") or clean.get("companyname") or clean.get("name") or symbol
                    sector = clean.get("industry") or clean.get("sector") or "Unclassified"
                    series = (clean.get("series") or "EQ").upper()
                    isin = clean.get("isin code") or clean.get("isin") or ""
                    if symbol and re.fullmatch(r"[A-Z0-9&._-]{1,30}", symbol):
                        parsed.append({"symbol": symbol, "name": name, "sector": sector, "series": series, "isin": isin or None, "index": "NIFTY 500"})
                unique = {x["symbol"]: x for x in parsed}
                rows = sorted(unique.values(), key=lambda x: x["symbol"])
                # Avoid silently presenting an incomplete/incorrect file as NIFTY 500.
                if not 450 <= len(rows) <= 550:
                    raise RuntimeError(f"Unexpected NIFTY 500 constituent count: {len(rows)}")
                with _EQUITY_LOCK:
                    _EQUITY_CACHE.update({"nifty500": rows, "nifty500_at": now})
                return rows, "Nifty Indices official NIFTY 500 constituent CSV", now
            except Exception as exc:
                last_error = exc
        if cached:
            return cached, "Cached Nifty Indices official NIFTY 500 constituent CSV (refresh unavailable)", cached_at
        raise HTTPException(status_code=503, detail=f"NIFTY 500 directory is temporarily unavailable from Nifty Indices: {str(last_error)[:180] if last_error else 'source unavailable'}")


# Equity Research — shared read-only scanner for Admin and Customer workspaces.
@app.get("/api/customer/equity/nifty500")
def customer_equity_nifty500(q: str = "", limit: int = 500, _: dict = Depends(_customer_auth)):
    rows, source, as_of = _equity_nifty500_universe()
    query = str(q or "").strip().casefold()
    if query:
        rows = [x for x in rows if query in x.get("symbol", "").casefold() or query in x.get("name", "").casefold() or query in x.get("sector", "").casefold()]
    cap = max(1, min(int(limit), 500))
    return {"count": len(rows), "source": source, "as_of": datetime.fromtimestamp(as_of, IST).isoformat() if as_of else None, "rows": rows[:cap]}

@app.get("/api/customer/equity/universe")
def customer_equity_universe(q: str = "", limit: int = 150, _: dict = Depends(_customer_auth)):
    rows=_equity_universe()
    q=str(q or "").strip().upper()
    if q: rows=[x for x in rows if q in x.get("symbol","") or q in x.get("name","").upper()]
    return {"count":len(rows[:max(1,min(int(limit),500))]),"source":"NSE equity master" if len(_equity_universe())>len(_EQUITY_SEED) else "Fallback symbol directory; NSE master temporarily unavailable","rows":rows[:max(1,min(int(limit),500))]}

@app.get("/api/customer/equity/stock/{symbol}")
def customer_equity_stock(symbol: str, _: dict = Depends(_customer_auth)):
    symbol=str(symbol or "").upper().strip()
    universe={x["symbol"]:x for x in _equity_universe()}
    if symbol not in universe: raise HTTPException(status_code=404,detail="Symbol was not found in the available NSE equity directory.")
    key=symbol
    now=time.time()
    with _EQUITY_LOCK:
        cached=_EQUITY_CACHE["stock"].get(key)
        if cached and now-cached[0]<900: return cached[1]
    try:
        chart=_equity_chart(symbol,"1y"); candles=chart["candles"]
        tech=_equity_indicators(candles)
        fundamentals=_equity_fundamentals(symbol,chart.get("last_price") or candles[-1]["close"])
        intelligence = _equity_intelligence_score({**tech, "last_price": chart.get("last_price")}, fundamentals)
        payload={"symbol":symbol,"name":universe[symbol].get("name",symbol),"sector":universe[symbol].get("sector","Unclassified"),"last_price":chart.get("last_price"),"previous_close":chart.get("previous_close"),"change_pct":((chart.get("last_price")/chart.get("previous_close")-1)*100 if chart.get("last_price") and chart.get("previous_close") else None),"candles":candles[-260:],"technicals":tech,"fundamentals":fundamentals,"intelligence":intelligence,"source":chart.get("source"),"as_of":candles[-1].get("time")}
        with _EQUITY_LOCK: _EQUITY_CACHE["stock"][key]=(now,payload)
        return payload
    except Exception as exc: raise HTTPException(status_code=502,detail=f"Stock research unavailable: {str(exc)[:260]}")

def _equity_trade_plan(last_price, ema20, atr14, trend, period="next_day"):
    """Indicative long-only research levels using EMA 20 and ATR."""
    try:
        price, ema, atr = float(last_price), float(ema20), float(atr14)
    except (TypeError, ValueError):
        return {"entry_low": None, "entry_high": None, "target_1": None,
                "target_2": None, "stop_loss": None, "setup_status": "Unavailable",
                "setup_note": "EMA 20 or ATR data is unavailable."}
    if price <= 0 or ema <= 0 or atr <= 0:
        return {"entry_low": None, "entry_high": None, "target_1": None,
                "target_2": None, "stop_loss": None, "setup_status": "Unavailable",
                "setup_note": "Valid price, EMA 20 and ATR data are required."}
    if str(trend or "").lower() != "bullish":
        return {"entry_low": None, "entry_high": None, "target_1": None,
                "target_2": None, "stop_loss": None, "setup_status": "Wait",
                "setup_note": "No confirmed bullish EMA 20 / EMA 50 alignment; wait for confirmation."}
    horizon = {"next_day": (1.0, 1.5, 0.8),
               "next_week": (1.5, 2.5, 1.0),
               "next_month": (2.5, 4.0, 1.5)}
    t1, t2, sl = horizon.get(str(period), horizon["next_day"])
    low, high = max(0.01, ema - 0.20 * atr), ema + 0.20 * atr
    if price > high + 0.50 * atr:
        status, note = "Wait for pullback", "Price is extended above the EMA 20 entry zone; avoid chasing."
    else:
        status, note = "Entry zone active", "Price is near the planned EMA 20 / ATR zone; confirm price action and volume."
    return {"entry_low": round(low, 2), "entry_high": round(high, 2),
            "target_1": round(ema + t1 * atr, 2), "target_2": round(ema + t2 * atr, 2),
            "stop_loss": round(max(0.01, ema - sl * atr), 2),
            "setup_status": status, "setup_note": note,
            "method": "EMA 20 pullback zone with ATR-based targets and stop-loss"}


@app.get("/api/customer/equity/scan")
def customer_equity_scan(period: str="next_day", sector: str="all", refresh: bool=False, _: dict = Depends(_customer_auth)):
    period=str(period or "next_day").lower(); sector=str(sector or "all")
    if period not in ("next_day","next_week","next_month"): raise HTTPException(status_code=400,detail="Choose next_day, next_week or next_month.")
    cache_key=f"{period}:{sector.lower()}"; now=time.time()
    with _EQUITY_LOCK:
        cached=_EQUITY_CACHE["scan"].get(cache_key)
        if cached and not refresh and now-cached[0]<900:
            cached_as_of = cached[1].get("as_of")
            try:
                cached_age = (datetime.now(IST).date() - date.fromisoformat(str(cached_as_of)[:10])).days
            except Exception:
                cached_age = 999
            if 0 <= cached_age <= 7:
                return cached[1]
    universe={x["symbol"]:x for x in _equity_universe()}
    candidates=[s for s in _EQUITY_SEED if s in universe]
    if sector.lower()!="all": candidates=[s for s in candidates if _EQUITY_SECTORS.get(s,"Unclassified").lower()==sector.lower()]
    # Scan a diversified liquid basket first; the directory remains searchable.
    # A bounded batch avoids a single web request waiting on ~100 external calls.
    candidates = candidates[:16]
    scan_started = time.time()
    def one(sym):
        ch=_equity_chart(sym,"6mo",force=refresh); candles=ch["candles"]; tech=_equity_indicators(candles); info=universe[sym]
        ret=tech.get({"next_day":"return_1d","next_week":"return_1w","next_month":"return_1m"}[period])
        score=0.0
        if tech.get("trend")=="Bullish": score+=30
        elif tech.get("trend")=="Bearish": score-=20
        rsi=tech.get("rsi14")
        if rsi is not None: score+=max(-20,min(20,(rsi-50)*0.6))
        rv=tech.get("relative_volume20")
        if rv is not None: score+=max(-5,min(15,(rv-1)*10))
        if ret is not None: score+=max(-25,min(25,ret*2))
        last_price = ch.get("last_price")
        trade_plan = _equity_trade_plan(last_price, tech.get("ema20"), tech.get("atr14"), tech.get("trend"), period)
        return {"symbol":sym,"name":info["name"],"sector":_EQUITY_SECTORS.get(sym,info.get("sector","Unclassified")),"last_price":last_price,"change_pct":tech.get("return_1d"),"week_pct":tech.get("return_1w"),"month_pct":tech.get("return_1m"),"rsi":rsi,"relative_volume":rv,"trend":tech.get("trend"),"ema20":tech.get("ema20"),"ema50":tech.get("ema50"),"ema200":tech.get("ema200"),"atr14":tech.get("atr14"),"macd_histogram":tech.get("macd_histogram"),"atr_pct":tech.get("atr_pct"),"score":round(score,2),"period_return":ret,"as_of":ch.get("as_of") or candles[-1].get("date"),"source":ch.get("source"),**trade_plan}
    rows=[]; errors=[]
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        futures={pool.submit(one,s):s for s in candidates}
        for fut in concurrent.futures.as_completed(futures):
            try: rows.append(fut.result())
            except Exception as exc: errors.append(f"{futures[fut]}: {str(exc)[:100]}")
    rows.sort(key=lambda x:x.get("score",-999),reverse=True)
    if not rows: raise HTTPException(status_code=503,detail="Equity market history is unavailable for this scan. "+("; ".join(errors[:3]) or "No valid symbols returned."))
    payload={"period":period,"sector":sector,"rows":rows,"scanned":len(candidates),"failed":len(errors),
        "scan_duration_seconds":round(time.time()-scan_started,2),
        "provider_errors":errors[:8],
        "source":"Yahoo Finance chart with Upstox historical-candle fallback",
        "as_of":max((str(row.get("as_of")) for row in rows if row.get("as_of")), default=None),
        "fetched_at":datetime.now(IST).isoformat(),
        "data_age_days":max(((datetime.now(IST).date() - date.fromisoformat(str(row.get("as_of"))[:10])).days for row in rows if row.get("as_of")), default=None),
        "coverage_note":"Scanner covers up to 16 stocks from a diversified liquid NSE basket, not every listed share. Search the NSE directory for individual stocks.",
        "provider_note":"Historical technical ranking; not a price forecast or investment recommendation."}
    with _EQUITY_LOCK: _EQUITY_CACHE["scan"][cache_key]=(now,payload)
    return payload

@app.get("/api/customer/market-intelligence/research")
def customer_market_intelligence_research(period: str = "next_day", refresh: bool = False, _: dict = Depends(_customer_auth)):
    """Customer-safe sector breadth and stock watchlist built from the existing equity scanner."""
    scan = customer_equity_scan(period, "all", refresh, {})
    rows = scan.get("rows", [])
    grouped = {}
    for row in rows:
        sector = str(row.get("sector") or "Unclassified")
        grouped.setdefault(sector, []).append(row)
    sectors = []
    for name, members in grouped.items():
        changes = [float(x["change_pct"]) for x in members if isinstance(x.get("change_pct"), (int, float))]
        week = [float(x["week_pct"]) for x in members if isinstance(x.get("week_pct"), (int, float))]
        sectors.append({
            "sector": name, "stocks": len(members),
            "avg_change_pct": round(sum(changes) / len(changes), 2) if changes else None,
            "avg_week_pct": round(sum(week) / len(week), 2) if week else None,
            "leaders": sorted(members, key=lambda x: x.get("change_pct") if isinstance(x.get("change_pct"), (int, float)) else -999, reverse=True)[:3],
            "laggards": sorted(members, key=lambda x: x.get("change_pct") if isinstance(x.get("change_pct"), (int, float)) else 999)[:3],
        })
    sectors.sort(key=lambda x: x.get("avg_change_pct") if x.get("avg_change_pct") is not None else -999, reverse=True)
    return {
        "period": period, "sectors": sectors, "stocks": rows,
        "scanned": scan.get("scanned", len(rows)), "failed": scan.get("failed", 0),
        "as_of": scan.get("as_of"), "source": scan.get("source"),
        "coverage_note": scan.get("coverage_note"), "provider_note": scan.get("provider_note"),
    }


# Admin equivalents use the same read-only data engine and admin session authentication.
@app.get("/api/equity/nifty500")
def admin_equity_nifty500(q: str = "", limit: int = 500, _: str = Depends(_auth)):
    return customer_equity_nifty500(q, limit, {})
@app.get("/api/equity/universe")
def admin_equity_universe(q: str="", limit: int=150, _: str=Depends(_auth)):
    return customer_equity_universe(q,limit,{})
@app.get("/api/equity/scan")
def admin_equity_scan(period: str="next_day", sector: str="all", refresh: bool=False, _: str=Depends(_auth)):
    return customer_equity_scan(period,sector,refresh,{})
@app.get("/api/equity/stock/{symbol}")
def admin_equity_stock(symbol: str, _: str=Depends(_auth)):
    return customer_equity_stock(symbol,{})




# ---------------------------------------------------------------------------
# Equity Intelligence Phase 1 — explainable score and historical research log.
# Scores are heuristic research indicators, not investment recommendations.
# ---------------------------------------------------------------------------
_EQUITY_SCORE_WEIGHTS = {
    "fundamental_quality": 30,
    "growth_earnings": 20,
    "technical_momentum": 20,
    "valuation": 15,
    "institutional_activity": 10,
    "risk_volatility": 5,
}

def _equity_num(*values):
    for value in values:
        if value in (None, "", "—", "N/A", "NA"):
            continue
        try:
            number = float(str(value).replace(",", "").replace("%", "").strip())
            if math.isfinite(number):
                return number
        except (TypeError, ValueError):
            continue
    return None

def _equity_percent(value):
    value = _equity_num(value)
    if value is None:
        return None
    return value * 100.0 if abs(value) <= 1.5 else value

def _equity_band_score(value, bands):
    if value is None:
        return None
    for upper, score in bands:
        if upper is None or value < upper:
            return float(score)
    return float(bands[-1][1])

def _equity_intelligence_score(technicals, fundamentals):
    t = technicals or {}
    f = fundamentals or {}
    components = {}
    metric_counts = {}

    # Fundamental quality: ROE, operating margin and leverage.
    quality = []
    roe = _equity_percent(f.get("roe"))
    if roe is not None:
        quality.append(_equity_band_score(roe, [(0, 10), (5, 30), (10, 55), (15, 75), (22, 90), (None, 98)]))
    op_margin = _equity_percent(f.get("operating_margin", f.get("operatingMargins")))
    if op_margin is not None:
        quality.append(_equity_band_score(op_margin, [(0, 10), (5, 35), (10, 60), (18, 80), (None, 95)]))
    debt = _equity_num(f.get("debt_to_equity", f.get("debtToEquity")))
    if debt is not None:
        # Yahoo quoteSummary expresses this ratio as a percentage; some sources
        # provide a conventional multiple. Normalize only the common percent form.
        debt_ratio = debt / 100.0 if debt > 10 else debt
        quality.append(_equity_band_score(debt_ratio, [(0.25, 95), (0.5, 85), (1.0, 65), (2.0, 40), (None, 15)]))
    current_ratio = _equity_num(f.get("current_ratio", f.get("currentRatio")))
    if current_ratio is not None:
        quality.append(_equity_band_score(current_ratio, [(0.75, 20), (1.0, 45), (1.5, 70), (2.0, 85), (None, 90)]))
    if quality:
        components["fundamental_quality"] = round(sum(quality) / len(quality), 1)
        metric_counts["fundamental_quality"] = len(quality)

    # Growth: use provider-reported growth fields only; no extrapolation.
    growth = []
    for key in ("revenue_growth", "earnings_growth", "eps_growth"):
        value = _equity_percent(f.get(key))
        if value is not None:
            growth.append(_equity_band_score(value, [(-10, 10), (0, 25), (5, 45), (10, 65), (20, 82), (35, 93), (None, 98)]))
    if growth:
        components["growth_earnings"] = round(sum(growth) / len(growth), 1)
        metric_counts["growth_earnings"] = len(growth)

    # Technical momentum: trend alignment, RSI, MACD and relative volume.
    momentum = []
    price = _equity_num(t.get("last_price"))
    ema20 = _equity_num(t.get("ema20"))
    ema50 = _equity_num(t.get("ema50"))
    ema200 = _equity_num(t.get("ema200"))
    if ema20 is not None and ema50 is not None:
        if price is not None and ema200 is not None:
            momentum.append(95 if price > ema20 > ema50 > ema200 else 75 if price > ema20 > ema50 else 20 if price < ema20 < ema50 < ema200 else 45)
        elif price is not None:
            momentum.append(85 if price > ema20 > ema50 else 25 if price < ema20 < ema50 else 55)
        else:
            momentum.append(75 if ema20 > ema50 else 30)
    rsi = _equity_num(t.get("rsi14", t.get("rsi")))
    if rsi is not None:
        momentum.append(90 if 52 <= rsi <= 68 else 75 if 45 <= rsi < 52 or 68 < rsi <= 75 else 45 if 35 <= rsi < 45 or 75 < rsi <= 82 else 20)
    macd_hist = _equity_num(t.get("macd_histogram"))
    if macd_hist is not None:
        momentum.append(80 if macd_hist > 0 else 30)
    relvol = _equity_num(t.get("relative_volume20", t.get("relative_volume")))
    if relvol is not None:
        momentum.append(90 if 1.5 <= relvol <= 3.0 else 75 if 1.0 <= relvol < 1.5 else 55 if 0.8 <= relvol < 1.0 else 35 if relvol < 0.8 else 65)
    if momentum:
        components["technical_momentum"] = round(sum(momentum) / len(momentum), 1)
        metric_counts["technical_momentum"] = len(momentum)

    # Valuation is a broad screening heuristic, not sector-adjusted fair value.
    valuation = []
    pe = _equity_num(f.get("trailing_pe", f.get("pe", f.get("trailingPE"))))
    forward_pe = _equity_num(f.get("forward_pe", f.get("forwardPE")))
    if pe is not None and pe > 0:
        valuation.append(_equity_band_score(pe, [(12, 95), (20, 85), (30, 70), (45, 50), (65, 30), (None, 15)]))
    if forward_pe is not None and forward_pe > 0 and pe is not None and pe > 0:
        valuation.append(85 if forward_pe < pe * 0.9 else 65 if forward_pe <= pe * 1.05 else 35)
    if valuation:
        components["valuation"] = round(sum(valuation) / len(valuation), 1)
        metric_counts["valuation"] = len(valuation)

    # Risk: lower realised range and beta are generally scored more favourably.
    risk = []
    atr_pct = _equity_num(t.get("atr_pct"))
    if atr_pct is not None:
        risk.append(_equity_band_score(atr_pct, [(1, 90), (2, 80), (3.5, 65), (5, 45), (None, 20)]))
    beta = _equity_num(f.get("beta"))
    if beta is not None:
        risk.append(_equity_band_score(beta, [(0.6, 90), (0.9, 80), (1.2, 65), (1.5, 45), (None, 25)]))
    if risk:
        components["risk_volatility"] = round(sum(risk) / len(risk), 1)
        metric_counts["risk_volatility"] = len(risk)

    # Institutional ownership changes are not available in the current provider
    # pipeline. Keep the component explicitly unavailable rather than guessing.
    available_weight = sum(_EQUITY_SCORE_WEIGHTS[k] for k in components)
    score = None
    if available_weight:
        score = round(sum(components[k] * _EQUITY_SCORE_WEIGHTS[k] for k in components) / available_weight, 1)
    label = ("Strong" if score >= 80 else "Positive" if score >= 65 else
             "Neutral" if score >= 50 else "Weak" if score >= 35 else "Very weak") if score is not None else "Insufficient data"
    expected_metrics = {
        "fundamental_quality": 4, "growth_earnings": 3, "technical_momentum": 4,
        "valuation": 2, "institutional_activity": 1, "risk_volatility": 2,
    }
    coverage_pct = sum(
        _EQUITY_SCORE_WEIGHTS[key] * min(metric_counts.get(key, 0) / expected_metrics[key], 1.0)
        for key in _EQUITY_SCORE_WEIGHTS
    )
    return {
        "score": score,
        "classification": label,
        "coverage_pct": round(coverage_pct, 1),
        "available_component_weight_pct": round(available_weight, 1),
        "components": {
            key: {"score": components.get(key), "weight_pct": weight,
                  "metrics_available": metric_counts.get(key, 0),
                  "metrics_expected": expected_metrics[key],
                  "status": "Available" if key in components else "Unavailable"}
            for key, weight in _EQUITY_SCORE_WEIGHTS.items()
        },
        "methodology_note": "Available components are reweighted to 100%. Missing components are excluded, not scored as zero. Institutional activity is not yet integrated. Valuation is a broad PE heuristic, not sector-adjusted.",
        "confidence": "Higher" if coverage_pct >= 70 else "Moderate" if coverage_pct >= 45 else "Limited",
    }

def _equity_research_tables():
    with _db() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS equity_signal_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            snapshot_date TEXT NOT NULL,
            symbol TEXT NOT NULL,
            horizon TEXT NOT NULL,
            intelligence_score REAL,
            coverage_pct REAL NOT NULL DEFAULT 0,
            last_price REAL,
            classification TEXT,
            components_json TEXT NOT NULL,
            source TEXT,
            as_of TEXT,
            created_at TEXT NOT NULL,
            UNIQUE(snapshot_date, symbol, horizon)
        )""")
        c.execute("CREATE INDEX IF NOT EXISTS idx_equity_signal_symbol_date ON equity_signal_history(symbol, snapshot_date DESC)")

def _equity_save_signal(symbol, horizon, row, intelligence):
    try:
        _equity_research_tables()
        now = datetime.now(IST)
        with _db() as c:
            c.execute("""INSERT INTO equity_signal_history
                (snapshot_date,symbol,horizon,intelligence_score,coverage_pct,last_price,
                 classification,components_json,source,as_of,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(snapshot_date,symbol,horizon) DO UPDATE SET
                 intelligence_score=excluded.intelligence_score,
                 coverage_pct=excluded.coverage_pct,last_price=excluded.last_price,
                 classification=excluded.classification,components_json=excluded.components_json,
                 source=excluded.source,as_of=excluded.as_of,created_at=excluded.created_at""",
                (now.date().isoformat(), symbol, horizon, intelligence.get("score"),
                 intelligence.get("coverage_pct", 0), row.get("last_price"),
                 intelligence.get("classification"), json.dumps(intelligence.get("components", {})),
                 row.get("source"), row.get("as_of"), now.isoformat()))
    except Exception as exc:
        # Research display must remain available if the optional history table
        # cannot be written; surface the issue through application logs.
        print(f"[equity-intelligence] signal history write failed: {type(exc).__name__}: {str(exc)[:160]}")

def _equity_fundamentals_cached(symbol, last_price=None, force=False):
    now = time.time()
    with _EQUITY_LOCK:
        cache = _EQUITY_CACHE.setdefault("fundamentals", {})
        item = cache.get(symbol)
        if item and not force and now - item[0] < 3600:
            return item[1]
    try:
        result = _equity_fundamentals(symbol, last_price)
    except Exception as exc:
        result = {"provider_status": "Unavailable", "provider_error": str(exc)[:180]}
    with _EQUITY_LOCK:
        _EQUITY_CACHE.setdefault("fundamentals", {})[symbol] = (now, result)
    return result

def _equity_intelligence_payload(period="next_day", sector="all", refresh=False):
    period = str(period or "next_day").lower()
    sector = str(sector or "all")
    cache_key = f"{period}:{sector.lower()}"
    now = time.time()
    with _EQUITY_LOCK:
        cache = _EQUITY_CACHE.setdefault("intelligence", {})
        cached = cache.get(cache_key)
        if cached and not refresh and now - cached[0] < 1800:
            return cached[1]

    base = customer_equity_scan(period, sector, refresh, {})
    candidates = list(base.get("rows") or [])[:4]
    def enrich(row):
        symbol = row["symbol"]
        fundamentals = _equity_fundamentals_cached(symbol, row.get("last_price"), force=refresh)
        technicals = {
            "last_price": row.get("last_price"), "trend": row.get("trend"),
            "rsi14": row.get("rsi"), "relative_volume20": row.get("relative_volume"),
            "ema20": row.get("ema20"), "ema50": row.get("ema50"),
            "ema200": row.get("ema200"), "macd_histogram": row.get("macd_histogram"),
            "atr_pct": row.get("atr_pct"),
        }
        # Scanner rows contain the summary indicators; fetch a stock payload only
        # when the stock detail cache is not already populated.
        with _EQUITY_LOCK:
            stock_cached = _EQUITY_CACHE.get("stock", {}).get(symbol)
        if stock_cached and stock_cached[0] and isinstance(stock_cached[1], dict):
            technicals = stock_cached[1].get("technicals") or technicals
            technicals["last_price"] = row.get("last_price")
        intelligence = _equity_intelligence_score(technicals, fundamentals)
        enriched = dict(row)
        enriched.update({
            "intelligence_score": intelligence.get("score"),
            "intelligence_classification": intelligence.get("classification"),
            "data_coverage_pct": intelligence.get("coverage_pct"),
            "score_components": intelligence.get("components"),
            "score_confidence": intelligence.get("confidence"),
            "fundamentals_status": fundamentals.get("provider_status", fundamentals.get("source", "Unknown")),
        })
        _equity_save_signal(symbol, period, enriched, intelligence)
        return enriched

    rows = []
    errors = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        futures = {pool.submit(enrich, row): row.get("symbol") for row in candidates}
        for future in concurrent.futures.as_completed(futures):
            try:
                rows.append(future.result())
            except Exception as exc:
                errors.append(f"{futures[future]}: {type(exc).__name__}: {str(exc)[:100]}")
    rows.sort(key=lambda x: (x.get("intelligence_score") is not None,
                             x.get("intelligence_score") if x.get("intelligence_score") is not None else -1),
              reverse=True)
    payload = dict(base)
    payload.update({
        "rows": rows,
        "intelligence_method": "Technical preselection followed by fundamental enrichment of up to 4 candidates",
        "research_coverage_note": "The current release enriches the top 4 technical candidates to keep scans responsive. The institutional-activity component is unavailable until a verified shareholding data source is integrated.",
        "enrichment_failed": len(errors),
        "enrichment_errors": errors[:5],
        "score_weights": _EQUITY_SCORE_WEIGHTS,
    })
    with _EQUITY_LOCK:
        _EQUITY_CACHE.setdefault("intelligence", {})[cache_key] = (now, payload)
    return payload

def _equity_signal_history(symbol, limit=30):
    symbol = str(symbol or "").upper().strip()
    _equity_research_tables()
    limit = max(1, min(int(limit), 100))
    with _db() as c:
        rows = c.execute("""SELECT snapshot_date,symbol,horizon,intelligence_score,coverage_pct,
            last_price,classification,components_json,source,as_of
            FROM equity_signal_history WHERE symbol=? ORDER BY snapshot_date DESC LIMIT ?""",
            (symbol, limit)).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        try: item["components"] = json.loads(item.pop("components_json") or "{}")
        except Exception: item["components"] = {}
        result.append(item)
    return {"symbol": symbol, "count": len(result), "rows": result}

@app.get("/api/customer/equity/intelligence")
def customer_equity_intelligence(period: str="next_day", sector: str="all", refresh: bool=False,
                                 _: dict=Depends(_customer_auth)):
    try:
        return _equity_intelligence_payload(period, sector, refresh)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Equity intelligence unavailable: {str(exc)[:240]}")

@app.get("/api/equity/intelligence")
def admin_equity_intelligence(period: str="next_day", sector: str="all", refresh: bool=False,
                              _: str=Depends(_auth)):
    try:
        return _equity_intelligence_payload(period, sector, refresh)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Equity intelligence unavailable: {str(exc)[:240]}")

@app.get("/api/customer/equity/history/{symbol}")
def customer_equity_history(symbol: str, limit: int=30, _: dict=Depends(_customer_auth)):
    try:
        return _equity_signal_history(symbol, limit)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Equity signal history unavailable: {str(exc)[:180]}")

@app.get("/api/equity/history/{symbol}")
def admin_equity_history(symbol: str, limit: int=30, _: str=Depends(_auth)):
    try:
        return _equity_signal_history(symbol, limit)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Equity signal history unavailable: {str(exc)[:180]}")


# ---------------------------------------------------------------------------
# Historical options backtesting — NIFTY / BANK NIFTY, research only.
# Upstox expired-instrument APIs require Upstox Plus entitlement.
# ---------------------------------------------------------------------------
_BACKTEST_SYMBOLS = {
    "NIFTY": "NSE_INDEX|Nifty 50",
    "BANKNIFTY": "NSE_INDEX|Nifty Bank",
}
_BACKTEST_EXPIRY_CACHE = {}
_BACKTEST_EXPIRY_LOCK = threading.Lock()


def _backtest_upstox_get(path, params=None):
    import main as market_service
    payload = market_service.up_get(path, params=params or {})
    if not isinstance(payload, dict):
        raise RuntimeError("Upstox returned an unexpected response.")
    return payload


def _backtest_candle_rows(payload):
    data = payload.get("data", payload)
    rows = data.get("candles", []) if isinstance(data, dict) else []
    out = []
    for row in rows or []:
        try:
            stamp = str(row[0])
            out.append({"time": stamp, "date": stamp[:10], "open": float(row[1]),
                        "high": float(row[2]), "low": float(row[3]), "close": float(row[4]),
                        "volume": float(row[5] or 0),
                        "oi": float(row[6] or 0) if len(row) > 6 else 0.0})
        except (TypeError, ValueError, IndexError):
            continue
    return sorted(out, key=lambda x: x["time"])


def _backtest_expiries(symbol):
    symbol = str(symbol or "").upper()
    if symbol not in _BACKTEST_SYMBOLS:
        raise ValueError("Supported underlyings are NIFTY and BANK NIFTY.")
    now = time.time()
    with _BACKTEST_EXPIRY_LOCK:
        cached = _BACKTEST_EXPIRY_CACHE.get(symbol)
        if cached and now-cached["at"] < 900:
            return cached["expiries"]
    payload = _backtest_upstox_get("/v2/expired-instruments/expiries",
                                  params={"instrument_key": _BACKTEST_SYMBOLS[symbol]})
    expiries = payload.get("data", [])
    if not isinstance(expiries, list):
        raise RuntimeError("Upstox did not return an expiry list.")
    expiries = sorted({str(x)[:10] for x in expiries if re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(x))})
    with _BACKTEST_EXPIRY_LOCK:
        _BACKTEST_EXPIRY_CACHE[symbol] = {"at": now, "expiries": expiries}
    return expiries


def _backtest_expired_contracts(symbol, expiry):
    payload = _backtest_upstox_get("/v2/expired-instruments/option/contract",
        params={"instrument_key": _BACKTEST_SYMBOLS[symbol], "expiry_date": expiry})
    rows = payload.get("data", [])
    normalized = []
    for row in rows if isinstance(rows, list) else []:
        try:
            key = str(row.get("instrument_key") or "").strip()
            side = str(row.get("instrument_type") or "").upper()
            strike = float(row.get("strike_price"))
            lot = int(row.get("lot_size") or row.get("minimum_lot") or 0)
            if key and side in ("CE", "PE") and strike > 0 and lot > 0:
                normalized.append({"instrument_key": key, "side": side, "strike": strike,
                                   "lot_size": lot, "symbol": str(row.get("trading_symbol") or "")})
        except (TypeError, ValueError):
            continue
    if not normalized:
        raise RuntimeError(f"No expired option contracts returned for {symbol} {expiry}.")
    return normalized


def _backtest_historical_candles(instrument_key, interval, start_date, end_date, expired=True):
    encoded = urllib.parse.quote(str(instrument_key), safe="")
    if expired:
        path = f"/v2/expired-instruments/historical-candle/{encoded}/{interval}/{end_date}/{start_date}"
    else:
        path = f"/v3/historical-candle/{encoded}/days/1/{end_date}/{start_date}"
    return _backtest_candle_rows(_backtest_upstox_get(path))


def _backtest_nearest_contract(contracts, side, target, predicate=None):
    pool = [x for x in contracts if x["side"] == side and (predicate(x) if predicate else True)]
    return min(pool, key=lambda x: abs(x["strike"]-target)) if pool else None


def _backtest_option_close(contract, entry_date, expiry):
    rows = _backtest_historical_candles(contract["instrument_key"], "day", entry_date, expiry, True)
    match = next((x for x in rows if x["date"] == entry_date), None)
    return match["close"] if match and match["close"] > 0 else None


def _backtest_build_legs(contracts, spot, structure, distance, wing_width):
    atm_ce = _backtest_nearest_contract(contracts, "CE", spot)
    atm_pe = _backtest_nearest_contract(contracts, "PE", spot)
    if not atm_ce or not atm_pe:
        raise ValueError("ATM call/put contracts are unavailable.")
    legs = []
    def add(contract, action, role):
        if not contract:
            raise ValueError(f"Required {role} contract is unavailable.")
        legs.append({"action": action, "role": role, "side": contract["side"],
                     "strike": contract["strike"], "instrument_key": contract["instrument_key"],
                     "lot_size": contract["lot_size"], "symbol": contract["symbol"]})
    if structure in ("SHORT_STRADDLE", "LONG_STRADDLE"):
        action = "SELL" if structure.startswith("SHORT") else "BUY"
        add(atm_ce, action, "ATM call"); add(atm_pe, action, "ATM put")
    elif structure in ("SHORT_STRANGLE", "LONG_STRANGLE"):
        action = "SELL" if structure.startswith("SHORT") else "BUY"
        ce = _backtest_nearest_contract(contracts, "CE", spot+distance, lambda x:x["strike"]>spot)
        pe = _backtest_nearest_contract(contracts, "PE", spot-distance, lambda x:x["strike"]<spot)
        add(ce, action, "OTM call"); add(pe, action, "OTM put")
    elif structure == "IRON_CONDOR":
        sp = _backtest_nearest_contract(contracts, "PE", spot-distance, lambda x:x["strike"]<spot)
        sc = _backtest_nearest_contract(contracts, "CE", spot+distance, lambda x:x["strike"]>spot)
        lp = _backtest_nearest_contract(contracts, "PE", (sp["strike"]-wing_width) if sp else spot-distance-wing_width,
                                        lambda x:sp is not None and x["strike"]<sp["strike"])
        lc = _backtest_nearest_contract(contracts, "CE", (sc["strike"]+wing_width) if sc else spot+distance+wing_width,
                                        lambda x:sc is not None and x["strike"]>sc["strike"])
        add(lp,"BUY","Protective put"); add(lc,"BUY","Protective call")
        add(sp,"SELL","Short put"); add(sc,"SELL","Short call")
    else:
        raise ValueError("Unsupported strategy.")
    lots = {x["lot_size"] for x in legs}
    if len(lots) != 1:
        raise ValueError("Selected option legs have inconsistent lot sizes.")
    return legs, next(iter(lots))


def _backtest_intrinsic(side, strike, spot):
    return max(spot-strike,0.0) if side=="CE" else max(strike-spot,0.0)


def _backtest_metrics(trades):
    if not trades:
        return {"trade_count":0,"win_rate":None,"net_pnl":0.0,"gross_pnl":0.0,
                "total_costs":0.0,"profit_factor":None,"max_drawdown":None,"average_trade":None,
                "equity_curve":[]}
    pnls=[float(x["net_pnl"]) for x in trades]
    wins=sum(x for x in pnls if x>0); losses=-sum(x for x in pnls if x<0)
    equity=peak=drawdown=0.0; curve=[]
    for trade in trades:
        equity+=float(trade["net_pnl"]); peak=max(peak,equity); drawdown=max(drawdown,peak-equity)
        curve.append({"date":trade["expiry"],"equity":round(equity,2),"trade_pnl":round(trade["net_pnl"],2)})
    return {"trade_count":len(pnls),"win_rate":round(sum(x>0 for x in pnls)/len(pnls)*100,2),
            "net_pnl":round(sum(pnls),2),"gross_pnl":round(sum(x["gross_pnl"] for x in trades),2),
            "total_costs":round(sum(x["costs"] for x in trades),2),
            "profit_factor":round(wins/losses,3) if losses else ("Infinity" if wins else None),
            "max_drawdown":round(drawdown,2),"average_trade":round(sum(pnls)/len(pnls),2),
            "best_trade":round(max(pnls),2),"worst_trade":round(min(pnls),2),"equity_curve":curve}


@app.get("/api/backtest/expiries")
def admin_backtest_expiries(symbol: str = "NIFTY", _: str = Depends(_auth)):
    try:
        expiries=_backtest_expiries(symbol)
        return {"symbol":symbol.upper(),"expiries":expiries,"provider":"Upstox expired instruments",
                "history_note":"Upstox expired-instrument APIs provide up to six months of historical expiries and require Upstox Plus."}
    except Exception as exc:
        message=str(exc)
        if "UDAPI1149" in message or "403" in message:
            raise HTTPException(status_code=403,detail="Upstox Plus entitlement is required for expired option history.")
        raise HTTPException(status_code=502,detail=f"Unable to load expired expiries: {message[:240]}")


@app.post("/api/backtest/run", dependencies=[Depends(_write_guard)])
def admin_backtest_run(body: dict, _: str = Depends(_auth)):
    symbol=str(body.get("symbol") or "NIFTY").upper()
    structure=str(body.get("structure") or "SHORT_STRANGLE").upper()
    if symbol not in _BACKTEST_SYMBOLS:
        raise HTTPException(status_code=400,detail="Supported symbols: NIFTY and BANKNIFTY.")
    if structure not in {"SHORT_STRADDLE","LONG_STRADDLE","SHORT_STRANGLE","LONG_STRANGLE","IRON_CONDOR"}:
        raise HTTPException(status_code=400,detail="Unsupported strategy structure.")
    try:
        start=date.fromisoformat(str(body.get("from_date"))); end=date.fromisoformat(str(body.get("to_date")))
        if start>end: raise ValueError("Start date must be on or before end date.")
        if (end-start).days>185: raise ValueError("Maximum date range is six months.")
        days=int(body.get("entry_days_before_expiry",1)); lots=int(body.get("lots",1))
        distance=float(body.get("short_distance_points",300)); wing=float(body.get("wing_width_points",200))
        slip=float(body.get("slippage_points",0)); brokerage=float(body.get("brokerage_per_order",20))
        if not 1<=days<=10: raise ValueError("Entry days before expiry must be between 1 and 10.")
        if not 1<=lots<=100: raise ValueError("Lots must be between 1 and 100.")
        if distance<0 or wing<=0 or slip<0 or brokerage<0: raise ValueError("Invalid distance, wing, slippage or brokerage input.")
    except (TypeError,ValueError) as exc:
        raise HTTPException(status_code=400,detail=str(exc))
    try:
        expiries=_backtest_expiries(symbol)
    except Exception as exc:
        message=str(exc)
        if "UDAPI1149" in message or "403" in message:
            raise HTTPException(status_code=403,detail="Upstox Plus entitlement is required for expired option history.")
        raise HTTPException(status_code=502,detail=f"Could not load expiry history: {message[:220]}")
    chosen=[x for x in expiries if start.isoformat()<=x<=end.isoformat()]
    if not chosen: raise HTTPException(status_code=404,detail="No expired option cycles found in selected date range.")
    if len(chosen)>28: raise HTTPException(status_code=400,detail="Select 28 expiry cycles or fewer.")
    trades=[]; skipped=[]
    for expiry in chosen:
        try:
            exp_day=date.fromisoformat(expiry)
            contracts=_backtest_expired_contracts(symbol,expiry)
            lookback=(exp_day-timedelta(days=18)).isoformat()
            underlying=_backtest_historical_candles(_BACKTEST_SYMBOLS[symbol],"day",lookback,expiry,False)
            entry_target=exp_day-timedelta(days=days)
            entry=next((x for x in reversed(underlying) if date.fromisoformat(x["date"])<=entry_target),None)
            expiry_bar=next((x for x in underlying if x["date"]==expiry),None)
            if not entry or not expiry_bar: raise ValueError("Underlying entry or expiry-day candle is missing.")
            entry_date=entry["date"]; entry_spot=entry["close"]; exit_spot=expiry_bar["close"]
            legs,lot_size=_backtest_build_legs(contracts,entry_spot,structure,distance,wing)
            leg_results=[]; gross=0.0
            for leg in legs:
                premium=_backtest_option_close(leg,entry_date,expiry)
                if premium is None: raise ValueError(f"Historical entry premium missing for {leg['symbol'] or leg['instrument_key']}.")
                intrinsic=_backtest_intrinsic(leg["side"],leg["strike"],exit_spot)
                qty=lot_size*lots; sign=1 if leg["action"]=="BUY" else -1
                pnl=(intrinsic-premium)*qty*sign; gross+=pnl
                leg_results.append({"action":leg["action"],"role":leg["role"],"side":leg["side"],
                    "strike":leg["strike"],"entry_premium":round(premium,2),
                    "expiry_intrinsic":round(intrinsic,2),"quantity":qty,"pnl":round(pnl,2),
                    "trading_symbol":leg["symbol"]})
            order_count=len(legs)*2
            costs=order_count*brokerage+(len(legs)*2*slip*lot_size*lots)
            trades.append({"expiry":expiry,"entry_date":entry_date,"entry_spot":round(entry_spot,2),
                "expiry_spot":round(exit_spot,2),"lots":lots,"lot_size":lot_size,"legs":leg_results,
                "gross_pnl":round(gross,2),"costs":round(costs,2),"net_pnl":round(gross-costs,2),
                "exit_method":"Expiry intrinsic settlement"})
        except Exception as exc:
            skipped.append({"expiry":expiry,"reason":str(exc)[:220]})
    trades.sort(key=lambda x:x["expiry"]); metrics=_backtest_metrics(trades)
    monthly={}
    for t in trades: monthly[t["expiry"][:7]]=round(monthly.get(t["expiry"][:7],0)+t["net_pnl"],2)
    return {"symbol":symbol,"structure":structure,"from_date":start.isoformat(),"to_date":end.isoformat(),
        "entry_days_before_expiry":days,"lots":lots,"short_distance_points":distance,"wing_width_points":wing,
        "slippage_points_per_side":slip,"brokerage_per_order":brokerage,
        "provider":"Upstox expired option contracts and historical candles","metrics":metrics,"trades":trades,
        "skipped_expiries":skipped,"monthly_pnl":[{"month":k,"pnl":v} for k,v in sorted(monthly.items())],
        "assumptions":[
          "One completed trade per expiry cycle.",
          "Entry date is the last available underlying trading session on or before the configured calendar-days-before-expiry target; entry premiums use each option contract daily close on that date.",
          "Exit uses intrinsic value from the underlying expiry-day daily close. No intraday stop, target, adjustment or roll is simulated.",
          "Brokerage is charged per leg-side order at entry and exit. Slippage points are applied per option unit on entry and exit.",
          "STT, exchange charges, GST, stamp duty and other statutory charges are not separately calculated.",
          "Daily OHLC data does not model bid/ask spread or exact fills. Missing historical data is skipped, never replaced with synthetic prices."
        ],"research_only":True,"orders_placed":False}



# ---------------------------------------------------------------------------
# Ten-year NIFTY daily history — private Master-account market data.
# ---------------------------------------------------------------------------
_NIFTY_DAILY_HISTORY_CACHE = {}
_NIFTY_DAILY_HISTORY_LOCK = threading.Lock()
_NIFTY_DAILY_HISTORY_SYMBOLS = {
    "NIFTY": ("NSE_INDEX|Nifty 50", "NIFTY 50"),
    "BANKNIFTY": ("NSE_INDEX|Nifty Bank", "BANK NIFTY"),
}

def _nifty_daily_history_fetch(symbol: str):
    symbol = str(symbol or "NIFTY").upper().strip()
    if symbol not in _NIFTY_DAILY_HISTORY_SYMBOLS:
        raise ValueError("Supported symbols are NIFTY and BANKNIFTY.")
    cache_key = symbol
    now = time.time()
    with _NIFTY_DAILY_HISTORY_LOCK:
        cached = _NIFTY_DAILY_HISTORY_CACHE.get(cache_key)
        if cached and now - cached["cached_at"] < 6 * 60 * 60:
            return cached["payload"]
    token = str(getattr(copy_trading, "MASTER_TOKEN", "") or "").strip()
    if not token:
        raise RuntimeError("Master Upstox access token is not configured. Set MASTER_UPSTOX_ACCESS_TOKEN in Render.")
    import main as market_service
    instrument_key, label = _NIFTY_DAILY_HISTORY_SYMBOLS[symbol]
    end_date = datetime.now(IST).date()
    start_date = end_date.replace(year=end_date.year - 10)
    encoded = urllib.parse.quote(instrument_key, safe="")
    path = f"/v3/historical-candle/{encoded}/days/1/{end_date.isoformat()}/{start_date.isoformat()}"
    response = market_service.upstox_transport.request(
        "GET", market_service.UP + path,
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        timeout=30,
    )
    try:
        response.raise_for_status()
    except Exception as exc:
        try:
            detail = response.json()
        except Exception:
            detail = response.text[:300]
        raise RuntimeError(f"Upstox historical-candle API error: {detail}") from exc
    try:
        raw = response.json()
    except Exception as exc:
        raise RuntimeError("Upstox returned a non-JSON historical-candle response.") from exc
    if not isinstance(raw, dict):
        raise RuntimeError(f"Upstox returned an unexpected response type: {type(raw).__name__}.")
    if str(raw.get("status", "")).lower() == "error":
        raise RuntimeError(f"Upstox historical-candle API error: {raw.get('errors') or raw.get('message') or raw}")
    data = raw.get("data", raw)
    candles = data.get("candles", []) if isinstance(data, dict) else []
    if not isinstance(candles, list):
        raise RuntimeError("Upstox historical-candle response did not contain a candles list.")
    parsed = []
    for row in candles:
        try:
            stamp = str(row[0])
            parsed.append({"date": stamp[:10], "open": float(row[1]), "high": float(row[2]),
                           "low": float(row[3]), "close": float(row[4]),
                           "volume": float(row[5] or 0) if len(row) > 5 else 0})
        except (TypeError, ValueError, IndexError):
            continue
    parsed.sort(key=lambda x: x["date"])
    deduped = []
    seen = set()
    for row in parsed:
        if row["date"] not in seen:
            deduped.append(row); seen.add(row["date"])
    previous_close = None
    for row in deduped:
        row["daily_return_pct"] = round((row["close"] / previous_close - 1) * 100, 4) if previous_close else None
        row["gap_pct"] = round((row["open"] / previous_close - 1) * 100, 4) if previous_close else None
        # Intraday range as a percentage of the session open: (High - Low) / Open.
        row["intraday_movement_pct"] = round((row["high"] - row["low"]) / row["open"] * 100, 4) if row["open"] else None
        previous_close = row["close"]
    payload = {"symbol": symbol, "label": label, "instrument_key": instrument_key,
               "from_date": start_date.isoformat(), "to_date": end_date.isoformat(),
               "count": len(deduped), "source": "Upstox V3 Historical Candle API · Master account",
               "as_of": datetime.now(IST).isoformat(), "rows": deduped}
    with _NIFTY_DAILY_HISTORY_LOCK:
        _NIFTY_DAILY_HISTORY_CACHE[cache_key] = {"cached_at": now, "payload": payload}
    return payload

@app.get("/api/admin/nifty-daily-history")
def admin_nifty_daily_history(symbol: str = "NIFTY", _: str = Depends(_auth)):
    try:
        return _nifty_daily_history_fetch(symbol)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)[:500])

@app.get("/api/customer/nifty-daily-history")
def customer_nifty_daily_history(symbol: str = "NIFTY", customer: dict = Depends(_customer_auth)):
    # Customer portal is being used as the owner's private research workspace.
    try:
        return _nifty_daily_history_fetch(symbol)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)[:500])



@app.get("/derivatives")
def admin_derivatives_intelligence_page(request: Request):
    token = request.cookies.get("finandata_session")
    if not _mobile_username_from_token(token):
        return RedirectResponse("/login", status_code=303)
    return FileResponse(STATIC_DIR / "derivatives_intelligence.html", media_type="text/html",
                        headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"})

@app.get("/customer/derivatives")
def customer_derivatives_intelligence_page(_: dict = Depends(_customer_auth)):
    return FileResponse(STATIC_DIR / "derivatives_intelligence.html", media_type="text/html",
                        headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"})


@app.get("/customer/backtest")
def customer_backtesting_page(request: Request):
    if not _customer_from_token(request.cookies.get(CUSTOMER_COOKIE)):
        return RedirectResponse("/customer/login", status_code=303)
    page=STATIC_DIR/"customer_backtest.html"
    if not page.exists(): raise HTTPException(status_code=404,detail="Customer backtesting page is unavailable.")
    return FileResponse(page,headers={"Cache-Control":"no-store"})

@app.get("/customer/equity")
def customer_equity_page(request: Request):
    if not _customer_from_token(request.cookies.get(CUSTOMER_COOKIE)):
        return RedirectResponse("/customer/login", status_code=303)
    return FileResponse(STATIC_DIR/"equity_research.html",headers={"Cache-Control":"no-store"})

@app.get("/equity")
def admin_equity_page(_: str=Depends(_auth)):
    return FileResponse(STATIC_DIR/"equity_research.html",headers={"Cache-Control":"no-store"})

@app.get("/api/customer/backtest/expiries")
def customer_backtest_expiries(symbol: str="NIFTY", _: dict=Depends(_customer_auth)):
    return admin_backtest_expiries(symbol,{})

@app.post("/api/customer/backtest/run")
def customer_backtest_run(body: dict, _: dict=Depends(_customer_auth)):
    # Backtesting is read-only research; it cannot submit orders or change account state.
    return admin_backtest_run(body,{})

