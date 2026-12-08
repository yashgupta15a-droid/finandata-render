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


def _ensure_news_summaries(limit=8):
    """Populate cached article-grounded summaries for the newest headlines before rendering."""
    try:
        import main as news_service
        with _db() as c:
            rows = c.execute("SELECT * FROM news ORDER BY COALESCE(published,collected_at) DESC LIMIT ?",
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
        latest = c.execute("SELECT published,title,source,summary,sentiment_label,market_impact,impact_direction,importance,impact_reason,COALESCE(resolved_url,link) AS link FROM news ORDER BY COALESCE(published,collected_at) DESC LIMIT 5").fetchall()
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
    """Return cumulative broker-captured realised P&L without disguising partial coverage."""
    if not _table_exists(c, "daily_pnl"):
        return {"known_net": None, "complete": False, "accounts": [], "note": "Daily realised P&L table is not available."}
    rows = c.execute("""SELECT account_id, account_name, broker,
        SUM(CASE WHEN net_pnl IS NOT NULL THEN net_pnl ELSE 0 END) AS known_net,
        COUNT(*) AS records,
        SUM(CASE WHEN net_pnl IS NULL OR UPPER(coverage_status) NOT IN ('COMPLETE','OK','SUCCESS') THEN 1 ELSE 0 END) AS incomplete
        FROM daily_pnl GROUP BY account_id, account_name, broker ORDER BY account_name""").fetchall()
    accounts = [dict(r) for r in rows]
    expected_ids = {
        "53CXHB", "743256", os.getenv("FOLLOWER2_UPSTOX_ACCOUNT_ID", os.getenv("PERF_UPSTOX2_ACCOUNT_ID", "UPSTOX2")), "ES1839"
    }
    observed_ids = {str(a["account_id"]) for a in accounts}
    missing_ids = sorted(expected_ids - observed_ids)
    complete = (bool(accounts) and not missing_ids
                and all(int(a["incomplete"] or 0) == 0 for a in accounts))
    known = sum(float(a["known_net"] or 0) for a in accounts) if accounts else None
    note = ("All four account IDs and all captured rows have complete net coverage. This total begins with the first saved daily sync; "
            "it is not a lifetime total unless historical broker reports have also been imported."
            if complete else
            "Partial coverage: missing accounts " + (", ".join(missing_ids) if missing_ids else "none") +
            "; some broker rows may lack charges or realised data. Known net values are shown separately and must not be treated as the full four-account total.")
    return {"known_net": known, "complete": complete, "accounts": accounts,
            "missing_account_ids": missing_ids, "note": note}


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


@app.get("/api/market")
def market_data(symbol: str = "NIFTY", interval: int = 5, _: str = Depends(_auth)):
    """Read-only NIFTY/BANK NIFTY chart, LTP and technical indicators from Upstox."""
    symbol = symbol.upper().replace(" ", "")
    if symbol not in ("NIFTY", "BANKNIFTY"):
        raise HTTPException(status_code=400, detail="Supported symbols: NIFTY and BANKNIFTY.")
    if interval not in (1, 5, 15):
        raise HTTPException(status_code=400, detail="Chart interval must be 1, 5 or 15 minutes.")
    try:
        import main as market_service
        key = os.getenv("NIFTY_INSTRUMENT_KEY", "NSE_INDEX|Nifty 50") if symbol == "NIFTY" else os.getenv("BANKNIFTY_INSTRUMENT_KEY", "NSE_INDEX|Nifty Bank")
        candles_raw = market_service.fetch_candles(key, interval)
        candles_raw = list(reversed(candles_raw or []))
        candles = []
        for row in candles_raw[-180:]:
            try:
                candles.append({"time": str(row[0]), "open": float(row[1]), "high": float(row[2]),
                                "low": float(row[3]), "close": float(row[4]), "volume": float(row[5] or 0)})
            except (IndexError, TypeError, ValueError):
                continue
        if not candles:
            return {"symbol": symbol, "error": "No candles returned by the market-data provider.",
                    "candles": [], "ltp": None, "as_of": datetime.now(IST).isoformat()}
        closes = [x["close"] for x in candles]
        highs = [x["high"] for x in candles]
        lows = [x["low"] for x in candles]
        volumes = [x["volume"] for x in candles]
        def _ema(values, period):
            if len(values) < period: return None
            alpha = 2.0 / (period + 1)
            value = sum(values[:period]) / period
            for v in values[period:]: value = alpha * v + (1-alpha) * value
            return value
        def _rsi(values, period=14):
            if len(values) <= period: return None
            changes = [values[i]-values[i-1] for i in range(1,len(values))]
            gains = [max(v,0) for v in changes[-period:]]
            losses = [max(-v,0) for v in changes[-period:]]
            avg_gain, avg_loss = sum(gains)/period, sum(losses)/period
            if avg_loss == 0: return 100.0 if avg_gain else 50.0
            return 100 - 100/(1+avg_gain/avg_loss)
        latest_session = str(candles[-1]["time"])[:10]
        session_candles = [x for x in candles if str(x["time"])[:10] == latest_session]
        vwap_den = sum(x["volume"] for x in session_candles)
        vwap = (sum(((x["high"]+x["low"]+x["close"])/3)*x["volume"] for x in session_candles)/vwap_den) if vwap_den else None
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
                "technicals": {"ema20": _ema(closes,20), "ema50": _ema(closes,50),
                               "rsi14": _rsi(closes), "vwap": vwap,
                               "trend": "Bullish" if _ema(closes,20) and _ema(closes,50) and _ema(closes,20)>_ema(closes,50) else "Bearish"},
                "levels": daily_levels, "as_of": datetime.now(IST).isoformat(),
                "candle_time": candles[-1]["time"]}
    except Exception as exc:
        return {"symbol": symbol, "error": f"{type(exc).__name__}: {str(exc)[:240]}",
                "candles": [], "ltp": None, "as_of": datetime.now(IST).isoformat()}


