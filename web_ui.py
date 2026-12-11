"""Private Finandata web terminal.

Runs inside the existing Render process so the same persistent SQLite database,
broker clients, SSH tunnel, risk engine and copy-trading state are reused.
"""
from __future__ import annotations

import hmac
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
import threading
from datetime import datetime, date, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials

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



_MACRO_INSTRUMENT_CACHE = {"loaded_at": 0.0, "crude_key": None, "crude_symbol": None, "crude_expiry": None, "crude_exchange": None, "usdinr_key": None, "usdinr_symbol": None, "usdinr_expiry": None, "usdinr_exchange": None}
_MACRO_INSTRUMENT_LOCK = threading.Lock()

def _resolve_macro_future_instrument(underlying):
    """Resolve the nearest unexpired Upstox futures contract for a macro symbol."""
    underlying = str(underlying).upper().strip()
    if underlying not in ("CRUDEOIL", "USDINR"):
        raise ValueError(f"Unsupported macro future: {underlying}")

    override = os.getenv(f"{underlying}_INSTRUMENT_KEY", "").strip()
    if override:
        return {
            "instrument_key": override,
            "trading_symbol": os.getenv(f"{underlying}_TRADING_SYMBOL", f"{underlying} FUT"),
            "expiry": os.getenv(f"{underlying}_EXPIRY", "") or None,
            "exchange": "manual override",
        }

    cache_key = "crude" if underlying == "CRUDEOIL" else "usdinr"
    key_field, symbol_field, expiry_field = (
        f"{cache_key}_key", f"{cache_key}_symbol", f"{cache_key}_expiry"
    )
    now = time.time()

    with _MACRO_INSTRUMENT_LOCK:
        if (_MACRO_INSTRUMENT_CACHE[key_field]
                and now - _MACRO_INSTRUMENT_CACHE["loaded_at"] < 21600):
            return {
                "instrument_key": _MACRO_INSTRUMENT_CACHE[key_field],
                "trading_symbol": _MACRO_INSTRUMENT_CACHE[symbol_field],
                "expiry": _MACRO_INSTRUMENT_CACHE[expiry_field],
                "exchange": _MACRO_INSTRUMENT_CACHE[f"{cache_key}_exchange"],
            }

        sources = (
            [("MCX", {"MCX_FO"})] if underlying == "CRUDEOIL"
            else [("NSE", {"NCD_FO"}), ("MCX", {"MCX_FO"})]
        )
        today = datetime.now(IST).date()
        candidates = []
        source_errors = []

        for exchange, allowed_segments in sources:
            url = f"https://assets.upstox.com/market-quote/instruments/exchange/{exchange}.json.gz"
            try:
                request = urllib.request.Request(
                    url, headers={"User-Agent": "Finandata/9.9 market-data"}
                )
                with urllib.request.urlopen(request, timeout=12) as response:
                    raw = response.read()
                try:
                    raw = gzip.decompress(raw)
                except OSError:
                    pass
                payload = json.loads(raw.decode("utf-8-sig"))
                rows = payload if isinstance(payload, list) else payload.get(
                    "data", payload.get("instruments", [])
                )

                for row in rows if isinstance(rows, list) else []:
                    if not isinstance(row, dict):
                        continue
                    if row.get("segment") not in allowed_segments:
                        continue
                    if str(row.get("instrument_type") or "").upper() != "FUT":
                        continue
                    row_underlying = str(row.get("underlying_symbol") or "").upper()
                    trading_symbol = str(row.get("trading_symbol") or "").upper()
                    if (row_underlying != underlying
                            and not trading_symbol.startswith(f"{underlying} FUT")):
                        continue

                    expiry_raw = row.get("expiry")
                    expiry = None
                    try:
                        if isinstance(expiry_raw, (int, float)):
                            expiry = datetime.fromtimestamp(float(expiry_raw) / 1000, IST).date()
                        elif expiry_raw:
                            expiry = datetime.fromisoformat(str(expiry_raw)[:10]).date()
                    except (TypeError, ValueError, OverflowError):
                        expiry = None
                    if expiry and expiry >= today and row.get("instrument_key"):
                        candidates.append((expiry, row, exchange))
            except Exception as exc:
                source_errors.append(f"{exchange}: {type(exc).__name__}")

            # Upstox labels NSE currency derivatives as NCD_FO; try MCX only as fallback.
            if candidates:
                break

        if not candidates:
            detail = "; ".join(source_errors) or "no matching unexpired contract"
            raise RuntimeError(
                f"No unexpired {underlying} FUT contract found in Upstox instrument master ({detail})."
            )

        expiry, row, exchange = min(candidates, key=lambda x: x[0])
        _MACRO_INSTRUMENT_CACHE.update({
            "loaded_at": now,
            key_field: row["instrument_key"],
            symbol_field: row.get("trading_symbol") or f"{underlying} FUT",
            expiry_field: expiry.isoformat(),
            f"{cache_key}_exchange": exchange,
        })
        return {
            "instrument_key": _MACRO_INSTRUMENT_CACHE[key_field],
            "trading_symbol": _MACRO_INSTRUMENT_CACHE[symbol_field],
            "expiry": _MACRO_INSTRUMENT_CACHE[expiry_field],
            "exchange": exchange,
        }


def _resolve_mcx_crude_instrument():
    return _resolve_macro_future_instrument("CRUDEOIL")


def _resolve_usdinr_future_instrument():
    return _resolve_macro_future_instrument("USDINR")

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

def _normalise_market_quote(item):
    last = float(item["last_price"])
    net = item.get("net_change")
    if net is None:
        close = (item.get("ohlc") or {}).get("close")
        net = last - float(close) if close not in (None, 0, "0") else None
    net = float(net) if net is not None else None
    prev = last - net if net is not None else None
    pct = (net / prev * 100) if net is not None and prev not in (None, 0) else None
    return {"last_price": last, "change": net, "change_pct": pct,
            "open": (item.get("ohlc") or {}).get("open"), "high": (item.get("ohlc") or {}).get("high"),
            "low": (item.get("ohlc") or {}).get("low"), "previous_close": (item.get("ohlc") or {}).get("close"),
            "timestamp": item.get("timestamp") or item.get("last_trade_time")}


def _db():
    c = sqlite3.connect(DB_PATH, timeout=30)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA busy_timeout=30000")
    return c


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
def index(request: Request):
    if not WEB_USERNAME or not WEB_PASSWORD:
        raise HTTPException(status_code=503, detail="Web terminal credentials are not configured.")
    token = request.cookies.get("finandata_session")
    if not _mobile_username_from_token(token):
        return RedirectResponse("/login", status_code=303)
    # Keep the terminal response private and prevent stale UI versions being cached.
    return FileResponse(
        STATIC_DIR / "index.html",
        headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
                 "Pragma": "no-cache", "Expires": "0"},
    )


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
    _ensure_news_summaries(5)
    with _db() as c:
        news_count = c.execute("SELECT COUNT(*) FROM news").fetchone()[0]
        latest = c.execute("SELECT published,collected_at,title,source,summary,sentiment_label,market_impact,impact_direction,importance,impact_reason,COALESCE(resolved_url,link) AS link FROM news ORDER BY COALESCE(julianday(published),julianday(collected_at),0) DESC, rowid DESC LIMIT 5").fetchall()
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


