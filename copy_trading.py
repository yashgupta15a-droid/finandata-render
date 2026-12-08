"""Finandata V6 NIFTY-options master/follower copy engine.

Default is PAPER mode. Live routing is fail-closed and requires explicit
COPY_LIVE_ENABLED=true plus independent credentials for each follower account.
Master events are sourced only from the Upstox master portfolio stream.
"""
from __future__ import annotations
import csv, hashlib, io, json, logging, os, re, sqlite3, threading, time
from datetime import datetime, date
from zoneinfo import ZoneInfo
from urllib.parse import urlencode
import requests
import upstox_transport

IST = ZoneInfo("Asia/Kolkata")
LOG = logging.getLogger("finandata.copy")
UPSTOX_API = "https://api.upstox.com"
UPSTOX_ORDER_API = os.getenv("COPY_UPSTOX_ORDER_URL", "https://api-hft.upstox.com").rstrip("/")
KITE_API = "https://api.kite.trade"
MASTER_TOKEN = os.getenv("MASTER_UPSTOX_ACCESS_TOKEN", os.getenv("UPSTOX_ACCESS_TOKEN", "")).strip()
UPSTOX_FOLLOWER_TOKEN = os.getenv("FOLLOWER_UPSTOX_ACCESS_TOKEN", "").strip()
UPSTOX_FOLLOWER2_TOKEN = os.getenv("FOLLOWER2_UPSTOX_ACCESS_TOKEN", "").strip()
KITE_API_KEY = os.getenv("ZERODHA_API_KEY", "").strip()
KITE_ACCESS_TOKEN = os.getenv("ZERODHA_ACCESS_TOKEN", "").strip()
LIVE_ENABLED = os.getenv("COPY_LIVE_ENABLED", "false").lower() == "true"
MODE = os.getenv("COPY_MODE", "paper").lower()
PRODUCT_UPSTOX_DEFAULT = os.getenv("COPY_UPSTOX_PRODUCT", "D").upper()
PRODUCT_KITE_DEFAULT = os.getenv("COPY_ZERODHA_PRODUCT", "NRML").upper()
MAX_COPY_LOTS = int(os.getenv("COPY_MAX_LOTS", "1"))
ALLOW_MARKET_ORDERS = os.getenv("COPY_ALLOW_MARKET", "false").lower() == "true"
REQUEST_TIMEOUT = int(os.getenv("COPY_REQUEST_TIMEOUT", "15"))

class CopyError(RuntimeError):
    pass


def _connect(db_path):
    c = sqlite3.connect(db_path, timeout=30)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA busy_timeout=30000")
    return c


def init_db(db_path):
    with _connect(db_path) as c:
        c.execute("""CREATE TABLE IF NOT EXISTS copy_master_orders(
            master_order_id TEXT PRIMARY KEY, received_at TEXT NOT NULL,
            symbol TEXT NOT NULL, status TEXT, payload TEXT NOT NULL,
            copy_state TEXT NOT NULL, chat_id TEXT)""")
        c.execute("""CREATE TABLE IF NOT EXISTS copy_mappings(
            id INTEGER PRIMARY KEY AUTOINCREMENT, master_order_id TEXT NOT NULL,
            broker TEXT NOT NULL, follower_order_id TEXT, requested_qty INTEGER NOT NULL,
            filled_qty INTEGER DEFAULT 0, status TEXT NOT NULL, tag TEXT NOT NULL,
            last_payload TEXT, updated_at TEXT NOT NULL,
            UNIQUE(master_order_id, broker))""")
        c.execute("""CREATE TABLE IF NOT EXISTS copy_events(
            id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL,
            master_order_id TEXT, event TEXT NOT NULL, details TEXT)""")
        c.execute("CREATE TABLE IF NOT EXISTS copy_settings(key TEXT PRIMARY KEY,value TEXT)")
        c.execute("INSERT OR IGNORE INTO copy_settings(key,value) VALUES('monitor_enabled','0')")
        c.execute("INSERT OR IGNORE INTO copy_settings(key,value) VALUES('copy_kill','0')")
        # Safety migration: completed/part-filled master orders must never remain
        # eligible for the ordinary /copyqty path after a restart/deployment.
        c.execute("""UPDATE copy_master_orders
                     SET copy_state=CASE
                       WHEN status='COMPLETE' THEN 'LATE_COPY_REVIEW_REQUIRED'
                       WHEN status='PARTIAL' THEN 'PARTIAL_RECONCILIATION_REQUIRED'
                       ELSE copy_state END
                     WHERE copy_state='AWAITING_QTY' AND status IN ('COMPLETE','PARTIAL')""")


def _setting(db_path, key, default="0"):
    with _connect(db_path) as c:
        r = c.execute("SELECT value FROM copy_settings WHERE key=?", (key,)).fetchone()
    return r["value"] if r else default


def _set_setting(db_path, key, value):
    with _connect(db_path) as c:
        c.execute("INSERT OR REPLACE INTO copy_settings(key,value) VALUES(?,?)", (key, str(value)))


def _audit(db_path, master_id, event, details):
    with _connect(db_path) as c:
        c.execute("INSERT INTO copy_events(ts,master_order_id,event,details) VALUES(?,?,?,?)",
                  (datetime.now(IST).isoformat(), master_id, event, json.dumps(details, default=str)))


def _headers_up(token):
    return {"Authorization": f"Bearer {token}", "Accept": "application/json", "Content-Type": "application/json"}


def _kite_headers():
    if not KITE_API_KEY or not KITE_ACCESS_TOKEN:
        raise CopyError("Zerodha follower credentials are not configured in Render.")
    return {"X-Kite-Version": "3", "Authorization": f"token {KITE_API_KEY}:{KITE_ACCESS_TOKEN}",
            "Content-Type": "application/x-www-form-urlencoded"}


_SENSITIVE_RESPONSE_KEYS = {"access_token", "refresh_token", "api_key", "apikey", "authorization",
                            "auth", "token", "password", "secret", "client_secret", "consumer_key", "session_id", "jwt"}


def _safe_response_body(response, limit=1800):
    """Return a bounded broker response with credential-like fields redacted."""
    try:
        payload = response.json()
    except Exception:
        payload = getattr(response, "text", "") or ""
    def scrub(value, key=""):
        if str(key).lower() in _SENSITIVE_RESPONSE_KEYS:
            return "[REDACTED]"
        if isinstance(value, dict):
            return {str(k): scrub(v, str(k)) for k, v in value.items()}
        if isinstance(value, list):
            return [scrub(v) for v in value[:30]]
        if isinstance(value, str):
            value = re.sub(r"(?i)bearer\s+[A-Za-z0-9._~+/=-]+", "Bearer [REDACTED]", value)
            value = re.sub(r"(?i)(token|api[_-]?key|secret|password)(\s*[:=]\s*)[^\s,;]+",
                           r"\1\2[REDACTED]", value)
        return value
    try:
        rendered = json.dumps(scrub(payload), ensure_ascii=False, default=str)
    except Exception:
        rendered = "[unavailable]"
    return rendered[:limit] + ("…[truncated]" if len(rendered) > limit else "")


def _raise_broker_http_error(response, broker, method, url):
    status = getattr(response, "status_code", "unknown")
    headers = getattr(response, "headers", {}) or {}
    request_id = next((headers.get(k) for k in (
        "X-Request-Id", "X-Request-ID", "X-Kite-Request-Id", "request-id", "x-trace-id"
    ) if headers.get(k)), None)
    body = _safe_response_body(response)
    detail = f"{broker} HTTP {status} {method} {url}; request_id={request_id or 'not-provided'}; response={body}"
    LOG.error("Broker API rejection: %s", detail)
    if int(status) >= 400:
        raise CopyError(detail)


def _kite_request(method, path, data=None):
    # Route Kite API traffic through the same verified Lightsail SOCKS tunnel
    # when enabled. Never log request headers or submitted order payloads.
    url = KITE_API + path
    r = upstox_transport.request(method, url, headers=_kite_headers(), data=data, timeout=REQUEST_TIMEOUT)
    if getattr(r, "status_code", 200) >= 400:
        _raise_broker_http_error(r, "ZERODHA", method, url)
    j = r.json()
    if j.get("status") == "error":
        raise CopyError(f"Zerodha API error: {j.get('message') or j}")
    return j.get("data", j)


def _upstox_request(method, path, token, data=None, params=None, order=False, broker_label="UPSTOX"):
    if not token:
        raise CopyError("Upstox follower token is not configured in Render.")
    base = UPSTOX_ORDER_API if order else UPSTOX_API
    url = base + path
    r = upstox_transport.request(method, url, headers=_headers_up(token), json=data,
                                 params=params, timeout=REQUEST_TIMEOUT)
    if getattr(r, "status_code", 200) >= 400:
        _raise_broker_http_error(r, broker_label, method, url)
    j = r.json()
    if j.get("status") == "error" or j.get("errors"):
        safe = _safe_response_body(r)
        raise CopyError(f"{broker_label} API error: {safe}")
    return j.get("data", j)


def _normal_status(value):
    s = str(value or "").strip().lower().replace("_", " ")
    if s in ("complete", "completed", "filled"):
        return "COMPLETE"
    if s in ("cancelled", "canceled", "cancel"):
        return "CANCELLED"
    if s in ("rejected",):
        return "REJECTED"
    if s in ("partially filled", "partial", "partially_filled"):
        return "PARTIAL"
    if s in ("open", "put order req received", "validation pending", "open pending", "trigger pending", "modify pending", "modify validation pending", "cancel pending"):
        return "OPEN"
    return s.upper() or "UNKNOWN"


