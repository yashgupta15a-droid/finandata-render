"""Private Finandata web terminal.

Runs inside the existing Render process so the same persistent SQLite database,
broker clients, SSH tunnel, risk engine and copy-trading state are reused.
"""
from __future__ import annotations

import hmac
import json
import os
import re
import sqlite3
import threading
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials

import copy_trading
import option_desk
import risk_engine

IST = ZoneInfo("Asia/Kolkata")
BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
DB_PATH = os.getenv("DB_PATH", "/var/data/finandata_v4.db")
WEB_USERNAME = os.getenv("FINANDATA_WEB_USERNAME", "")
WEB_PASSWORD = os.getenv("FINANDATA_WEB_PASSWORD", "")
WEB_CHAT_ID = "finandata-web-terminal"
security = HTTPBasic(auto_error=False)
app = FastAPI(title="Finandata Trading Terminal", docs_url=None, redoc_url=None, openapi_url=None)


def _db():
    c = sqlite3.connect(DB_PATH, timeout=30)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA busy_timeout=30000")
    return c


def _auth(credentials: HTTPBasicCredentials | None = Depends(security)):
    if not WEB_USERNAME or not WEB_PASSWORD:
        raise HTTPException(status_code=503, detail="Web terminal credentials are not configured. Set FINANDATA_WEB_USERNAME and FINANDATA_WEB_PASSWORD in Render.")
    if credentials is None:
        raise HTTPException(status_code=401, detail="Authentication required", headers={"WWW-Authenticate": "Basic"})
    ok_user = hmac.compare_digest(credentials.username.encode(), WEB_USERNAME.encode())
    ok_pass = hmac.compare_digest(credentials.password.encode(), WEB_PASSWORD.encode())
    if not (ok_user and ok_pass):
        raise HTTPException(status_code=401, detail="Invalid credentials", headers={"WWW-Authenticate": "Basic"})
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


@app.get("/healthz")
def healthz():
    return {"ok": True, "service": "finandata-web-terminal", "time": datetime.now(IST).isoformat()}


@app.get("/")
def index(_: str = Depends(_auth)):
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/api/overview")
def overview(_: str = Depends(_auth)):
    with _db() as c:
        news_count = c.execute("SELECT COUNT(*) FROM news").fetchone()[0]
        latest = c.execute("SELECT published,title,source,sentiment_label,market_impact,link FROM news ORDER BY COALESCE(published,collected_at) DESC LIMIT 5").fetchall()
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


@app.get("/api/positions")
def positions(_: str = Depends(_auth)):
    snap = copy_trading.positions_snapshot("ALL")
    accounts = []
    for acc in snap.get("accounts", []):
        rows = []
        for p in acc.get("rows", []):
            rows.append({
                "symbol": p.get("trading_symbol") or p.get("tradingsymbol") or p.get("instrument_key") or p.get("instrument_token"),
                "quantity": p.get("quantity", p.get("net_quantity")),
                "average_price": p.get("average_price", p.get("buy_price")),
                "ltp": p.get("last_price", p.get("ltp")),
                "pnl": copy_trading._position_pnl(p),
                "product": p.get("product"),
            })
        accounts.append({"key": acc.get("key"), "label": acc.get("label"), "role": acc.get("role"),
                         "status": acc.get("status"), "error": acc.get("error"), "positions": rows,
                         "greeks": snap.get("analyses", {}).get(acc.get("key"), {}).get("greeks")})
    combined = snap.get("combined", {})
    return {"updated_at": snap.get("updated_at"), "accounts": accounts,
            "combined_greeks": combined.get("greeks"), "greeks_complete": combined.get("greeks_complete", False)}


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
def news(limit: int = 30, _: str = Depends(_auth)):
    limit = max(1, min(int(limit), 100))
    with _db() as c:
        rows = c.execute("SELECT published,title,source,summary,sentiment_label,market_impact,impact_direction,importance,link FROM news ORDER BY COALESCE(published,collected_at) DESC LIMIT ?", (limit,)).fetchall()
        health = c.execute("SELECT source,status,checked_at,items_seen,error FROM news_source_health ORDER BY source").fetchall()
    return {"items": [dict(x) for x in rows], "sources": [dict(x) for x in health]}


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
        raw_limit_price = body.get("limit_price")
        limit_price = None if raw_limit_price in (None, "") else float(raw_limit_price)
        result = option_desk.create_preview(
            DB_PATH, WEB_CHAT_ID, instruction,
            targets=targets, execution_mode=execution_mode,
            limit_price=limit_price
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    match = re.search(r"PREVIEW\s+([A-F0-9]{8})", result)
    return {"preview_id": match.group(1) if match else None, "message": result}


@app.post("/api/delta/preview", dependencies=[Depends(_auth), Depends(_write_guard)])
def delta_preview(body: dict):
    symbol = str(body.get("symbol") or "NIFTY").upper()
    expiry = str(body.get("expiry") or "")
    lots = int(body.get("lots") or 1)
    targets = body.get("targets")
    if not isinstance(targets, list) or not targets:
        raise HTTPException(status_code=400, detail="Select at least one target account explicitly.")
    result = option_desk.create_delta_preview(DB_PATH, WEB_CHAT_ID, symbol, expiry, lots, targets=targets)
    match = re.search(r"PREVIEW\s+([A-F0-9]{8})", result)
    return {"preview_id": match.group(1) if match else None, "message": result}


@app.post("/api/trades/confirm", dependencies=[Depends(_auth), Depends(_write_guard)])
def trade_confirm(body: dict):
    preview_id = str(body.get("preview_id") or "").upper()
    if not re.fullmatch(r"[A-F0-9]{8}", preview_id):
        raise HTTPException(status_code=400, detail="Invalid preview ID.")
    try:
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