def _next_nse_usdinr_expiry(now=None):
    """Nearest Friday currency-futures expiry; NSE weekly contracts expire Friday."""
    now = now or datetime.now(IST)
    days_ahead = (4 - now.weekday()) % 7
    expiry = now.date() + timedelta(days=days_ahead)
    # NSE currency futures expire at 12:30 IST on expiry day. After that time,
    # select the following Friday rather than querying an already-expired series.
    if days_ahead == 0 and now.time() >= datetime.strptime("12:30", "%H:%M").time():
        expiry += timedelta(days=7)
    return expiry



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
        result = {"updated_at": datetime.now(IST).isoformat(), "us10y": None}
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
                if segment != "GLOBAL_INDEX" or not token.strip():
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
    """Read-only Upstox global index quotes; commodities use exchange futures."""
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
    # USD/INR spot reference from Yahoo Finance. The public NSE quote
    # endpoint returned HTTP 404 in the deployed environment, so do not call it.
    # Yahoo's USDINR=X ticker is the primary pair; INR=X is a symbol fallback.
    try:
        try:
            fx_quote = _yahoo_chart_snapshot("USDINR=X", "USD / INR", scale=1.0)
            fx_symbol = "USDINR=X"
        except Exception as primary_exc:
            try:
                fx_quote = _yahoo_chart_snapshot("INR=X", "USD / INR", scale=1.0)
                fx_symbol = "INR=X"
            except Exception as fallback_exc:
                raise RuntimeError(
                    f"Yahoo USDINR=X failed ({type(primary_exc).__name__}); "
                    f"INR=X fallback failed ({type(fallback_exc).__name__})"
                ) from fallback_exc
        result["usd_inr"] = {
            **fx_quote,
            "symbol": "USD / INR",
            "ticker": fx_symbol,
            "source": f"Yahoo Finance FX ({fx_symbol})",
            "frequency": "Indicative FX spot snapshot; provider may delay quotes",
            "note": "Reference spot rate, not an NSE USDINR futures contract or an executable trading price.",
        }
    except Exception as exc:
        result["usd_inr"] = {
            "error": f"{type(exc).__name__}: {str(exc)[:180]}",
            "source": "Yahoo Finance FX",
            "frequency": "Unavailable",
            "note": "USD/INR spot quote could not be retrieved from either Yahoo Finance ticker.",
        }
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
                result["quotes"][name] = {**_normalise_market_quote(item), "instrument_key": key}
            else:
                result["quotes"][name] = {"error": "No quote returned for this index.", "instrument_key": key}
    except Exception as exc:
        message = f"{type(exc).__name__}: {str(exc)[:180]}"
        for name, key in keys.items():
            result["quotes"][name] = {"error": message, "instrument_key": key}
    return result