def _is_nifty_option(evt):
    sym = str(evt.get("trading_symbol") or evt.get("tradingsymbol") or evt.get("symbol") or "").upper().strip()
    if not sym.startswith("NIFTY") or "BANKNIFTY" in sym or "FINNIFTY" in sym:
        return False
    if not (re.search(r"\bCE\b", sym) or re.search(r"\bPE\b", sym) or sym.endswith(("CE", "PE"))):
        return False
    exch = str(evt.get("exchange") or "NFO").upper()
    return exch in ("NFO", "NSE_FO", "NSEFO")


def _symbol_parts(evt):
    """Extract expiry/strike/option type from Upstox order update fields."""
    sym = str(evt.get("trading_symbol") or evt.get("tradingsymbol") or "").upper().replace("-", " ")
    side_m = re.search(r"(CE|PE)\s*$", sym)
    if not side_m:
        raise CopyError("Cannot identify CE/PE from master trading symbol; refusing to guess contract.")
    opt_type = side_m.group(1)
    strike_m = re.search(r"(\d{4,6})\s*(?:CE|PE)\s*$", sym)
    if not strike_m:
        raise CopyError("Cannot identify NIFTY option strike from master trading symbol.")
    strike = float(strike_m.group(1))
    expiry_value = evt.get("expiry") or evt.get("expiry_date") or evt.get("contract_expiry")
    expiry = None
    if expiry_value:
        for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%Y/%m/%d"):
            try:
                expiry = datetime.strptime(str(expiry_value)[:10], fmt).date(); break
            except ValueError:
                pass
    if expiry is None:
        # Supports e.g. NIFTY 30 DEC 2026 26000 CE and NIFTY 30 DEC 26000 CE.
        m = re.search(r"NIFTY\s*(\d{1,2})\s*(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)\s*(?:(20\d{2}|\d{2})\s*)?\d{4,6}\s*(?:CE|PE)$", sym)
        if not m:
            raise CopyError("Cannot determine contract expiry from master symbol. The engine will not guess a Zerodha contract.")
        day, mon, yr = int(m.group(1)), m.group(2), m.group(3)
        year = (2000 + int(yr) if len(yr) == 2 else int(yr)) if yr else datetime.now(IST).year
        month = datetime.strptime(mon, "%b").month
        try:
            expiry = date(year, month, day)
        except ValueError as e:
            raise CopyError(f"Invalid expiry in master symbol: {e}")
    return expiry, strike, opt_type


_INSTRUMENT_CACHE = {"day": None, "rows": None}
def _zerodha_nfo_instruments():
    today = datetime.now(IST).date()
    if _INSTRUMENT_CACHE["day"] == today and _INSTRUMENT_CACHE["rows"] is not None:
        return _INSTRUMENT_CACHE["rows"]
    if not KITE_API_KEY or not KITE_ACCESS_TOKEN:
        raise CopyError("Zerodha API credentials are missing; cannot resolve the NIFTY contract.")
    r = upstox_transport.request("GET", KITE_API + "/instruments/NFO", headers={"X-Kite-Version":"3",
                    "Authorization":f"token {KITE_API_KEY}:{KITE_ACCESS_TOKEN}"}, timeout=30)
    r.raise_for_status()
    rows = list(csv.DictReader(io.StringIO(r.text)))
    _INSTRUMENT_CACHE.update(day=today, rows=rows)
    return rows


def _upstox_contract_metadata(evt):
    target_key = str(evt.get("instrument_key") or evt.get("instrument_token") or "")
    if not target_key or not MASTER_TOKEN:
        raise CopyError("Cannot resolve the NIFTY contract without the master Upstox instrument key and token.")
    underlying = os.getenv("NIFTY_INSTRUMENT_KEY", "NSE_INDEX|Nifty 50")
    matches = []
    for period in ("current_week", "current_month"):
        try:
            data = _upstox_request("GET", "/v2/option/contract", MASTER_TOKEN,
                                   params={"instrument_key": underlying, "expiry_date": period})
            rows = data if isinstance(data, list) else data.get("contracts", []) if isinstance(data, dict) else []
            matches.extend(row for row in rows if str(row.get("instrument_key") or "") == target_key)
        except Exception as exc:
            LOG.warning("Unable to resolve Upstox option contract (%s): %s", period, exc)
    by_instrument = {str(row.get("instrument_key")): row for row in matches if row.get("instrument_key")}
    if len(by_instrument) != 1:
        raise CopyError("Upstox contract metadata did not uniquely identify this NIFTY option; refusing to guess.")
    return next(iter(by_instrument.values()))


def _resolve_zerodha_contract(evt):
    try:
        expiry, strike, opt_type = _symbol_parts(evt)
    except CopyError:
        meta = _upstox_contract_metadata(evt)
        expiry_text = str(meta.get("expiry") or meta.get("expiry_date") or "")[:10]
        try:
            expiry = datetime.strptime(expiry_text, "%Y-%m-%d").date()
            strike = float(meta.get("strike_price", meta.get("strike")))
            opt_type = str(meta.get("instrument_type") or meta.get("option_type") or "").upper()
            if opt_type not in ("CE", "PE"):
                symbol = str(evt.get("trading_symbol") or evt.get("tradingsymbol") or "").upper()
                opt_type = "CE" if symbol.endswith("CE") else "PE" if symbol.endswith("PE") else ""
            if opt_type not in ("CE", "PE"):
                raise ValueError("option type missing")
        except (TypeError, ValueError) as exc:
            raise CopyError(f"Upstox contract metadata is insufficient to resolve Zerodha contract: {exc}")
    matches = []
    for row in _zerodha_nfo_instruments():
        try:
            if row.get("name", "").upper() != "NIFTY": continue
            if row.get("instrument_type", "").upper() != opt_type: continue
            if abs(float(row.get("strike") or 0) - strike) > 0.001: continue
            if datetime.strptime(row["expiry"], "%Y-%m-%d").date() != expiry: continue
            matches.append(row)
        except (ValueError, KeyError):
            continue
    if len(matches) != 1:
        raise CopyError(f"Zerodha contract mapping returned {len(matches)} matches for NIFTY {expiry} {strike:g} {opt_type}; refusing to guess.")
    return matches[0]


def _resolve_upstox_lot_size(master):
    """Resolve current NIFTY option lot size from exact Upstox contract metadata."""
    row = _upstox_contract_metadata(master.get("raw") or master)
    lot_size = int(row.get("lot_size") or 0)
    if lot_size <= 0:
        raise CopyError("Upstox contract metadata returned no valid lot size; no order submitted.")
    return lot_size



def _master_snapshot(evt):
    order_id = str(evt.get("order_id") or evt.get("order_ref_id") or "").strip()
    if not order_id:
        raise CopyError("Upstox master update has no order_id; ignored.")
    return {
        "order_id": order_id,
        "symbol": str(evt.get("trading_symbol") or evt.get("tradingsymbol") or ""),
        "instrument_key": str(evt.get("instrument_key") or evt.get("instrument_token") or ""),
        "exchange": str(evt.get("exchange") or "NFO"),
        "transaction_type": str(evt.get("transaction_type") or "").upper(),
        "order_type": str(evt.get("order_type") or "LIMIT").upper(),
        "product": str(evt.get("product") or PRODUCT_UPSTOX_DEFAULT).upper(),
        "validity": str(evt.get("validity") or "DAY").upper(),
        "price": float(evt.get("price") or 0),
        "average_price": float(evt.get("average_price") or evt.get("average_traded_price") or 0),
        "trigger_price": float(evt.get("trigger_price") or 0),
        "quantity": int(evt.get("quantity") or 0),
        "filled_quantity": int(evt.get("filled_quantity") or 0),
        "pending_quantity": int(evt.get("pending_quantity") or 0),
        "status": _normal_status(evt.get("status")),
        "variety": str(evt.get("variety") or "SIMPLE").upper(),
        "is_amo": bool(evt.get("is_amo", False)),
        "raw": evt,
    }


def _new_tag(master_id, broker):
    digest = hashlib.sha256((str(master_id) + broker).encode()).hexdigest()[:12].upper()
    return "FND" + digest


def _place_upstox(master, qty, tag, token, broker_label="UPSTOX"):
    if master["variety"] not in ("SIMPLE", "REGULAR", ""):
        raise CopyError("Only regular/simple master orders can be copied.")
    payload = {"quantity": int(qty), "product": master["product"] or PRODUCT_UPSTOX_DEFAULT,
               "validity": master["validity"] or "DAY", "price": master["price"],
               "trigger_price": master["trigger_price"], "tag": tag,
               "instrument_token": master["instrument_key"], "order_type": master["order_type"],
               "transaction_type": master["transaction_type"], "disclosed_quantity": 0,
               "is_amo": False, "slice": False}
    result = _upstox_request("POST", "/v3/order/place", token, payload, order=True, broker_label=broker_label)
    return str(result.get("order_id") or result.get("order_ids", [""])[0] or ""), result


def _kite_product(master):
    p = master["product"].upper()
    if p in ("I", "MIS"): return "MIS"
    if p in ("D", "NRML"): return "NRML"
    raise CopyError(f"Unsupported master product '{p}' for Zerodha mapping; set a reviewed product mapping before live use.")