@app.get("/api/risk")
def risk_summary(_: str = Depends(_auth)):
    """Fresh read-only portfolio risk snapshot. Unknown broker coverage stays unknown."""
    try:
        import main as market_service
        snap = market_service.risk_collect_snapshot()
        evaluation = risk_engine.evaluate(DB_PATH, snap)
        return {"snapshot": snap, "evaluation": evaluation,
                "updated_at": datetime.now(IST).isoformat(),
                "drawdown_note": "Drawdown is measured against the configured capital baseline. Peak-to-trough maximum drawdown requires a complete historical equity curve."}
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Risk snapshot unavailable: {type(exc).__name__}: {str(exc)[:220]}")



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
    all_accounts_ok = True
    combined_open = 0.0
    for acc in snap.get("accounts", []):
        rows = []
        account_pnl = 0.0
        pnl_complete = acc.get("status") == "OK"
        for p in acc.get("rows", []):
            pnl = copy_trading._position_pnl(p)
            if pnl is None:
                pnl_complete = False
            else:
                account_pnl += float(pnl)
            rows.append({
                "symbol": p.get("trading_symbol") or p.get("tradingsymbol") or p.get("instrument_key") or p.get("instrument_token"),
                "quantity": p.get("quantity", p.get("net_quantity")),
                "average_price": p.get("average_price", p.get("buy_price")),
                "ltp": p.get("last_price", p.get("ltp")),
                "pnl": pnl,
                "product": p.get("product"),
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
    combined = snap.get("combined", {})
    with _db() as c:
        realised = _realised_summary(c)
    return {"updated_at": snap.get("updated_at"), "accounts": accounts,
            "combined_open_pnl": combined_open if all_accounts_ok and len(accounts) == 4 else None,
            "open_pnl_complete": all_accounts_ok and len(accounts) == 4,
            "realised": realised,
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
    _ensure_news_summaries(min(limit, 12))
    with _db() as c:
        rows = c.execute("SELECT published,title,source,summary,sentiment_label,market_impact,impact_direction,importance,impact_reason,article_status,COALESCE(resolved_url,link) AS link FROM news ORDER BY COALESCE(published,collected_at) DESC LIMIT ?", (limit,)).fetchall()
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