@app.get("/api/market")
def market_data(symbol: str = "NIFTY", interval: int = 5, _: str = Depends(_auth)):
    """Read-only index candles, trend/momentum/volatility indicators and key price zones."""
    symbol = symbol.upper().replace(" ", "")
    if symbol not in ("NIFTY", "BANKNIFTY"):
        raise HTTPException(status_code=400, detail="Supported symbols: NIFTY and BANKNIFTY.")
    if interval not in (1, 5, 15):
        raise HTTPException(status_code=400, detail="Chart interval must be 1, 5 or 15 minutes.")
    try:
        import main as market_service
        key = os.getenv("NIFTY_INSTRUMENT_KEY", "NSE_INDEX|Nifty 50") if symbol == "NIFTY" else os.getenv("BANKNIFTY_INSTRUMENT_KEY", "NSE_INDEX|Nifty Bank")
        raw = list(reversed(market_service.fetch_candles_history(key, interval, 15) or []))
        indicator_candles = []
        for row in raw:
            try:
                indicator_candles.append({"time": str(row[0]), "open": float(row[1]), "high": float(row[2]),
                                          "low": float(row[3]), "close": float(row[4]), "volume": float(row[5] or 0)})
            except (IndexError, TypeError, ValueError):
                continue
        if not indicator_candles:
            return {"symbol": symbol, "error": "No candles returned by the market-data provider.",
                    "candles": [], "ltp": None, "as_of": datetime.now(IST).isoformat()}

        candles = indicator_candles[-240:]
        closes = [x["close"] for x in indicator_candles]
        highs = [x["high"] for x in indicator_candles]
        lows = [x["low"] for x in indicator_candles]
        volumes = [x["volume"] for x in indicator_candles]

        def ema(values, period):
            if len(values) < period: return None
            alpha = 2.0 / (period + 1)
            value = sum(values[:period]) / period
            for v in values[period:]: value = alpha * v + (1-alpha) * value
            return value

        def rsi(values, period=14):
            if len(values) <= period: return None
            changes = [values[i]-values[i-1] for i in range(1, len(values))]
            gains = [max(v, 0) for v in changes]
            losses = [max(-v, 0) for v in changes]
            ag, al = sum(gains[:period])/period, sum(losses[:period])/period
            for i in range(period, len(gains)):
                ag = (ag*(period-1)+gains[i])/period
                al = (al*(period-1)+losses[i])/period
            if al == 0: return 100.0 if ag else 50.0
            return 100 - 100/(1+ag/al)

        def atr(rows, period=14):
            if len(rows) <= period: return None
            trs=[]
            for i, row in enumerate(rows):
                tr=max(row["high"]-row["low"], abs(row["high"]-rows[i-1]["close"]), abs(row["low"]-rows[i-1]["close"])) if i else row["high"]-row["low"]
                trs.append(tr)
            value=sum(trs[1:period+1])/period
            for tr in trs[period+1:]: value=(value*(period-1)+tr)/period
            return value

        def macd(values):
            if len(values) < 35: return {"line":None,"signal":None,"histogram":None}
            fast=[]; slow=[]
            for i in range(len(values)):
                fast.append(ema(values[:i+1],12))
                slow.append(ema(values[:i+1],26))
            line=[a-b for a,b in zip(fast,slow) if a is not None and b is not None]
            signal=ema(line,9) if len(line)>=9 else None
            ml=line[-1] if line else None
            return {"line":ml,"signal":signal,"histogram":(ml-signal) if ml is not None and signal is not None else None}

        def adx(rows, period=14):
            if len(rows) < period*2+1: return None
            tr=[]; plus=[]; minus=[]
            for i in range(1,len(rows)):
                cur, prev=rows[i],rows[i-1]
                up=cur["high"]-prev["high"]; down=prev["low"]-cur["low"]
                plus.append(up if up>down and up>0 else 0.0)
                minus.append(down if down>up and down>0 else 0.0)
                tr.append(max(cur["high"]-cur["low"],abs(cur["high"]-prev["close"]),abs(cur["low"]-prev["close"])))
            sm_tr=sum(tr[:period]); sp=sum(plus[:period]); sm=sum(minus[:period]); dxs=[]
            for i in range(period,len(tr)):
                if i>period:
                    sm_tr=sm_tr-sm_tr/period+tr[i]; sp=sp-sp/period+plus[i]; sm=sm-sm/period+minus[i]
                pdi=100*sp/sm_tr if sm_tr else 0; mdi=100*sm/sm_tr if sm_tr else 0
                dxs.append(100*abs(pdi-mdi)/(pdi+mdi) if pdi+mdi else 0)
            if len(dxs)<period: return None
            val=sum(dxs[:period])/period
            for d in dxs[period:]: val=(val*(period-1)+d)/period
            return val

        def round_or_none(v): return round(float(v),2) if v is not None else None

        latest_session=str(indicator_candles[-1]["time"])[:10]
        session=[x for x in indicator_candles if str(x["time"])[:10]==latest_session]

        # NIFTY/BANKNIFTY spot-index candles commonly carry zero volume. In that
        # case calculate VWAP and relative volume from the configured futures
        # contract, never from fabricated index volume.
        volume_source = "index candles"
        volume_rows = indicator_candles
        if not any(x["volume"] > 0 for x in session):
            fut_key = (getattr(market_service, "NIFTY_FUT_KEY", "") if symbol == "NIFTY"
                       else getattr(market_service, "BANKNIFTY_FUT_KEY", ""))
            volume_rows = []
            if fut_key:
                try:
                    fut_raw = list(reversed(market_service.fetch_candles_history(fut_key, interval, 15) or []))
                    for row in fut_raw:
                        try:
                            volume_rows.append({"time": str(row[0]), "open": float(row[1]), "high": float(row[2]),
                                                "low": float(row[3]), "close": float(row[4]), "volume": float(row[5] or 0)})
                        except (IndexError, TypeError, ValueError):
                            continue
                    if any(x["volume"] > 0 for x in volume_rows):
                        volume_source = f"{symbol} futures"
                    else:
                        volume_rows = []
                except Exception as exc:
                    volume_rows = []
                    volume_source = f"Futures volume unavailable: {type(exc).__name__}"
            else:
                volume_source = "Unavailable — configure the matching *_FUTURES_INSTRUMENT_KEY"

        volume_session = [x for x in volume_rows if str(x["time"])[:10] == latest_session]
        vol_sum = sum(x["volume"] for x in volume_session)
        vwap = (sum(((x["high"]+x["low"]+x["close"])/3)*x["volume"] for x in volume_session)/vol_sum
                if vol_sum else None)
        current_atr=atr(indicator_candles)
        bb_mid=sum(closes[-20:])/20 if len(closes)>=20 else None
        bb_std=(sum((v-bb_mid)**2 for v in closes[-20:])/20)**0.5 if bb_mid is not None else None
        m=macd(closes)
        e20,e50,e200=ema(closes,20),ema(closes,50),ema(closes,200)
        r=rsi(closes); a=adx(indicator_candles)

        # Compare the latest futures bar with the average volume at the same
        # intraday time over prior sessions; this avoids mixing open/close
        # volume with midday volume.
        relative_vol = None
        if volume_rows:
            latest_bar = volume_rows[-1]
            latest_hhmm = str(latest_bar["time"])[11:16]
            prior_same_time = [x["volume"] for x in volume_rows[:-1]
                               if str(x["time"])[:10] < latest_session
                               and str(x["time"])[11:16] == latest_hhmm
                               and x["volume"] > 0]
            if prior_same_time:
                avg_same_time = sum(prior_same_time[-10:]) / len(prior_same_time[-10:])
                if avg_same_time > 0:
                    relative_vol = latest_bar["volume"] / avg_same_time

        ltp, quote_source, quote_error = None, "last candle close", None
        try:
            q=market_service.up_get("/v2/market-quote/ltp",params={"instrument_key":key})
            qdata=q.get("data",q) if isinstance(q,dict) else {}; item=qdata.get(key) if isinstance(qdata,dict) else None
            if item is None and isinstance(qdata,dict) and qdata: item=next(iter(qdata.values()))
            if isinstance(item,dict) and item.get("last_price") is not None:
                ltp=float(item["last_price"]); quote_source="Upstox LTP quote"
        except Exception as exc: quote_error=f"{type(exc).__name__}: {str(exc)[:180]}"
        if ltp is None: ltp=closes[-1]

        daily_rows=[]
        try:
            daily_raw=market_service.fetch_daily_candles(key, 90) or []
            for row in daily_raw:
                try: daily_rows.append({"time":str(row[0]),"open":float(row[1]),"high":float(row[2]),"low":float(row[3]),"close":float(row[4]),"volume":float(row[5] or 0)})
                except (IndexError,TypeError,ValueError): continue
        except Exception: daily_rows=[]
        daily_rows=sorted(daily_rows,key=lambda x:x["time"])
        daily_levels=None; support=[]; resistance=[]; previous={}
        if len(daily_rows)>=2:
            prev=daily_rows[-2]
            try:
                piv=market_service.pivot_levels(prev["high"],prev["low"],prev["close"])
                daily_levels={k:round(float(v),2) for k,v in piv.items()}
                pp=(prev["high"]+prev["low"]+prev["close"])/3
                bc=(prev["high"]+prev["low"])/2
                tc=2*pp-bc
                daily_levels.update({"cpr_pivot":round(pp,2),"cpr_bc":round(min(bc,tc),2),"cpr_tc":round(max(bc,tc),2),"cpr_width":round(abs(tc-bc),2)})
            except Exception: daily_levels=None
            previous={"pdh":round(prev["high"],2),"pdl":round(prev["low"],2),"pdc":round(prev["close"],2)}
            if len(daily_rows)>=6:
                previous_week=daily_rows[-6:-1]
                previous["pwh"]=round(max(x["high"] for x in previous_week),2)
                previous["pwl"]=round(min(x["low"] for x in previous_week),2)
            # Confirmed 2-left / 2-right daily swing points; only completed bars are used.
            swings=[]
            for i in range(2,len(daily_rows)-2):
                w=daily_rows[i-2:i+3]; bar=daily_rows[i]
                if bar["high"]==max(x["high"] for x in w): swings.append(("R",bar["high"]))
                if bar["low"]==min(x["low"] for x in w): swings.append(("S",bar["low"]))
            px=float(ltp)
            below=sorted([v for t,v in swings if t=="S" and v<px],reverse=True)
            above=sorted([v for t,v in swings if t=="R" and v>px])
            # Include pivot levels as confluence candidates, then retain nearest zones.
            if daily_levels:
                below += [daily_levels[k] for k in ("s1","s2") if k in daily_levels and daily_levels[k]<px]
                above += [daily_levels[k] for k in ("r1","r2") if k in daily_levels and daily_levels[k]>px]
            def zones(vals):
                out=[]
                for v in sorted(set(round(x,2) for x in vals)):
                    if out and abs(v-out[-1]["mid"])/max(v,1)*100 <= 0.22:
                        out[-1]["low"]=round(min(out[-1]["low"],v),2); out[-1]["high"]=round(max(out[-1]["high"],v),2); out[-1]["mid"]=round((out[-1]["low"]+out[-1]["high"])/2,2); out[-1]["signals"]+=1
                    else: out.append({"low":v,"high":v,"mid":v,"signals":1})
                return sorted(out,key=lambda z:abs(z["mid"]-px))[:3]
            support=zones(below); resistance=zones(above)

        # First 15-minute opening range from the selected intraday candle interval.
        today=[x for x in indicator_candles if str(x["time"])[:10]==latest_session]
        opening=today[:max(1,15//interval)]
        opening_range={"high":round(max(x["high"] for x in opening),2),"low":round(min(x["low"] for x in opening),2)} if len(opening)>=max(1,15//interval) else None
        trend="Bullish" if e20 is not None and e50 is not None and e20>e50 else ("Bearish" if e20 is not None and e50 is not None else "Unavailable")
        bias="Sideways"
        if trend=="Bullish" and (r is None or r>=50) and (m["histogram"] is None or m["histogram"]>=0): bias="Bullish"
        elif trend=="Bearish" and (r is None or r<=50) and (m["histogram"] is None or m["histogram"]<=0): bias="Bearish"
        return {"symbol":symbol,"instrument_key":key,"ltp":ltp,"quote_source":quote_source,"quote_error":quote_error,
                "interval":interval,"candles":candles,
                "history_candles":len(indicator_candles),
                "indicator_warmup":{"ema20":len(indicator_candles)>=20,"ema50":len(indicator_candles)>=50,
                                    "ema200":len(indicator_candles)>=200,"adx14":len(indicator_candles)>=29},
                "technicals":{"ema20":round_or_none(e20),"ema50":round_or_none(e50),"ema200":round_or_none(e200),
                    "rsi14":round_or_none(r),"vwap":round_or_none(vwap),"macd":{k:round_or_none(v) for k,v in m.items()},
                    "adx14":round_or_none(a),"atr14":round_or_none(current_atr),
                    "bollinger":{"middle":round_or_none(bb_mid),"upper":round_or_none(bb_mid+2*bb_std if bb_mid is not None else None),"lower":round_or_none(bb_mid-2*bb_std if bb_mid is not None else None)},
                    "relative_volume":round_or_none(relative_vol),"volume_source":volume_source,
                    "trend":trend,"market_bias":bias,
                    "vwap_position":"Above VWAP" if vwap is not None and (volume_rows[-1]["close"] if volume_rows else closes[-1])>vwap else ("Below VWAP" if vwap is not None else "Unavailable")},
                "levels":daily_levels,"major_levels":{"support":support,"resistance":resistance},
                "previous_session":previous,"opening_range_15m":opening_range,
                "as_of":datetime.now(IST).isoformat(),"candle_time":candles[-1]["time"],
                "notes":{"indicator_timeframe":f"{interval}-minute candles","major_levels_source":"Confirmed daily swing highs/lows with daily pivot confluence","major_levels_note":"Zones are calculated from available daily history; levels may be unavailable if historical candles are insufficient."}}
    except Exception as exc:
        return {"symbol":symbol,"error":f"{type(exc).__name__}: {str(exc)[:240]}","candles":[],"ltp":None,"as_of":datetime.now(IST).isoformat()}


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




@app.get("/api/oi-analysis")
def oi_analysis(symbol: str = "NIFTY", count: int = 3, _: str = Depends(_auth)):
    """Read-only multi-expiry OI snapshot with changes measured from prior dashboard polls."""
    symbol = symbol.upper().replace(" ", "")
    if symbol not in ("NIFTY", "BANKNIFTY"):
        raise HTTPException(status_code=400, detail="OI analysis supports NIFTY and BANKNIFTY.")
    count = max(1, min(int(count), 3))
    try:
        sym, underlying_key, dates, _contracts = option_desk.expiries(symbol)
        selected = dates[:count]
        if not selected:
            raise RuntimeError("No upcoming option expiries returned by Upstox.")

        with _db() as conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS oi_snapshots(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL,
                symbol TEXT NOT NULL,
                expiry TEXT NOT NULL,
                payload TEXT NOT NULL
            )""")

        expiry_results = []
        for expiry in selected:
            chain_payload = option_desk._up_get(
                "/v2/option/chain", {"instrument_key": underlying_key, "expiry_date": expiry}
            )
            chain_rows = option_desk._rows(chain_payload, ("option_chain", "data", "chain"))
            strikes = []
            spot = None
            for row in chain_rows:
                try:
                    strike = float(row.get("strike_price") or 0)
                    ce = option_desk._opt(row, "CE")
                    pe = option_desk._opt(row, "PE")
                    if spot is None and row.get("underlying_spot_price") is not None:
                        spot = float(row.get("underlying_spot_price"))
                    strikes.append({
                        "strike": strike,
                        "ce_oi": float(ce.get("oi") or 0),
                        "pe_oi": float(pe.get("oi") or 0),
                        "ce_volume": float(ce.get("volume") or 0),
                        "pe_volume": float(pe.get("volume") or 0),
                        "ce_ltp": float(ce.get("ltp") or 0),
                        "pe_ltp": float(pe.get("ltp") or 0),
                    })
                except (TypeError, ValueError):
                    continue
            strikes.sort(key=lambda x: x["strike"])
            if not strikes:
                expiry_results.append({"expiry": expiry, "status": "EMPTY", "error": "No strike rows returned."})
                continue

            previous_payload = None
            previous_ts = None
            with _db() as conn:
                previous = conn.execute(
                    "SELECT ts,payload FROM oi_snapshots WHERE symbol=? AND expiry=? ORDER BY id DESC LIMIT 1",
                    (sym, expiry),
                ).fetchone()
                if previous:
                    previous_ts = previous["ts"]
                    # Do not compare today's data with a snapshot from an earlier session.
                    if str(previous_ts)[:10] == datetime.now(IST).date().isoformat():
                        try:
                            previous_payload = json.loads(previous["payload"])
                        except Exception:
                            previous_payload = None

            previous_by_strike = {
                round(float(x.get("strike") or 0), 2): x
                for x in (previous_payload or {}).get("strike_rows", [])
            }
            for item in strikes:
                prior = previous_by_strike.get(round(item["strike"], 2))
                item["ce_oi_change"] = (item["ce_oi"] - float(prior.get("ce_oi") or 0)) if prior else None
                item["pe_oi_change"] = (item["pe_oi"] - float(prior.get("pe_oi") or 0)) if prior else None

            call_oi = sum(x["ce_oi"] for x in strikes)
            put_oi = sum(x["pe_oi"] for x in strikes)
            pcr = put_oi / call_oi if call_oi else None
            max_call = max(strikes, key=lambda x: x["ce_oi"])
            max_put = max(strikes, key=lambda x: x["pe_oi"])
            max_pain = min(
                strikes,
                key=lambda candidate: sum(
                    x["ce_oi"] * max(candidate["strike"] - x["strike"], 0)
                    + x["pe_oi"] * max(x["strike"] - candidate["strike"], 0)
                    for x in strikes
                ),
            )

            def ranked_change(side, positive=True):
                field = f"{side}_oi_change"
                valid = [x for x in strikes if x[field] is not None and
                         ((x[field] > 0) if positive else (x[field] < 0))]
                valid.sort(key=lambda x: x[field], reverse=positive)
                return [{"strike": x["strike"], "oi_change": x[field],
                         "oi": x[f"{side}_oi"]} for x in valid[:5]]

            result = {
                "expiry": expiry, "status": "OK", "spot": spot,
                "call_oi": call_oi, "put_oi": put_oi, "pcr": pcr,
                "call_oi_change": (sum(x["ce_oi_change"] or 0 for x in strikes)
                                   if previous_payload else None),
                "put_oi_change": (sum(x["pe_oi_change"] or 0 for x in strikes)
                                  if previous_payload else None),
                "max_call_oi_strike": max_call["strike"],
                "max_put_oi_strike": max_put["strike"],
                "max_pain": max_pain["strike"],
                "top_call_buildup": ranked_change("ce", True),
                "top_put_buildup": ranked_change("pe", True),
                "top_call_unwinding": ranked_change("ce", False),
                "top_put_unwinding": ranked_change("pe", False),
                "strike_rows": strikes,
                "change_basis": "Since previous same-day Finandata snapshot" if previous_payload else "Baseline snapshot — changes populate after next poll",
                "previous_snapshot_at": previous_ts if previous_payload else None,
            }
            snapshot_payload = {"strike_rows": [
                {k: x[k] for k in ("strike", "ce_oi", "pe_oi")} for x in strikes
            ]}
            with _db() as conn:
                conn.execute(
                    "INSERT INTO oi_snapshots(ts,symbol,expiry,payload) VALUES(?,?,?,?)",
                    (datetime.now(IST).isoformat(), sym, expiry, json.dumps(snapshot_payload)),
                )
                conn.execute("DELETE FROM oi_snapshots WHERE id NOT IN (SELECT id FROM oi_snapshots ORDER BY id DESC LIMIT 3000)")
            expiry_results.append(result)

        return {
            "symbol": sym, "underlying_key": underlying_key,
            "spot": next((x.get("spot") for x in expiry_results if x.get("spot") is not None), None),
            "expiries": expiry_results,
            "as_of": datetime.now(IST).isoformat(),
            "note": "OI is a broker snapshot. OI change is measured against the previous same-day Finandata snapshot, not the prior exchange close. Max pain is an OI-derived estimate, not a forecast.",
        }
    except HTTPException:
        raise
    except Exception as exc:
        return {"symbol": symbol, "error": f"{type(exc).__name__}: {str(exc)[:240]}",
                "expiries": [], "as_of": datetime.now(IST).isoformat()}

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
        ce_lot, ce_meta = option_desk._lot_and_meta(_contracts, expiry, strike, "CE")
        pe_lot, pe_meta = option_desk._lot_and_meta(_contracts, expiry, strike, "PE")
        data.append({"strike": strike, "ce": ce, "pe": pe,
                     "ce_lot_size": ce_lot, "pe_lot_size": pe_lot,
                     "ce_tick_size": float(ce_meta.get("tick_size") or 0.05),
                     "pe_tick_size": float(pe_meta.get("tick_size") or 0.05)})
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
    return out


def _parse_option_position(position):
    name = str(position.get("trading_symbol") or position.get("tradingsymbol") or position.get("symbol") or "").upper().replace("_", " ")
    name = re.sub(r"\s+", " ", name).strip()
    underlying = "BANKNIFTY" if "BANKNIFTY" in name else ("NIFTY" if "NIFTY" in name else None)
    side_match = re.search(r"(CE|PE)$", name)
    strike_match = re.search(r"(\d{4,6}(?:\.\d+)?)\s*(?:CE|PE)$", name)
    expiry_match = re.search(r"(\d{4}-\d{2}-\d{2}|\d{1,2}\s*[A-Z]{3}\s*\d{2,4}|\d{1,2}[A-Z]{3}\d{2,4})", name)
    expiry = None
    # NSE compact monthly symbol, e.g. NIFTY26D1524500PE:
    # YY + month code (1-9, O=Oct, N=Nov, D=Dec) + DD + strike + CE/PE.
    compact = re.match(r"^(NIFTY|BANKNIFTY)(\d{2})([1-9OND])(\d{1,2})(\d{4,6})(CE|PE)$", name.replace(" ", ""))
    if compact:
        month_code = compact.group(3)
        month = int(month_code) if month_code.isdigit() else {"O": 10, "N": 11, "D": 12}[month_code]
        try:
            expiry = date(2000 + int(compact.group(2)), month, int(compact.group(4))).isoformat()
        except ValueError:
            return None
        strike_value = float(compact.group(5))
    else:
        if not (underlying and side_match and strike_match and expiry_match):
            return None
        raw_expiry = re.sub(r"\s+", "", expiry_match.group(1))
        try:
            if "-" in raw_expiry:
                expiry = datetime.strptime(raw_expiry, "%Y-%m-%d").date().isoformat()
            else:
                expiry = datetime.strptime(raw_expiry, "%d%b%y" if len(raw_expiry) <= 7 else "%d%b%Y").date().isoformat()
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
    if qty == 0 or avg <= 0:
        return None
    return {"underlying": underlying, "expiry": expiry, "strike": strike_value,
            "type": compact.group(6) if compact else side_match.group(1), "quantity": qty, "average_price": avg,
}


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
    """Read spot and per-contract IVs from the live Upstox option chain."""
    try:
        _symbol, _key, _contracts, rows = option_desk._chain(underlying, expiry)
        values = [float(row.get("underlying_spot_price")) for row in rows
                  if row.get("underlying_spot_price") not in (None, "", 0, "0")]
        ivs = {}
        for row in rows:
            try:
                strike = float(row.get("strike_price") or 0)
            except (TypeError, ValueError):
                continue
            for side in ("CE", "PE"):
                try:
                    iv = option_desk._opt(row, side).get("iv")
                    if iv is not None and float(iv) > 0:
                        ivs[(round(strike, 4), side)] = float(iv)
                except Exception:
                    pass
        return {"spot": values[0] if values else None, "ivs": ivs,
                "source": "Upstox option chain", "as_of": datetime.now(IST).isoformat()}
    except Exception as exc:
        return {"spot": None, "ivs": {}, "source": "Unavailable", "error": str(exc),
                "as_of": datetime.now(IST).isoformat()}


def _positions_daily_time_scenarios(legs, spot, expiry, iv_shift=0.0, points=121):
    """Daily calendar-date MTM curves using Black-Scholes and live chain IV snapshots."""
    if not spot or float(spot) <= 0:
        return [], "Daily MTM unavailable: current underlying spot could not be retrieved."
    try:
        expiry_date = date.fromisoformat(str(expiry)[:10])
    except ValueError:
        return [], "Daily MTM unavailable: expiry date could not be parsed."
    today = datetime.now(IST).date()
    if expiry_date < today:
        return [], "Daily MTM unavailable: the selected expiry has passed."
    days_left = (expiry_date - today).days
    if days_left > 120:
        return [], "Daily MTM unavailable: selected expiry is more than 120 calendar days away."
    model_legs = []
    for leg in legs:
        try:
            iv = float(leg.get("iv") or 0)
        except (TypeError, ValueError):
            iv = 0.0
        if iv > 3:
            iv /= 100.0
        iv += float(iv_shift or 0.0) / 100.0
        if iv <= 0.01 or iv > 5:
            return [], f"Daily MTM unavailable: valid live implied volatility is missing for {leg.get('symbol') or leg.get('strike')} {leg.get('type')}."
        model_legs.append((leg, iv))
    strikes = [float(x.get("strike") or 0) for x in legs if float(x.get("strike") or 0) > 0]
    center = float(spot)
    span = max(center * 0.06, (max(strikes)-min(strikes))*1.5 if strikes else 0, 100.0)
    lo, hi = max(0.0, center-span), center+span
    rate = float(os.getenv("STRATEGY_RISK_FREE_RATE", "0.06"))
    scenarios = []
    for elapsed in range(days_left + 1):
        scenario_date = today + timedelta(days=elapsed)
        remaining = max((expiry_date-scenario_date).days, 0)
        years = remaining / 365.0
        curve = []
        for i in range(points):
            underlying = lo + (hi-lo)*i/(points-1)
            pnl = 0.0
            for leg, iv in model_legs:
                theoretical = _bs_option_value(underlying, float(leg["strike"]), years, iv,
                                              str(leg.get("type") or "").upper(), rate)
                entry = float(leg.get("price", leg.get("average_price", 0)) or 0)
                qty = abs(float(leg.get("quantity") or 0))
                pnl += ((entry-theoretical) if str(leg.get("action") or "SELL").upper()=="SELL"
                        else (theoretical-entry))*qty
            curve.append({"underlying": round(underlying, 2), "pnl": round(pnl, 2)})
        scenarios.append({"date": scenario_date.isoformat(), "days_elapsed": elapsed,
                          "days_remaining": remaining,
                          "label": f"{scenario_date.strftime('%d %b %Y')} · {remaining} calendar DTE",
                          "payoff": curve, "breakevens": _payoff_breakevens(curve),
                          "pnl_at_spot": _payoff_value_at(curve, spot)})
    return scenarios, ("Indicative daily Black–Scholes MTM. Live Upstox IV is held constant for each leg; "
                       "risk-free rate uses STRATEGY_RISK_FREE_RATE (default 6%), dividend yield is zero. "
                       "Calendar dates include weekends; no charges, slippage, IV/skew changes or early-exercise effects. "
                       "Not a live MTM forecast.")


@app.get("/api/positions/payoff")
def positions_payoff(iv_shift: float = 0.0, _: str = Depends(_auth)):
    """Expiry payoff plus daily indicative MTM scenarios for selected open option legs."""
    if not math.isfinite(float(iv_shift)) or abs(float(iv_shift)) > 100:
        raise HTTPException(status_code=400, detail="IV shift must be between -100 and +100 percentage points.")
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
                "iv": market_snapshot(parsed["underlying"], parsed["expiry"])["ivs"].get((round(float(parsed["strike"]), 4), parsed["type"])),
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
            position_daily_scenarios, position_daily_note = _positions_daily_time_scenarios([leg], position_spot, parsed["expiry"], iv_shift=iv_shift)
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
                "daily_scenarios": position_daily_scenarios, "daily_model_note": position_daily_note,
                "iv_shift": float(iv_shift or 0.0),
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
        daily_scenarios, daily_model_note = _positions_daily_time_scenarios(group["legs"], group_spot, group["expiry"], iv_shift=iv_shift)
        result = {
            "underlying": group["underlying"], "expiry": group["expiry"],
            "spot": group_spot, "pnl_at_spot": _payoff_value_at(curve, group_spot),
            "accounts": sorted(group["accounts"]), "legs_count": len(group["legs"]),
            "legs": group["legs"], "payoff": curve, "breakevens": breakevens,
            "daily_scenarios": daily_scenarios, "daily_model_note": daily_model_note,
            "iv_shift": float(iv_shift or 0.0),
            "max_profit_in_sample": round(max(x["pnl"] for x in curve), 2),
            "max_loss_in_sample": round(min(x["pnl"] for x in curve), 2),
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
        account_daily_scenarios, account_daily_note = _positions_daily_time_scenarios(group["legs"], account_spot, expiry, iv_shift=iv_shift)
        series.append({
            "id": f"ACCOUNT-{account_key}-{underlying}-{expiry}",
            "kind": "account",
            "label": f"{group['account']} · {underlying} · {expiry}",
            "underlying": underlying, "expiry": expiry,
            "account": group["account"], "account_key": account_key,
            "legs_count": len(group["legs"]), "legs": group["legs"],
            "payoff": curve, "breakevens": _payoff_breakevens(curve),
            "daily_scenarios": account_daily_scenarios, "daily_model_note": account_daily_note,
            "iv_shift": float(iv_shift or 0.0),
            "spot": account_spot, "pnl_at_spot": _payoff_value_at(curve, account_spot),
            "max_profit_in_sample": round(max(x["pnl"] for x in curve), 2),
            "max_loss_in_sample": round(min(x["pnl"] for x in curve), 2),
            "greeks": None,
            "note": "Account-specific expiry payoff estimate; excludes charges, slippage and exercise costs.",
        })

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
    raw = body.get("amount")
    try:
        amount = float(raw)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Enter a valid realised P&L amount in rupees.")
    if not math.isfinite(amount):
        raise HTTPException(status_code=400, detail="Amount must be a finite number.")
    trade_day = datetime.now(IST).date().isoformat()
    note = str(body.get("note") or "").strip()[:240]
    with _db() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS manual_daily_realised_pnl(
            trade_date TEXT NOT NULL, account_key TEXT NOT NULL, amount REAL NOT NULL,
            note TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL,
            PRIMARY KEY(trade_date, account_key))""")
        c.execute("""INSERT INTO manual_daily_realised_pnl(trade_date,account_key,amount,note,updated_at)
            VALUES(?,?,?,?,?) ON CONFLICT(trade_date,account_key) DO UPDATE SET
            amount=excluded.amount,note=excluded.note,updated_at=excluded.updated_at""",
            (trade_day, "ZERODHA", amount, note, datetime.now(IST).isoformat()))
    return {"ok": True, "trade_date": trade_day, "account_key": "ZERODHA",
            "amount": amount, "note": note, "message": "Today's manual Zerodha realised P&L saved. It replaces the previous manual value for today."}


@app.get("/api/positions")
def positions(_: str = Depends(_auth)):
    snap = copy_trading.positions_snapshot("ALL")
    def _position_unrealised_pnl(row):
        """Return only open-position MTM; never include already realised P&L."""
        for field in ("unrealised", "unrealised_profit", "unrealised_pnl", "unrealized", "unrealized_pnl"):
            value = row.get(field)
            if value is not None and str(value).strip() != "":
                try:
                    return float(value)
                except (TypeError, ValueError):
                    return None
        # Some broker payloads expose only combined P&L and realised P&L.
        # Derive unrealised only when both components are explicitly present.
        combined = row.get("pnl")
        realised_component = row.get("realised", row.get("realized", row.get("realised_profit", row.get("realized_profit"))))
        if combined is not None and realised_component is not None:
            try:
                return float(combined) - float(realised_component)
            except (TypeError, ValueError):
                return None
        return None

    accounts = []
    all_accounts_ok = True
    combined_open = 0.0
    for acc in snap.get("accounts", []):
        rows = []
        account_pnl = 0.0
        pnl_complete = acc.get("status") == "OK"
        analysis_rows = snap.get("analyses", {}).get(acc.get("key"), {}).get("positions", [])
        for p in acc.get("rows", []):
            pnl = _position_unrealised_pnl(p)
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
    # Closed / realised positions for every configured broker account.
    # Position endpoints are preferred because they provide broker-calculated
    # realised P&L and average buy/sell prices. Zerodha tradebook is used as a
    # fallback when Kite's day-position list is unexpectedly empty or has no
    # closed/partly-closed rows.
    def _cp_num(value, default=0.0):
        try:
            return float(value) if value is not None and str(value).strip() != "" else default
        except (TypeError, ValueError):
            return default

    def _cp_normalize(items, broker):
        output = []
        for item in items:
            if not isinstance(item, dict):
                continue
            net_qty = _cp_num(item.get("quantity", item.get("net_quantity")), 0.0)
            buy_qty = _cp_num(item.get("buy_quantity"), 0.0)
            sell_qty = _cp_num(item.get("sell_quantity"), 0.0)
            realised = _cp_num(item.get("realised", item.get("realized_pnl", item.get("realised_pnl"))), 0.0)
            total_pnl = _cp_num(item.get("pnl"), 0.0)
            # A close is evidenced by executions on both sides, a flat net
            # position with traded quantity, or a non-zero broker realised P&L.
            has_closed_quantity = ((buy_qty > 0 and sell_qty > 0)
                                   or (net_qty == 0 and (buy_qty + sell_qty > 0 or total_pnl != 0)))
            if not has_closed_quantity and realised == 0:
                continue
            booked = realised
            if booked == 0 and net_qty == 0 and total_pnl != 0:
                booked = total_pnl
            output.append({
                "symbol": item.get("trading_symbol") or item.get("tradingsymbol") or item.get("symbol") or "—",
                "exchange": item.get("exchange") or "—",
                "product": item.get("product") or "—",
                "buy_quantity": buy_qty if item.get("buy_quantity") is not None else None,
                "sell_quantity": sell_qty if item.get("sell_quantity") is not None else None,
                "buy_price": item.get("buy_price", item.get("average_buy_price")),
                "sell_price": item.get("sell_price", item.get("average_sell_price")),
                "net_quantity": net_qty,
                "realised_pnl": booked,
                "fully_closed": net_qty == 0,
                "source": broker,
            })
        return output

    def _cp_kite_tradebook_rows(trades):
        # Reconstruct closed quantities from today's executed Kite trades using
        # FIFO matching. This is only a detail fallback; positions API P&L wins.
        grouped = {}
        for trade in trades if isinstance(trades, list) else []:
            if not isinstance(trade, dict):
                continue
            symbol = trade.get("tradingsymbol") or trade.get("symbol")
            exchange = trade.get("exchange") or "—"
            product = trade.get("product") or "—"
            side = str(trade.get("transaction_type") or trade.get("side") or "").upper()
            qty = abs(_cp_num(trade.get("quantity"), 0.0))
            price = _cp_num(trade.get("average_price", trade.get("price")), 0.0)
            if not symbol or side not in ("BUY", "SELL") or qty <= 0 or price <= 0:
                continue
            key = (str(exchange), str(symbol), str(product))
            grouped.setdefault(key, []).append(dict(trade, _side=side, _qty=qty, _price=price))

        result = []
        for (exchange, symbol, product), rows in grouped.items():
            rows.sort(key=lambda x: str(x.get("exchange_timestamp") or x.get("fill_timestamp") or x.get("order_timestamp") or ""))
            queue = []  # FIFO lots: [signed quantity, price]
            buy_qty = sell_qty = buy_value = sell_value = closed_qty = realised = 0.0
            for trade in rows:
                qty, price, side = trade["_qty"], trade["_price"], trade["_side"]
                if side == "BUY":
                    buy_qty += qty; buy_value += qty * price
                    signed = qty
                else:
                    sell_qty += qty; sell_value += qty * price
                    signed = -qty
                remaining = abs(signed)
                while remaining > 1e-9 and queue and queue[0][0] * signed < 0:
                    lot_qty, lot_price = queue[0]
                    matched = min(abs(lot_qty), remaining)
                    if lot_qty > 0:  # long opened by BUY, closed by SELL
                        realised += (price - lot_price) * matched
                    else:            # short opened by SELL, closed by BUY
                        realised += (lot_price - price) * matched
                    closed_qty += matched
                    lot_qty = lot_qty - (matched if lot_qty > 0 else -matched)
                    remaining -= matched
                    if abs(lot_qty) < 1e-9:
                        queue.pop(0)
                    else:
                        queue[0][0] = lot_qty
                if remaining > 1e-9:
                    queue.append([remaining if signed > 0 else -remaining, price])
            if closed_qty <= 0:
                continue
            net_qty = buy_qty - sell_qty
            result.append({
                "symbol": symbol, "exchange": exchange, "product": product,
                "buy_quantity": buy_qty, "sell_quantity": sell_qty,
                "buy_price": buy_value / buy_qty if buy_qty else None,
                "sell_price": sell_value / sell_qty if sell_qty else None,
                "net_quantity": net_qty, "realised_pnl": realised,
                "fully_closed": abs(net_qty) < 1e-9, "source": "Kite tradebook FIFO estimate",
            })
        return result

    closed_positions_by_account = []
    upstox_tokens = {
        "MASTER": copy_trading.MASTER_TOKEN,
        "UPSTOX": copy_trading.UPSTOX_FOLLOWER_TOKEN,
        "UPSTOX2": copy_trading.UPSTOX_FOLLOWER2_TOKEN,
    }
    for cfg in _account_config():
        key = cfg["key"]
        entry = {"key": key, "label": cfg["label"], "broker": cfg["broker"],
                 "status": "UNAVAILABLE", "rows": [], "source": None, "error": None}
        try:
            if cfg["broker"] == "Upstox":
                token = upstox_tokens.get(key)
                if not token:
                    raise RuntimeError("Upstox access token is not configured for this account.")
                payload = copy_trading._upstox_request(
                    "GET", "/v2/portfolio/short-term-positions", token,
                    broker_label=f"UPSTOX_{key}")
                position_rows = payload if isinstance(payload, list) else (payload.get("data", []) if isinstance(payload, dict) else [])
                entry["rows"] = _cp_normalize(position_rows, "Upstox positions")
                entry["source"] = "Upstox short-term positions"
                entry["raw_rows"] = len(position_rows)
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
                # Always reconcile against today's executed trades as well.
                # This recovers fully closed break-even rows and symbols omitted
                # from the positions payload, while retaining Kite's realised
                # P&L wherever the positions endpoint supplied it.
                try:
                    trades = copy_trading._kite_request("GET", "/trades")
                    tradebook_rows = _cp_kite_tradebook_rows(trades)
                    entry["tradebook_rows"] = len(trades) if isinstance(trades, list) else 0
                    existing_keys = {(str(r.get("exchange")), str(r.get("symbol")), str(r.get("product"))) for r in entry["rows"]}
                    for trade_row in tradebook_rows:
                        trade_key = (str(trade_row.get("exchange")), str(trade_row.get("symbol")), str(trade_row.get("product")))
                        if trade_key not in existing_keys:
                            entry["rows"].append(trade_row)
                            existing_keys.add(trade_key)
                    if tradebook_rows:
                        entry["source"] = "Kite day positions + tradebook reconciliation"
                    if not entry["rows"] and tradebook_rows:
                        entry["source"] = "Kite tradebook FIFO estimate"
                except Exception as trade_exc:
                    # Keep any valid positions data visible if tradebook is
                    # temporarily unavailable; expose the fallback error.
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
        manual_row = None
        if _table_exists(c, "manual_daily_realised_pnl"):
            found = c.execute("SELECT amount,note,updated_at FROM manual_daily_realised_pnl WHERE trade_date=? AND account_key='ZERODHA'", (trade_day,)).fetchone()
            manual_row = dict(found) if found else None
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
    if manual_row is not None:
        day_known += float(manual_row["amount"])
        day_value_count += 1
        day_rows.append({"account_id": "ZERODHA", "account_name": "Zerodha · Manual entry",
                         "broker": "Zerodha", "segment": "MANUAL", "gross_pnl": manual_row["amount"],
                         "charges": None, "net_pnl": manual_row["amount"], "coverage_status": "MANUAL",
                         "coverage_note": manual_row.get("note") or "User-entered realised P&L; verify against Zerodha ledger.",
                         "updated_at": manual_row.get("updated_at")})
    open_value = combined_open if all_accounts_ok and len(accounts) == 4 else None
    total_value = (float(realised["known_net"]) + float(open_value)) if realised.get("known_net") is not None and open_value is not None else None
    # Today's running P&L = today's captured realised P&L + current open-position MTM.
    # Keep this separate from lifetime realised P&L so historical imports are not included.
    today_total_value = (float(day_known) + float(open_value)) if day_value_count and open_value is not None else None
    today_total_complete = bool(day_rows) and not day_incomplete and all_accounts_ok and len(accounts) == 4
    return {"updated_at": snap.get("updated_at"), "accounts": accounts,
            "closed_positions_by_account": closed_positions_by_account,
            "combined_open_pnl": open_value,
            "open_pnl_complete": all_accounts_ok and len(accounts) == 4,
            "manual_zerodha_realised": ({"amount": float(manual_row["amount"]), "note": manual_row.get("note", ""),
                                         "updated_at": manual_row.get("updated_at")} if manual_row else None),
            "daily_realised": {"trade_date": trade_day, "known_net": day_known if day_value_count else None,
                               "known_value": day_known if day_value_count else None,
                               "complete": bool(day_rows) and not day_incomplete, "gross_only": day_gross_only, "rows": day_rows,
                               "note": ("Today's realised P&L includes broker-reported closed-position values. "
                                        + ("Some account values are before charges; see coverage details. " if day_gross_only else "")
                                        + "A partial figure is shown when a broker cannot provide fully reconciled net P&L." )},
            "today_total_pnl": {"value": today_total_value, "complete": today_total_value is not None and today_total_complete,
                                "note": "Today's realised P&L from daily broker captures + current open-position unrealised MTM. Historical imported P&L is excluded. Coverage may be partial if any account data or charges are unavailable."},
            "total_pnl": {"value": total_value, "complete": total_value is not None and realised.get("complete", False),
                          "note": "Known realised P&L (historical imports plus non-overlapping daily captures) + current open-position P&L. Excludes charges not captured in source data."},
            "realised": realised,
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


@app.get("/api/news")
def news(limit: int = 100, sort: str = "latest", _: str = Depends(_auth)):
    limit = max(1, min(int(limit), 200))
    sort = sort.lower().strip()
    if sort not in ("latest", "oldest", "importance"):
        raise HTTPException(status_code=400, detail="sort must be latest, oldest or importance.")
    _ensure_news_summaries(min(limit, 20))
    chronological = "COALESCE(julianday(published),julianday(collected_at),0)"
    if sort == "oldest":
        order = f"{chronological} ASC, rowid ASC"
    elif sort == "importance":
        order = f"CASE UPPER(COALESCE(importance,'')) WHEN 'HIGH' THEN 3 WHEN 'MEDIUM' THEN 2 WHEN 'LOW' THEN 1 ELSE 0 END DESC, {chronological} DESC, rowid DESC"
    else:
        order = f"{chronological} DESC, rowid DESC"
    with _db() as c:
        rows = c.execute(f"SELECT published,collected_at,title,source,summary,sentiment_label,market_impact,impact_direction,importance,impact_reason,article_status,COALESCE(resolved_url,link) AS link FROM news ORDER BY {order} LIMIT ?", (limit,)).fetchall()
        health = c.execute("SELECT source,status,checked_at,items_seen,error FROM news_source_health ORDER BY source").fetchall()
    return {"items": [dict(x) for x in rows], "sources": [dict(x) for x in health], "sort": sort}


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
    import uvicorn
    port = int(os.getenv("PORT", "10000"))
    config = uvicorn.Config(app, host="0.0.0.0", port=port, log_level=os.getenv("LOG_LEVEL", "info").lower(), access_log=False)
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, name="finandata-web-ui", daemon=True)
    thread.start()
    return thread