def _place_zerodha(master, qty, tag, contract):
    if master["variety"] not in ("SIMPLE", "REGULAR", ""):
        raise CopyError("Only regular/simple master orders can be copied to Zerodha.")
    order_type = master["order_type"]
    if order_type not in ("MARKET", "LIMIT", "SL", "SL-M"):
        raise CopyError(f"Unsupported order type {order_type}.")
    payload = {"exchange":"NFO", "tradingsymbol":contract["tradingsymbol"],
               "transaction_type":master["transaction_type"], "quantity":int(qty),
               "product":_kite_product(master), "order_type":order_type,
               "validity":master["validity"] or "DAY", "tag":tag}
    if order_type in ("LIMIT", "SL"):
        payload["price"] = master["price"]
    if order_type in ("SL", "SL-M"):
        payload["trigger_price"] = master["trigger_price"]
    result = _kite_request("POST", "/orders/regular", payload)
    return str(result.get("order_id") or ""), result


def _save_mapping(db_path, master_id, broker, qty, tag, status, order_id=None, details=None):
    with _connect(db_path) as c:
        c.execute("""INSERT INTO copy_mappings(master_order_id,broker,follower_order_id,requested_qty,
            filled_qty,status,tag,last_payload,updated_at) VALUES(?,?,?,?,?,?,?,?,?)
            ON CONFLICT(master_order_id,broker) DO UPDATE SET
            follower_order_id=COALESCE(excluded.follower_order_id,copy_mappings.follower_order_id),
            status=excluded.status,last_payload=excluded.last_payload,updated_at=excluded.updated_at""",
            (master_id, broker, order_id, qty, 0, status, tag,
             json.dumps(details or {}, default=str), datetime.now(IST).isoformat()))


def _copy_one(db_path, master, broker, qty):
    # Central V8 risk lock applies to every follower order submission.
    try:
        import risk_engine
        risk_engine.assert_trade_allowed(db_path)
    except ImportError:
        pass
    if qty == 0:
        _audit(db_path, master["order_id"], "FOLLOWER_SKIPPED", {"broker":broker})
        return f"{broker}: skipped (quantity 0)"
    tag = _new_tag(master["order_id"], broker)
    # Claim this master/broker pair before network I/O. An uncertain timeout must
    # never be blindly retried, as the broker may already have accepted the order.
    with _connect(db_path) as c:
        existing = c.execute("SELECT status FROM copy_mappings WHERE master_order_id=? AND broker=?",
                             (master["order_id"], broker)).fetchone()
        if existing:
            raise CopyError(f"{broker} already has a copy record ({existing['status']}); refusing duplicate submission.")
        c.execute("INSERT INTO copy_mappings(master_order_id,broker,requested_qty,filled_qty,status,tag,last_payload,updated_at) VALUES(?,?,?,?,?,?,?,?)",
                  (master["order_id"], broker, qty, 0, "SUBMITTING", tag, "{}", datetime.now(IST).isoformat()))
    if MODE != "live" or not LIVE_ENABLED:
        _save_mapping(db_path, master["order_id"], broker, qty, tag, "PAPER", "PAPER-"+tag,
                      {"mode":"paper", "master":master, "quantity":qty})
        return f"{broker}: PAPER order prepared, qty {qty}"
    try:
        if broker in ("UPSTOX", "UPSTOX2"):
            token = UPSTOX_FOLLOWER_TOKEN if broker == "UPSTOX" else UPSTOX_FOLLOWER2_TOKEN
            if not token:
                raise CopyError(f"{broker} access token is not configured in Render.")
            lot_size = _resolve_upstox_lot_size(master)
            if qty % lot_size:
                raise CopyError(f"{broker} quantity {qty} is not a multiple of current contract lot size {lot_size}.")
            if MAX_COPY_LOTS > 0 and qty > lot_size * MAX_COPY_LOTS:
                raise CopyError(f"{broker} quantity exceeds COPY_MAX_LOTS={MAX_COPY_LOTS}.")
            oid, result = _place_upstox(master, qty, tag, token, broker_label=broker)
        elif broker == "ZERODHA":
            if not KITE_API_KEY or not KITE_ACCESS_TOKEN:
                raise CopyError("Zerodha API key/access token is not configured.")
            if os.getenv("ZERODHA_STATIC_IP_CONFIRMED", "false").lower() != "true":
                raise CopyError("Zerodha static outbound IP confirmation is missing.")
            contract = _resolve_zerodha_contract(master["raw"])
            lot_size = int(contract.get("lot_size") or 0)
            if lot_size <= 0 or qty % lot_size:
                raise CopyError(f"Zerodha quantity {qty} is not a multiple of contract lot size {lot_size}.")
            if MAX_COPY_LOTS > 0 and qty > lot_size * MAX_COPY_LOTS:
                raise CopyError(f"Zerodha quantity exceeds COPY_MAX_LOTS={MAX_COPY_LOTS}.")
            oid, result = _place_zerodha(master, qty, tag, contract)
        else:
            raise CopyError("Unknown follower broker.")
        if not oid:
            raise CopyError("Broker response did not contain an order ID; submission outcome is uncertain. Do not retry automatically.")
        _save_mapping(db_path, master["order_id"], broker, qty, tag, "SUBMITTED", oid, result)
        return f"{broker}: submitted order {oid}, qty {qty}"
    except Exception as e:
        _save_mapping(db_path, master["order_id"], broker, qty, tag, "UNKNOWN_OR_FAILED", None, {"error":str(e)})
        raise


def copy_quantities(db_path, master_order_id, upstox_qty, zerodha_qty, upstox2_qty=0):
    # Preserve legacy positional order (UPSTOX, ZERODHA); new account is optional.
    qtys = {"UPSTOX": int(upstox_qty), "UPSTOX2": int(upstox2_qty), "ZERODHA": int(zerodha_qty)}
    if any(q < 0 for q in qtys.values()):
        raise CopyError("Follower quantities cannot be negative. Use 0 to skip a follower.")
    if not any(qtys.values()):
        raise CopyError("Select at least one follower with a quantity greater than zero.")
    if _setting(db_path, "copy_kill", "0") == "1":
        raise CopyError("Copy kill switch is ON.")
    if not _is_nifty_option(_get_master_payload(db_path, master_order_id)):
        raise CopyError("This master order is not a recognized NIFTY option order.")
    with _connect(db_path) as c:
        row = c.execute("SELECT payload,copy_state FROM copy_master_orders WHERE master_order_id=?", (str(master_order_id),)).fetchone()
    if not row:
        raise CopyError("Master order not found. It may not have been detected by the Upstox stream.")
    if row["copy_state"] != "AWAITING_QTY":
        raise CopyError(f"This master order is not eligible for ordinary copying ({row['copy_state']}). Use /copylatepreview for completed orders; partial orders require reconciliation.")
    master = json.loads(row["payload"])
    if master["status"] == "COMPLETE":
        raise CopyError("Master order is already COMPLETE. Late copying is blocked; review the filled order and current master position first.")
    if master["status"] == "PARTIAL":
        raise CopyError("Master order is PARTIALLY FILLED. Reconcile filled and pending quantities before copying; ordinary /copyqty is blocked.")
    if master["status"] in ("CANCELLED", "REJECTED"):
        raise CopyError(f"Master order is already {master['status']}; no new follower order will be placed.")
    if master["order_type"] not in ("MARKET", "LIMIT", "SL", "SL-M"):
        raise CopyError("Unsupported master order type.")
    if MODE == "live" and LIVE_ENABLED and master["order_type"] == "MARKET" and not ALLOW_MARKET_ORDERS:
        raise CopyError("Live MARKET copying is disabled by default. Use LIMIT orders or explicitly review COPY_ALLOW_MARKET=true first.")
    if master["transaction_type"] not in ("BUY", "SELL") or not master["instrument_key"]:
        raise CopyError("Master order is missing required side or instrument key.")
    if master["quantity"] <= 0:
        raise CopyError("Master order quantity is invalid.")
    if MODE == "live" and LIVE_ENABLED:
        # Each follower is preflighted inside _copy_one. A missing token,
        # static-IP setting or contract mapping for one broker must not stop
        # independent attempts for the other selected followers.
        if master.get("is_amo"):
            raise CopyError("AMO master orders are not supported in this release; no follower order submitted.")
    results=[]; errors=[]
    for broker in ("UPSTOX", "UPSTOX2", "ZERODHA"):
        qty = qtys[broker]
        try: results.append(_copy_one(db_path, master, broker, qty))
        except Exception as e: errors.append(f"{broker}: {e}")
    state = "COPIED" if not errors else "PARTIAL_OR_FAILED"
    with _connect(db_path) as c:
        c.execute("UPDATE copy_master_orders SET copy_state=? WHERE master_order_id=?", (state, str(master_order_id)))
    _audit(db_path, str(master_order_id), "QUANTITIES_PROCESSED", {"quantities":qtys,"results":results,"errors":errors})
    return "FINANDATA COPY RESULT\n" + "\n".join(results + errors) + "\nCheck /copyorders and all three follower order books. Submitted does not mean filled."

def resize_quantities(db_path, master_order_id, upstox_qty, zerodha_qty, upstox2_qty=0):
    mid = str(master_order_id)
    if _setting(db_path, "copy_kill", "0") == "1":
        raise CopyError("Copy kill switch is ON.")
    with _connect(db_path) as c:
        master_row = c.execute("SELECT payload,copy_state FROM copy_master_orders WHERE master_order_id=?", (mid,)).fetchone()
        mappings = c.execute("SELECT * FROM copy_mappings WHERE master_order_id=?", (mid,)).fetchall()
    if not master_row: raise CopyError("Master order not found.")
    if master_row["copy_state"] != "QUANTITY_UPDATE_REQUIRED":
        raise CopyError(f"This order does not require a quantity update ({master_row['copy_state']}).")
    master = json.loads(master_row["payload"])
    qtys = {"UPSTOX":int(upstox_qty), "UPSTOX2":int(upstox2_qty), "ZERODHA":int(zerodha_qty)}
    if any(q < 0 for q in qtys.values()): raise CopyError("Quantities cannot be negative; use 0 to cancel a pending follower order.")
    if MODE == "live" and LIVE_ENABLED and any(qtys.values()):
        lot_size = _resolve_upstox_lot_size(master)
        if qtys["ZERODHA"]:
            kite_lot = int(_resolve_zerodha_contract(master["raw"]).get("lot_size") or 0)
            if kite_lot != lot_size: raise CopyError("Broker lot-size metadata is inconsistent; resize blocked.")
        if lot_size <= 0 or any(q and q % lot_size for q in qtys.values()):
            raise CopyError(f"Follower quantities must be multiples of current lot size {lot_size}.")
    results=[]
    by_broker = {r["broker"]:r for r in mappings}
    for broker, qty in qtys.items():
        row = by_broker.get(broker)
        if not row:
            if qty:
                results.append(f"{broker}: no original follower order exists; create a new copy using /copyqty only if still eligible.")
            continue
        if not row["follower_order_id"] or row["status"] not in ("SUBMITTED","OPEN","PARTIAL","PAPER"):
            results.append(f"{broker}: order is not known to be pending; no automatic resize attempted.")
            continue
        try:
            current = _follower_order_status(broker, row["follower_order_id"])
            current_status = "OPEN" if str(row["follower_order_id"]).startswith("PAPER-") else _normal_status(current.get("status"))
            if current_status != "OPEN":
                results.append(f"{broker}: follower order is no longer pending; manual review required.")
                continue
            filled = int(current.get("filled_quantity", current.get("filled", 0)) or 0)
            if qty == 0:
                _cancel_follower(broker, row["follower_order_id"])
                new_status = "PAPER_CANCELLED" if str(row["follower_order_id"]).startswith("PAPER-") else "CANCEL_REQUESTED"
                results.append(f"{broker}: cancellation requested/simulated; already-filled qty {filled} remains open exposure.")
            elif qty < filled:
                results.append(f"{broker}: requested total qty {qty} is below already-filled qty {filled}; rejected.")
            else:
                _modify_follower(broker, row["follower_order_id"], master, quantity=qty)
                new_status = "PAPER" if str(row["follower_order_id"]).startswith("PAPER-") else "SUBMITTED"
                results.append(f"{broker}: pending order quantity modification submitted/simulated to {qty}.")
            with _connect(db_path) as c:
                c.execute("UPDATE copy_mappings SET requested_qty=?,status=?,updated_at=? WHERE id=?",
                          (qty, new_status, datetime.now(IST).isoformat(), row["id"]))
        except Exception as e:
            results.append(f"{broker}: resize failed/uncertain: {e}")
    with _connect(db_path) as c:
        c.execute("UPDATE copy_master_orders SET copy_state='COPIED' WHERE master_order_id=?", (mid,))
    _audit(db_path, mid, "FOLLOWER_QUANTITIES_RESIZED", {"quantities":qtys,"results":results})
    return "FINANDATA RESIZE RESULT\n" + "\n".join(results) + "\nCheck both broker order books and positions."


def late_copy_preview_text(db_path, master_order_id):
    """Read-only detail for a completed order; never submits follower orders."""
    with _connect(db_path) as c:
        row = c.execute("SELECT master_order_id,symbol,status,payload,copy_state,received_at FROM copy_master_orders WHERE master_order_id=?",
                        (str(master_order_id),)).fetchone()
    if not row:
        raise CopyError("Master order not found in Finandata's captured order history.")
    master = json.loads(row["payload"])
    if master.get("status") != "COMPLETE":
        raise CopyError(f"This order is {master.get('status')}, not COMPLETE. Current copy state: {row['copy_state']}.")
    return ("FINANDATA LATE-COPY REVIEW (READ ONLY)\n"
            f"Master order: {row['master_order_id']}\n"
            f"Instrument: {row['symbol']}\n"
            f"Side: {master.get('transaction_type') or 'UNKNOWN'}\n"
            f"Order quantity: {master.get('quantity', 0)}\n"
            f"Filled quantity: {master.get('filled_quantity', 0)}\n"
            f"Pending quantity: {master.get('pending_quantity', 0)}\n"
            f"Limit/order price: {master.get('price', 0)}\n"
            f"Average fill price (if supplied by stream): {master.get('average_price', 0)}\n"
            f"Copy state: {row['copy_state']}\n"
            f"Captured: {row['received_at']}\n\n"
            "No follower orders were placed. Before any late-copy decision, verify the master account's current net position, today's trades, any exit orders, and follower positions directly in each broker. Late copying is not enabled by this command.")


def _get_master_payload(db_path, master_order_id):
    with _connect(db_path) as c:
        row = c.execute("SELECT payload FROM copy_master_orders WHERE master_order_id=?", (str(master_order_id),)).fetchone()
    return json.loads(row["payload"]) if row else {}


def _process_master_event(db_path, evt, notify):
    if evt.get("update_type") not in (None, "order"):
        return
    master = _master_snapshot(evt)
    if not _is_nifty_option(evt):
        return
    if not master["symbol"] or not master["instrument_key"]:
        LOG.warning("Skipping NIFTY event without symbol/instrument key: %s", master["order_id"])
        return
    mid = master["order_id"]
    became_complete = False
    became_partial = False
    with _connect(db_path) as c:
        old = c.execute("SELECT payload,copy_state FROM copy_master_orders WHERE master_order_id=?", (mid,)).fetchone()
        if old is None:
            if master["status"] in ("CANCELLED", "REJECTED"):
                state = "TERMINAL_NO_COPY"
            elif master["status"] == "COMPLETE":
                state = "LATE_COPY_REVIEW_REQUIRED"
            elif master["status"] == "PARTIAL":
                state = "PARTIAL_RECONCILIATION_REQUIRED"
            else:
                state = "AWAITING_QTY"
            c.execute("INSERT INTO copy_master_orders(master_order_id,received_at,symbol,status,payload,copy_state) VALUES(?,?,?,?,?,?)",
                      (mid, datetime.now(IST).isoformat(), master["symbol"], master["status"], json.dumps(master), state))
            is_new = True
            previous = None
        else:
            previous = json.loads(old["payload"])
            is_new = False
            c.execute("UPDATE copy_master_orders SET symbol=?,status=?,payload=? WHERE master_order_id=?",
                      (master["symbol"], master["status"], json.dumps(master), mid))
            # Promote an order that became filled/part-filled after first detection.
            if master["status"] == "COMPLETE" and old["copy_state"] in ("AWAITING_QTY", "PARTIAL_RECONCILIATION_REQUIRED"):
                c.execute("UPDATE copy_master_orders SET copy_state='LATE_COPY_REVIEW_REQUIRED' WHERE master_order_id=?", (mid,))
                became_complete = True
            elif master["status"] == "PARTIAL" and old["copy_state"] == "AWAITING_QTY":
                c.execute("UPDATE copy_master_orders SET copy_state='PARTIAL_RECONCILIATION_REQUIRED' WHERE master_order_id=?", (mid,))
                became_partial = True
    if is_new:
        if master["status"] == "COMPLETE":
            notify(f"FINANDATA | COMPLETED MASTER ORDER – REVIEW REQUIRED\nOrder: {mid} | {master['symbol']}\nSide: {master['transaction_type']} | Filled: {master['filled_quantity']} / {master['quantity']} | Avg/limit price: {master['price']}\nNo follower order was placed. Verify current master positions and exposure before considering any late copy. Use /copylatepreview {mid}.")
        elif master["status"] == "PARTIAL":
            notify(f"FINANDATA | PARTIALLY FILLED MASTER ORDER – RECONCILIATION REQUIRED\nOrder: {mid} | {master['symbol']}\nFilled: {master['filled_quantity']} / {master['quantity']} | Pending: {master['pending_quantity']}\nNo follower order was placed. Reconcile filled and remaining quantities before any copy.")
        elif master["status"] not in ("CANCELLED", "REJECTED"):
            notify(f"FINANDATA | MASTER NIFTY ORDER DETECTED\nOrder ID: {mid}\n{master['symbol']} | {master['transaction_type']}\n"
                   f"Type: {master['order_type']} | Price: {master['price']} | Master qty: {master['quantity']}\n"
                   f"Enter follower quantities (exchange units):\n/copyqty {mid} ALL <UPSTOX1_QTY> <UPSTOX2_QTY> <ZERODHA_QTY>\nOr target one: UPSTOX, UPSTOX2 or ZERODHA. Use 0 to skip. No follower order has been placed yet.")
        _audit(db_path, mid, "MASTER_ORDER_DETECTED", master)
        return
    if became_complete:
        notify(f"FINANDATA | MASTER ORDER COMPLETED – COPY BLOCKED\nOrder: {mid} | {master['symbol']}\nFilled: {master['filled_quantity']} / {master['quantity']}\nNo follower order was placed. Use /copylatepreview {mid} for a read-only review; verify current positions before any separate manual decision.")
    elif became_partial:
        notify(f"FINANDATA | MASTER ORDER PARTIALLY FILLED – COPY PAUSED\nOrder: {mid} | {master['symbol']}\nFilled: {master['filled_quantity']} / {master['quantity']} | Pending: {master['pending_quantity']}\nNo follower order was placed. Reconciliation is required.")
    # Master cancellation/rejection cancels only still-pending follower orders.
    if master["status"] in ("CANCELLED", "REJECTED"):
        _cancel_mapped_pending(db_path, mid, notify)
        return
    # Quantity changes require fresh manual follower quantities; do not infer a multiplier.
    if previous and previous.get("quantity") != master.get("quantity"):
        awaiting_first_copy = old["copy_state"] == "AWAITING_QTY"
        next_state = "AWAITING_QTY" if awaiting_first_copy else "QUANTITY_UPDATE_REQUIRED"
        with _connect(db_path) as c:
            c.execute("UPDATE copy_master_orders SET copy_state=? WHERE master_order_id=?", (next_state, mid))
        qty_cmd = "/copyqty" if awaiting_first_copy else "/copyresize"
        notify(f"FINANDATA | MASTER QUANTITY CHANGED\nOrder: {mid} | {master['symbol']}\nNew master quantity: {master['quantity']}\nEnter follower quantities with:\n{qty_cmd} {mid} <UPSTOX_QTY> <ZERODHA_QTY>\nUse 0 to skip/cancel a follower. No quantity multiplier is assumed.")
    # Sync price/trigger/order type only while the follower order is still pending.
    if previous and any(previous.get(k) != master.get(k) for k in ("price", "trigger_price", "order_type", "validity")):
        _modify_mapped_pending(db_path, mid, master, notify)


def _follower_order_status(broker, order_id):
    if str(order_id).startswith("PAPER-"):
        return {"status":"PAPER", "filled_quantity":0, "pending_quantity":0}
    if broker in ("UPSTOX", "UPSTOX2"):
        token = UPSTOX_FOLLOWER_TOKEN if broker == "UPSTOX" else UPSTOX_FOLLOWER2_TOKEN
        data = _upstox_request("GET", "/v2/order/retrieve-all", token, order=False)
        rows = data if isinstance(data, list) else data.get("orders", data.get("data", []))
        for x in rows:
            if str(x.get("order_id")) == str(order_id): return x
    else:
        rows = _kite_request("GET", "/orders")
        for x in rows:
            if str(x.get("order_id")) == str(order_id): return x
    return {"status":"UNKNOWN"}


def _cancel_follower(broker, order_id):
    if str(order_id).startswith("PAPER-"):
        return {"status":"PAPER_CANCELLED"}
    if broker in ("UPSTOX", "UPSTOX2"):
        token = UPSTOX_FOLLOWER_TOKEN if broker == "UPSTOX" else UPSTOX_FOLLOWER2_TOKEN
        return _upstox_request("DELETE", "/v3/order/cancel", token,
                               params={"order_id":order_id}, order=True)
    return _kite_request("DELETE", f"/orders/regular/{order_id}")


def _modify_follower(broker, order_id, master, quantity=None):
    if str(order_id).startswith("PAPER-"):
        return {"status":"PAPER_MODIFIED"}
    if broker in ("UPSTOX", "UPSTOX2"):
        token = UPSTOX_FOLLOWER_TOKEN if broker == "UPSTOX" else UPSTOX_FOLLOWER2_TOKEN
        payload = {"order_id":order_id, "order_type":master["order_type"], "validity":master["validity"]}
        if quantity is not None: payload["quantity"] = int(quantity)
        if master["order_type"] in ("LIMIT", "SL"): payload["price"] = master["price"]
        if master["order_type"] in ("SL", "SL-M"): payload["trigger_price"] = master["trigger_price"]
        return _upstox_request("PUT", "/v3/order/modify", token, payload, order=True)
    payload = {"order_type":master["order_type"], "validity":master["validity"]}
    if quantity is not None: payload["quantity"] = int(quantity)
    if master["order_type"] in ("LIMIT", "SL"): payload["price"] = master["price"]
    if master["order_type"] in ("SL", "SL-M"): payload["trigger_price"] = master["trigger_price"]
    return _kite_request("PUT", f"/orders/regular/{order_id}", payload)


def _cancel_mapped_pending(db_path, mid, notify):
    with _connect(db_path) as c:
        rows = c.execute("SELECT * FROM copy_mappings WHERE master_order_id=?", (mid,)).fetchall()
    notes=[]
    for row in rows:
        if row["status"] not in ("SUBMITTED", "PARTIAL", "OPEN", "PAPER") or not row["follower_order_id"]:
            continue
        try:
            current = _follower_order_status(row["broker"], row["follower_order_id"])
            st = "OPEN" if str(row["follower_order_id"]).startswith("PAPER-") else _normal_status(current.get("status"))
            filled = int(current.get("filled_quantity", current.get("filled", 0)) or 0)
            if st == "OPEN":
                _cancel_follower(row["broker"], row["follower_order_id"])
                newst = "PAPER_CANCELLED" if str(row["follower_order_id"]).startswith("PAPER-") else "CANCEL_REQUESTED"
            else:
                newst = st
            with _connect(db_path) as c:
                c.execute("UPDATE copy_mappings SET status=?,filled_qty=?,updated_at=? WHERE id=?",
                          (newst, filled, datetime.now(IST).isoformat(), row["id"]))
            notes.append(f"{row['broker']}: {newst}, filled {filled}. Filled quantity remains a position and is NOT reversed.")
        except Exception as e:
            notes.append(f"{row['broker']}: cancellation could not be verified: {e}")
    if notes:
        notify("FINANDATA | MASTER CANCEL/REJECT SYNC\n" + "\n".join(notes))


def _modify_mapped_pending(db_path, mid, master, notify):
    with _connect(db_path) as c:
        rows = c.execute("SELECT * FROM copy_mappings WHERE master_order_id=?", (mid,)).fetchall()
    notes=[]
    for row in rows:
        if row["status"] not in ("SUBMITTED", "PARTIAL", "OPEN", "PAPER") or not row["follower_order_id"]:
            continue
        try:
            current = _follower_order_status(row["broker"], row["follower_order_id"])
            current_status = "OPEN" if str(row["follower_order_id"]).startswith("PAPER-") else _normal_status(current.get("status"))
            if current_status != "OPEN":
                notes.append(f"{row['broker']}: follower order is no longer pending; manual review required.")
                continue
            _modify_follower(row["broker"], row["follower_order_id"], master)
            notes.append(f"{row['broker']}: pending order modification submitted.")
        except Exception as e:
            notes.append(f"{row['broker']}: modification failed/uncertain: {e}")
    if notes:
        notify("FINANDATA | MASTER MODIFY SYNC\n" + "\n".join(notes))


def _reconcile(db_path, notify):
    with _connect(db_path) as c:
        rows = c.execute("SELECT * FROM copy_mappings WHERE status IN ('SUBMITTED','PARTIAL','OPEN','CANCEL_REQUESTED','PAPER') AND follower_order_id IS NOT NULL").fetchall()
    for row in rows:
        try:
            data = _follower_order_status(row["broker"], row["follower_order_id"])
            status = _normal_status(data.get("status"))
            filled = int(data.get("filled_quantity", data.get("filled", 0)) or 0)
            pending = int(data.get("pending_quantity", data.get("pending", 0)) or 0)
            if status != row["status"] or filled != int(row["filled_qty"] or 0):
                with _connect(db_path) as c:
                    c.execute("UPDATE copy_mappings SET status=?,filled_qty=?,updated_at=? WHERE id=?",
                              (status, filled, datetime.now(IST).isoformat(), row["id"]))
                notify(f"FINANDATA COPY UPDATE | {row['broker']}\nMaster order: {row['master_order_id']}\nFollower order: {row['follower_order_id']}\nStatus: {status}\nFilled: {filled} | Pending: {pending}")
        except Exception:
            LOG.exception("Follower reconciliation failed: %s %s", row["broker"], row["follower_order_id"])


def _upstox_stream_url():
    if not MASTER_TOKEN:
        raise CopyError("MASTER_UPSTOX_ACCESS_TOKEN (or UPSTOX_ACCESS_TOKEN) is missing.")
    r = upstox_transport.request("GET", UPSTOX_API + "/v2/feed/portfolio-stream-feed/authorize",
                                 headers={"Authorization":f"Bearer {MASTER_TOKEN}", "Accept":"application/json"},
                                 params={"update_types":"order"}, timeout=REQUEST_TIMEOUT)
    r.raise_for_status()
    j = r.json()
    data = j.get("data", {})
    url = data.get("authorized_redirect_uri") or data.get("authorizedRedirectUri")
    if not url:
        raise CopyError("Upstox did not return an authorized portfolio WebSocket URL.")

    # Log only the hostname; never log the temporary authorization URL/token.
    from urllib.parse import urlparse
    host = urlparse(url).hostname
    if not host:
        raise CopyError("Upstox returned an invalid portfolio WebSocket URL.")
    LOG.info("Upstox portfolio WebSocket hostname: %s", host)
    return url


def stream_loop(db_path, notify, stop_event):
    """Reconnects to the Upstox master order stream. Requires websocket-client."""
    try:
        import websocket
    except ImportError:
        LOG.error("websocket-client is missing; copy monitor cannot start.")
        return
    last_reconcile = 0
    while not stop_event.is_set():
        if _setting(db_path, "monitor_enabled", "0") != "1":
            stop_event.wait(2); continue
        if _setting(db_path, "copy_kill", "0") == "1":
            stop_event.wait(2); continue
        ws = None
        try:
            url = _upstox_stream_url()
            ws = websocket.create_connection(url, timeout=30, enable_multithread=True, suppress_origin=True,
                                              **upstox_transport.websocket_proxy_kwargs())
            LOG.info("Upstox master portfolio order stream connected")
            notify("FINANDATA COPY MONITOR: connected to Upstox master order stream. NIFTY options only.")
            while not stop_event.is_set() and _setting(db_path, "monitor_enabled", "0") == "1" and _setting(db_path, "copy_kill", "0") != "1":
                try:
                    raw = ws.recv()
                    if not raw: continue
                    evt = json.loads(raw)
                    _process_master_event(db_path, evt, notify)
                except websocket.WebSocketTimeoutException:
                    pass
                except json.JSONDecodeError:
                    LOG.warning("Ignoring non-JSON master stream message")
                except Exception:
                    LOG.exception("Master order event processing failed")
                if time.time() - last_reconcile >= 15:
                    _reconcile(db_path, notify)
                    last_reconcile = time.time()
        except Exception:
            LOG.exception("Upstox master stream disconnected; reconnecting")
            stop_event.wait(5)
        finally:
            if ws:
                try: ws.close()
                except Exception: pass



def _position_rows(value):
    """Normalize broker position payloads into a list of dictionaries."""
    if isinstance(value, list):
        return [x for x in value if isinstance(x, dict)]
    if isinstance(value, dict):
        for key in ("net", "positions", "data"):
            candidate = value.get(key)
            if isinstance(candidate, list):
                return [x for x in candidate if isinstance(x, dict)]
    return []


def _fmt_num(value, decimals=2):
    try:
        return f"{float(value or 0):,.{decimals}f}"
    except (TypeError, ValueError):
        return str(value if value is not None else "-")


def _account_positions_upstox(token):
    data = _upstox_request("GET", "/v2/portfolio/short-term-positions", token)
    return _position_rows(data)


def _account_positions_zerodha():
    data = _kite_request("GET", "/portfolio/positions")
    # Kite returns {net: [...], day: [...]}; net represents current carried positions.
    if isinstance(data, dict):
        return _position_rows(data.get("net", []))
    return _position_rows(data)


def _greek_value(option_payload):
    if not isinstance(option_payload, dict):
        return None
    greeks = option_payload.get("option_greeks") or option_payload.get("greeks") or {}
    if not isinstance(greeks, dict):
        return None
    out = {}
    for key in ("delta", "gamma", "vega", "theta"):
        try:
            out[key] = float(greeks[key]) if greeks.get(key) is not None else None
        except (TypeError, ValueError):
            out[key] = None
    return out if any(v is not None for v in out.values()) else None


def _nifty_contract_identity(value):
    """Canonical NIFTY option identity across Zerodha compact and Upstox spaced symbols."""
    text = str(value or "").upper().replace("_", " ").strip()
    compact = re.match(r"^(BANKNIFTY|NIFTY)(\d{2})([1-9OND])(\d{1,2})(\d{4,6})(CE|PE)$", text.replace(" ", ""))
    if compact:
        underlying = compact.group(1)
        code = compact.group(3)
        month = int(code) if code.isdigit() else {"O": 10, "N": 11, "D": 12}[code]
        try:
            expiry = date(2000 + int(compact.group(2)), month, int(compact.group(4))).isoformat()
        except ValueError:
            return None
        return (underlying, expiry, float(compact.group(5)), compact.group(6))
    spaced = re.search(r"(BANKNIFTY|NIFTY)\s*(\d{1,2})\s*(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)\s*(20\d{2}|\d{2})?\s*(\d{4,6})\s*(CE|PE)$", text)
    if spaced:
        underlying, day, mon, yr, strike, side = spaced.groups()
        year = (2000 + int(yr) if len(yr) == 2 else int(yr)) if yr else datetime.now(IST).year
        try:
            expiry = date(year, datetime.strptime(mon, "%b").month, int(day)).isoformat()
        except ValueError:
            return None
        return (underlying, expiry, float(strike), side)
    return None



def _nifty_option_greek_lookup(position_rows):
    """Fetch NIFTY and BANKNIFTY option-chain Greeks for open contracts."""
    lookup = {}
    expiries_by_underlying = {"NIFTY": set(), "BANKNIFTY": set()}
    aliases_by_underlying = {"NIFTY": {}, "BANKNIFTY": {}}
    for row in position_rows:
        if not isinstance(row, dict):
            continue
        for key in ("instrument_key", "instrument_token", "trading_symbol", "tradingsymbol", "symbol"):
            value = row.get(key)
            if value:
                direct = _greek_value(row)
                if direct:
                    lookup[str(value)] = direct
        expiry = row.get("expiry") or row.get("expiry_date")
        for field in ("trading_symbol", "tradingsymbol", "symbol"):
            identity = _nifty_contract_identity(row.get(field))
            if identity:
                underlying, expiry_from_symbol, _, _ = identity
                expiries_by_underlying[underlying].add(str(expiry or expiry_from_symbol)[:10])
                row["_nifty_contract_identity"] = identity
                break

    if not MASTER_TOKEN:
        return lookup

    instrument_keys = {
        "NIFTY": os.getenv("NIFTY_INSTRUMENT_KEY", "NSE_INDEX|Nifty 50"),
        "BANKNIFTY": os.getenv("BANKNIFTY_INSTRUMENT_KEY", "NSE_INDEX|Nifty Bank"),
    }
    for underlying, instrument_key in instrument_keys.items():
        contracts = []
        for period in ("current_week", "current_month"):
            try:
                data = _upstox_request("GET", "/v2/option/contract", MASTER_TOKEN,
                                       params={"instrument_key": instrument_key, "expiry_date": period})
                rows = data if isinstance(data, list) else data.get("contracts", []) if isinstance(data, dict) else []
                contracts.extend(rows)
            except Exception as exc:
                LOG.warning("%s contract lookup for %s failed: %s", underlying, period, exc)
        for row in contracts:
            ikey = row.get("instrument_key")
            if ikey:
                aliases_by_underlying[underlying].setdefault(str(ikey), set()).add(str(ikey))
                for field in ("trading_symbol", "tradingsymbol", "symbol"):
                    if row.get(field):
                        aliases_by_underlying[underlying][str(ikey)].add(str(row[field]))
            expiry = row.get("expiry") or row.get("expiry_date")
            if expiry:
                expiries_by_underlying[underlying].add(str(expiry)[:10])

        for expiry in sorted(expiries_by_underlying[underlying]):
            try:
                chain_data = _upstox_request("GET", "/v2/option/chain", MASTER_TOKEN,
                                             params={"instrument_key": instrument_key, "expiry_date": expiry})
                chain_rows = chain_data if isinstance(chain_data, list) else chain_data.get("option_chain", chain_data.get("data", [])) if isinstance(chain_data, dict) else []
            except Exception as exc:
                LOG.warning("%s option-chain Greeks unavailable for expiry %s: %s", underlying, expiry, exc)
                continue
            for chain_row in chain_rows:
                for side_key in ("call_options", "put_options", "CE", "PE"):
                    option = chain_row.get(side_key)
                    if not isinstance(option, dict):
                        continue
                    greeks = _greek_value(option)
                    if not greeks:
                        continue
                    side = "CE" if side_key in ("call_options", "CE") else "PE"
                    strike = chain_row.get("strike_price") or chain_row.get("strike")
                    chain_expiry = chain_row.get("expiry") or chain_row.get("expiry_date") or expiry
                    try:
                        if strike is not None and chain_expiry:
                            canonical_expiry = datetime.strptime(str(chain_expiry)[:10], "%Y-%m-%d").date().isoformat()
                            lookup[(underlying, canonical_expiry, float(strike), side)] = greeks
                    except (TypeError, ValueError):
                        pass
                    market = option.get("market_data") if isinstance(option.get("market_data"), dict) else {}
                    aliases = set()
                    for field in ("instrument_key", "trading_symbol", "tradingsymbol", "symbol"):
                        if option.get(field):
                            aliases.add(str(option[field]))
                        if market.get(field):
                            aliases.add(str(market[field]))
                    for alias in aliases:
                        lookup[alias] = greeks
                        for contract_key, contract_names in aliases_by_underlying[underlying].items():
                            if alias == contract_key or alias in contract_names:
                                for name in contract_names:
                                    lookup[name] = greeks
    return lookup


def _position_account_specs():
    return {
        "MASTER": ("UPSTOX MASTER", MASTER_TOKEN, os.getenv("MASTER_UPSTOX_LABEL", "Master"), "UPSTOX"),
        "UPSTOX": ("UPSTOX FOLLOWER 1", UPSTOX_FOLLOWER_TOKEN, os.getenv("FOLLOWER_UPSTOX_LABEL", "Yash Gupta"), "UPSTOX"),
        "UPSTOX2": ("UPSTOX FOLLOWER 2", UPSTOX_FOLLOWER2_TOKEN, os.getenv("FOLLOWER2_UPSTOX_LABEL", "Upstox Follower 2"), "UPSTOX"),
        "ZERODHA": ("ZERODHA FOLLOWER", bool(KITE_API_KEY and KITE_ACCESS_TOKEN), os.getenv("ZERODHA_FOLLOWER_LABEL", "Zerodha Follower"), "ZERODHA"),
    }


def _fetch_position_account(key):
    specs = _position_account_specs()
    if key not in specs:
        raise CopyError("Unknown account selector. Use MASTER, UPSTOX, UPSTOX2, ZERODHA or ALL.")
    role, credential, label, broker = specs[key]
    if not credential:
        return {"key": key, "role": role, "label": label, "status": "NOT_CONFIGURED", "rows": []}
    try:
        rows = _account_positions_zerodha() if broker == "ZERODHA" else _account_positions_upstox(credential)
        open_rows = [r for r in rows if isinstance(r, dict) and float(r.get("quantity", r.get("net_quantity", 0)) or 0) != 0]
        return {"key": key, "role": role, "label": label, "status": "OK", "rows": open_rows}
    except Exception as exc:
        LOG.exception("Positions fetch failed for %s", key)
        return {"key": key, "role": role, "label": label, "status": "ERROR", "error": f"{type(exc).__name__}: {exc}", "rows": []}


def _position_pnl(row):
    value = row.get("pnl")
    if value is not None:
        try: return float(value)
        except (TypeError, ValueError): return None
    try:
        unreal = float(row.get("unrealised", row.get("unrealised_profit", 0)) or 0)
        realised = float(row.get("realised", row.get("realised_profit", 0)) or 0)
        return unreal + realised
    except (TypeError, ValueError):
        return None


def _format_greek_totals(result):
    g = result["greeks"]
    def fmt(key, decimals=3):
        value = g.get(key)
        return f"{value:+,.{decimals}f}" if value is not None else "UNKNOWN"
    return (f"Delta {fmt('delta')} | Gamma {fmt('gamma', 5)} | "
            f"Vega {fmt('vega')} | Theta {fmt('theta')}" +
            ("" if result.get("greeks_complete") else " | PARTIAL — missing Greek data for " + ", ".join(result.get("missing_greeks", [])[:4])))


def positions_snapshot(account="ALL"):
    """Fetch selected account positions and calculate signed Greeks, read-only."""
    selector = str(account or "ALL").upper()
    if selector in ("FOLLOWER", "UPSTOX_FOLLOWER"): selector = "UPSTOX"
    if selector in ("UPSTOX_MASTER",): selector = "MASTER"
    if selector not in ("ALL", "MASTER", "UPSTOX", "UPSTOX2", "ZERODHA"):
        raise CopyError("Usage: /positions [ALL|MASTER|UPSTOX|UPSTOX2|ZERODHA]")
    keys = ["MASTER", "UPSTOX", "UPSTOX2", "ZERODHA"] if selector == "ALL" else [selector]
    accounts = [_fetch_position_account(k) for k in keys]
    all_rows = [row for acc in accounts for row in acc["rows"]]
    lookup = _nifty_option_greek_lookup(all_rows)
    import portfolio_analytics
    analyses = {}
    for acc in accounts:
        analyses[acc["key"]] = portfolio_analytics.analyse_positions(acc["rows"], lookup)
    combined_rows = all_rows
    combined = portfolio_analytics.analyse_positions(combined_rows, lookup)
    # Preserve known Greek subtotals when an account is unavailable, but never
    # label the portfolio total complete. This is a partial estimate, not a
    # four-account consolidated figure.
    unavailable = [a.get("key") for a in accounts if a.get("status") != "OK"]
    if unavailable:
        combined["greeks_complete"] = False
        combined["unavailable_accounts"] = unavailable
    return {"selector": selector, "accounts": accounts, "analyses": analyses,
            "combined": combined, "updated_at": datetime.now(IST).isoformat()}


def positions_report(account="ALL", greek_only=False):
    snap = positions_snapshot(account)
    lines = ["FINANDATA | " + ("PORTFOLIO GREEKS" if greek_only else "CURRENT POSITIONS + GREEKS"),
             f"Updated: {datetime.now(IST):%d-%b-%Y %I:%M:%S %p IST}",
             "Greek convention: signed net quantity × per-contract Greeks; Vega per 1 IV percentage point; Theta per day."]
    grand_pnl = 0.0
    pnl_complete = True
    for acc in snap["accounts"]:
        analysis = snap["analyses"][acc["key"]]
        lines.append(f"\n{acc['role']} | {acc['label']} | {acc['status']}")
        if acc["status"] != "OK":
            lines.append(acc.get("error", "Credentials not configured"))
            continue
        if not acc["rows"]:
            lines.append("No open positions")
        else:
            account_pnl = 0.0
            account_pnl_complete = True
            enriched_by_identity = {id(x): x for x in analysis["positions"]}
            for raw in acc["rows"]:
                symbol = (raw.get("trading_symbol") or raw.get("tradingsymbol") or raw.get("instrument_key") or raw.get("instrument_token") or "Unknown")
                qty = raw.get("quantity", raw.get("net_quantity", 0))
                avg = raw.get("average_price", raw.get("buy_price", 0))
                ltp = raw.get("last_price", raw.get("ltp", 0))
                pnl = _position_pnl(raw)
                if pnl is None: account_pnl_complete = False
                else: account_pnl += pnl
                enriched = next((x for x in analysis["positions"] if x is raw), None)
                # Rows are copied by analyse_positions; match by symbol + signed quantity.
                if enriched is None:
                    enriched = next((x for x in analysis["positions"] if
                                     str(x.get("trading_symbol") or x.get("tradingsymbol") or x.get("instrument_key") or x.get("instrument_token") or "") == str(symbol)
                                     and float(x.get("_quantity", 0)) == float(qty or 0)), {})
                greeks = enriched.get("_greeks") if isinstance(enriched, dict) else None
                symbol_upper = str(symbol).upper()
                exchange_upper = str(raw.get("exchange") or raw.get("exchange_segment") or "").upper()
                instrument_type = str(raw.get("instrument_type") or raw.get("instrument_type_name") or "").upper()
                is_option_position = (exchange_upper in ("NFO", "NSE_FO", "NSEFO") or
                                      instrument_type in ("CE", "PE", "OPTIDX", "OPTSTK") or
                                      (symbol_upper.startswith("NIFTY") and symbol_upper.endswith(("CE", "PE"))))
                if is_option_position:
                    def pos_greek(key, decimals=3):
                        value = greeks.get(key) if isinstance(greeks, dict) else None
                        return f"{float(value)*float(qty):+,.{decimals}f}" if value is not None else "UNKNOWN"
                    greek_text = (f"Δ {pos_greek('delta')} | Γ {pos_greek('gamma', 5)} | "
                                  f"V {pos_greek('vega')} | Θ {pos_greek('theta')}")
                else:
                    greek_text = "Greeks N/A (non-option)"
                pnl_text = f"₹{_fmt_num(pnl)}" if pnl is not None else "UNKNOWN"
                if greek_only:
                    lines.append(f"{symbol} | Qty {qty} | {greek_text}")
                else:
                    lines.append(f"{symbol} | Qty {qty} | Avg ₹{_fmt_num(avg)} | LTP ₹{_fmt_num(ltp)} | P&L {pnl_text}")
                    lines.append("  " + greek_text)
            if account_pnl_complete:
                lines.append(f"Account reported P&L: ₹{_fmt_num(account_pnl)}")
                grand_pnl += account_pnl
            else:
                lines.append("Account P&L: INCOMPLETE (one or more position P&L fields unavailable)")
                pnl_complete = False
        lines.append("Account option Greeks: " + _format_greek_totals(analysis))
    greek_heading = "COMBINED FOUR-ACCOUNT GREEKS" if snap["selector"] == "ALL" else "SELECTED ACCOUNT GREEKS"
    lines.append("\n" + greek_heading + ": " + _format_greek_totals(snap["combined"]))
    if not greek_only:
        if pnl_complete and all(a["status"] == "OK" for a in snap["accounts"]):
            pnl_label = "Combined reported P&L" if snap["selector"] == "ALL" else "Selected account reported P&L"
            lines.append(f"{pnl_label}: ₹{_fmt_num(grand_pnl)}")
        else:
            lines.append("Combined P&L: INCOMPLETE — one or more account/position values unavailable")
    lines.append("\nRead-only. No orders were placed, modified, or cancelled.")
    return "\n".join(lines)


def all_accounts_positions_report():
    """Backward-compatible alias for the consolidated positions report."""
    return positions_report("ALL")


def stress_report():
    snap = positions_snapshot("ALL")
    combined = snap["combined"]
    if not combined["greeks_complete"]:
        return ("FINANDATA | PORTFOLIO STRESS TEST\n"
                "UNAVAILABLE: complete Greeks for all four accounts are required.\n"
                "Review /positions and broker data coverage first. Missing Greeks are never treated as zero.\n"
                "Note: India VIX percentage changes cannot be translated directly into implied-volatility point changes without a calibrated relationship.")
    import portfolio_analytics
    scenarios = portfolio_analytics.stress_scenarios(combined["greeks"])
    lines = ["FINANDATA | PORTFOLIO STRESS TEST (GREEK APPROXIMATION)",
             "Combined four-account portfolio | NIFTY spot shocks ±200 points; IV shocks ±2.0 vol points; theta 1 day.",
             "India VIX +20%/-10% is not modelled as an equal IV percentage-point move."]
    for item in scenarios:
        lines.append(f"{item['scenario']} → Estimated P&L ₹{item['estimated_pnl']:+,.2f}")
    lines.append("Approximation: Δ×spot move + ½Γ×move² + Vega×IV-point move + Theta×days. Excludes higher-order effects, skew, changing Greeks, slippage and execution costs.")
    return "\n".join(lines)


def test_connections(db_path):
    """Read-only broker checks. Never places, modifies, or cancels an order."""
    results = []
    if not MASTER_TOKEN:
        results.append("Upstox master: NOT CONFIGURED (MASTER_UPSTOX_ACCESS_TOKEN / UPSTOX_ACCESS_TOKEN)")
    else:
        try:
            data = _upstox_request("GET", "/v2/user/profile", MASTER_TOKEN)
            user = data.get("user_name") or data.get("user_id") or "profile returned" if isinstance(data, dict) else "profile returned"
            results.append(f"Upstox master: OK ({user})")
        except Exception as e:
            results.append(f"Upstox master: FAILED ({type(e).__name__}: {e})")
    if not UPSTOX_FOLLOWER_TOKEN:
        results.append("Upstox follower: NOT CONFIGURED (FOLLOWER_UPSTOX_ACCESS_TOKEN)")
    else:
        try:
            data = _upstox_request("GET", "/v2/user/profile", UPSTOX_FOLLOWER_TOKEN)
            user = data.get("user_name") or data.get("user_id") or "profile returned" if isinstance(data, dict) else "profile returned"
            results.append(f"Upstox follower: OK ({user})")
        except Exception as e:
            results.append(f"Upstox follower: FAILED ({type(e).__name__}: {e})")
    if not UPSTOX_FOLLOWER2_TOKEN:
        results.append("Upstox follower 2: NOT CONFIGURED (FOLLOWER2_UPSTOX_ACCESS_TOKEN)")
    else:
        try:
            data = _upstox_request("GET", "/v2/user/profile", UPSTOX_FOLLOWER2_TOKEN)
            user = data.get("user_name") or data.get("user_id") or "profile returned" if isinstance(data, dict) else "profile returned"
            results.append(f"Upstox follower 2: OK ({user})")
        except Exception as e:
            results.append(f"Upstox follower 2: FAILED ({type(e).__name__}: {e})")
    if not KITE_API_KEY or not KITE_ACCESS_TOKEN:
        results.append("Zerodha follower: NOT CONFIGURED (ZERODHA_API_KEY / ZERODHA_ACCESS_TOKEN)")
    else:
        try:
            profile = _kite_request("GET", "/user/profile")
            user = profile.get("user_name") or profile.get("user_id") or "profile returned" if isinstance(profile, dict) else "profile returned"
            orders = _kite_request("GET", "/orders")
            count = len(orders) if isinstance(orders, list) else "available"
            results.append(f"Zerodha follower: OK ({user}); order-book read: OK ({count} records)")
        except Exception as e:
            results.append(f"Zerodha follower: FAILED ({type(e).__name__}: {e})")
    _audit(db_path, None, "READ_ONLY_CONNECTION_TEST", {"results": results})
    return "FINANDATA READ-ONLY CONNECTION TEST\n" + "\n".join(results) + "\nNo orders were placed, modified, or cancelled."

def status_text(db_path):
    with _connect(db_path) as c:
        counts = c.execute("SELECT copy_state,COUNT(*) n FROM copy_master_orders GROUP BY copy_state").fetchall()
        maps = c.execute("SELECT broker,status,COUNT(*) n FROM copy_mappings GROUP BY broker,status").fetchall()
    return ("FINANDATA COPY TRADING\n"
            f"Mode: {MODE.upper()} | Live gate: {'ON' if LIVE_ENABLED else 'OFF'} | Max lots: {MAX_COPY_LOTS}\n"
            f"Monitor: {'ON' if _setting(db_path,'monitor_enabled')=='1' else 'OFF'}\n"
            f"Kill switch: {'ON' if _setting(db_path,'copy_kill')=='1' else 'OFF'}\n"
            f"Master token configured: {'Yes' if MASTER_TOKEN else 'No'}\n"
            f"Upstox follower 1 token configured: {'Yes' if UPSTOX_FOLLOWER_TOKEN else 'No'}\n"
            f"Upstox follower 2 token configured: {'Yes' if UPSTOX_FOLLOWER2_TOKEN else 'No'}\n"
            f"Zerodha API key/token configured: {'Yes' if KITE_API_KEY and KITE_ACCESS_TOKEN else 'No'}\n"
            "Master orders: " + (", ".join(f"{x['copy_state']}={x['n']}" for x in counts) or "none") + "\n"
            "Follower mappings: " + (", ".join(f"{x['broker']} {x['status']}={x['n']}" for x in maps) or "none"))


def orders_text(db_path, limit=15):
    with _connect(db_path) as c:
        rows = c.execute("SELECT master_order_id,symbol,status,copy_state,received_at FROM copy_master_orders ORDER BY received_at DESC LIMIT ?", (limit,)).fetchall()
        maps = c.execute("SELECT broker,follower_order_id,requested_qty,filled_qty,status,master_order_id FROM copy_mappings ORDER BY id DESC LIMIT ?", (limit*2,)).fetchall()
    out=["FINANDATA COPY ORDERS | MASTER"]
    out += [f"{r['master_order_id']} | {r['symbol']} | {r['status']} | {('LATE_COPY_REVIEW_REQUIRED' if r['status']=='COMPLETE' and r['copy_state']=='AWAITING_QTY' else 'PARTIAL_RECONCILIATION_REQUIRED' if r['status']=='PARTIAL' and r['copy_state']=='AWAITING_QTY' else r['copy_state'])}" for r in rows] or ["No master NIFTY option orders captured."]
    out.append("\nFOLLOWERS")
    out += [f"{r['broker']} | master {r['master_order_id']} | order {r['follower_order_id']} | qty {r['requested_qty']} | filled {r['filled_qty']} | {r['status']}" for r in maps] or ["No follower orders."]
    return "\n".join(out)


def set_monitor(db_path, enabled):
    _set_setting(db_path, "monitor_enabled", "1" if enabled else "0")
    _audit(db_path, None, "MONITOR_ON" if enabled else "MONITOR_OFF", {})


def kill(db_path, notify=None):
    _set_setting(db_path, "copy_kill", "1")
    _set_setting(db_path, "monitor_enabled", "0")
    _audit(db_path, None, "COPY_KILL_ON", {})
    # Cancel only still-pending mapped orders; never close already-filled positions.
    with _connect(db_path) as c:
        ids = [r[0] for r in c.execute("SELECT DISTINCT master_order_id FROM copy_mappings WHERE status IN ('SUBMITTED','PARTIAL','OPEN','CANCEL_REQUESTED','PAPER')").fetchall()]
    if notify:
        for mid in ids:
            _cancel_mapped_pending(db_path, mid, notify)


def unkill(db_path):
    _set_setting(db_path, "copy_kill", "0")
    _audit(db_path, None, "COPY_KILL_OFF", {})


def handle_quantity_command(db_path, args):
    """New syntax: ID UPSTOX|UPSTOX2|ZERODHA QTY; ID ALL Q1 Q2 Q3.
    Legacy ID UPSTOX_QTY ZERODHA_QTY remains supported.
    """
    parts = args.split()
    if len(parts) == 3 and parts[1].upper() in ("UPSTOX", "UPSTOX2", "ZERODHA"):
        target, qty = parts[1].upper(), int(parts[2])
        vals = {"UPSTOX":0,"UPSTOX2":0,"ZERODHA":0}; vals[target] = qty
        return copy_quantities(db_path, parts[0], vals["UPSTOX"], vals["ZERODHA"]) if target != "UPSTOX2" else copy_quantities(db_path, parts[0], 0, 0, qty)
    if len(parts) == 3 and parts[1].upper() == "ALL":
        q = int(parts[2]); return copy_quantities(db_path, parts[0], q, q, q)
    if len(parts) == 5 and parts[1].upper() == "ALL":
        return copy_quantities(db_path, parts[0], int(parts[2]), int(parts[4]), int(parts[3]))
    if len(parts) == 4 and parts[1].upper() == "ALL":
        return copy_quantities(db_path, parts[0], int(parts[2]), int(parts[3]))
    if len(parts) == 3:
        # Legacy: ID UPSTOX_QTY ZERODHA_QTY
        return copy_quantities(db_path, parts[0], int(parts[1]), int(parts[2]))
    raise CopyError("Usage: /copyqty ID UPSTOX|UPSTOX2|ZERODHA QTY | ID ALL QTY | ID ALL UPSTOX1_QTY UPSTOX2_QTY ZERODHA_QTY | legacy: ID UPSTOX_QTY ZERODHA_QTY")


def handle_resize_command(db_path, args):
    parts = args.split()
    if len(parts) == 3 and parts[1].upper() in ("UPSTOX", "UPSTOX2", "ZERODHA"):
        mid, target, qty = parts[0], parts[1].upper(), int(parts[2])
        with _connect(db_path) as c:
            rows = c.execute("SELECT broker,requested_qty FROM copy_mappings WHERE master_order_id=?", (mid,)).fetchall()
        current = {r["broker"]: int(r["requested_qty"] or 0) for r in rows}
        current[target] = qty
        return resize_quantities(db_path, mid, current.get("UPSTOX",0), current.get("ZERODHA",0), current.get("UPSTOX2",0))
    if len(parts) == 3 and parts[1].upper() == "ALL":
        q=int(parts[2]); return resize_quantities(db_path,parts[0],q,q,q)
    if len(parts) == 5 and parts[1].upper() == "ALL":
        return resize_quantities(db_path,parts[0],int(parts[2]),int(parts[4]),int(parts[3]))
    if len(parts) == 4 and parts[1].upper() == "ALL":
        return resize_quantities(db_path,parts[0],int(parts[2]),int(parts[3]))
    if len(parts) == 3:
        return resize_quantities(db_path,parts[0],int(parts[1]),int(parts[2]))
    raise CopyError("Usage: /copyresize ID UPSTOX|UPSTOX2|ZERODHA QTY | ID ALL QTY | ID ALL UPSTOX1_QTY UPSTOX2_QTY ZERODHA_QTY | legacy: ID UPSTOX_QTY ZERODHA_QTY")

def start_background(db_path, notify, stop_event):
    init_db(db_path)
    t = threading.Thread(target=stream_loop, args=(db_path, notify, stop_event),
                         name="finandata-copy-stream", daemon=True)
    t.start()
    return t
