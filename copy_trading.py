"""Finandata V6 NIFTY-options master/follower copy engine.

Default is PAPER mode. Live routing is fail-closed and requires explicit
COPY_LIVE_ENABLED=true plus independent credentials for both followers.
Master events are sourced only from the Upstox master portfolio stream.
"""
from __future__ import annotations
import csv, hashlib, io, json, logging, os, re, sqlite3, threading, time
from datetime import datetime, date
from zoneinfo import ZoneInfo
from urllib.parse import urlencode
import requests

IST = ZoneInfo("Asia/Kolkata")
LOG = logging.getLogger("finandata.copy")
UPSTOX_API = "https://api.upstox.com"
UPSTOX_ORDER_API = os.getenv("COPY_UPSTOX_ORDER_URL", "https://api-hft.upstox.com").rstrip("/")
KITE_API = "https://api.kite.trade"
MASTER_TOKEN = os.getenv("MASTER_UPSTOX_ACCESS_TOKEN", os.getenv("UPSTOX_ACCESS_TOKEN", "")).strip()
UPSTOX_FOLLOWER_TOKEN = os.getenv("FOLLOWER_UPSTOX_ACCESS_TOKEN", "").strip()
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


def _kite_request(method, path, data=None):
    r = requests.request(method, KITE_API + path, headers=_kite_headers(), data=data, timeout=REQUEST_TIMEOUT)
    r.raise_for_status()
    j = r.json()
    if j.get("status") == "error":
        raise CopyError(f"Zerodha API error: {j.get('message') or j}")
    return j.get("data", j)


def _upstox_request(method, path, token, data=None, params=None, order=False):
    if not token:
        raise CopyError("Upstox follower token is not configured in Render.")
    base = UPSTOX_ORDER_API if order else UPSTOX_API
    r = requests.request(method, base + path, headers=_headers_up(token), json=data,
                         params=params, timeout=REQUEST_TIMEOUT)
    r.raise_for_status()
    j = r.json()
    if j.get("status") == "error" or j.get("errors"):
        raise CopyError(f"Upstox API error: {j}")
    return j.get("data", j)


def _normal_status(value):
    s = str(value or "").strip().lower().replace("_", " ")
    if s in ("complete", "completed", "filled"):
        return "COMPLETE"
    if s in ("cancelled", "canceled", "cancel"):
        return "CANCELLED"
    if s in ("rejected",):
        return "REJECTED"
    if s in ("open", "put order req received", "validation pending", "open pending", "trigger pending", "modify pending", "modify validation pending", "cancel pending", "partially filled"):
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
    r = requests.get(KITE_API + "/instruments/NFO", headers={"X-Kite-Version":"3",
                    "Authorization":f"token {KITE_API_KEY}:{KITE_ACCESS_TOKEN}"}, timeout=30)
    r.raise_for_status()
    rows = list(csv.DictReader(io.StringIO(r.text)))
    _INSTRUMENT_CACHE.update(day=today, rows=rows)
    return rows


def _resolve_zerodha_contract(evt):
    expiry, strike, opt_type = _symbol_parts(evt)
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


def _place_upstox(master, qty, tag):
    if master["variety"] not in ("SIMPLE", "REGULAR", ""):
        raise CopyError("Only regular/simple master orders can be copied.")
    payload = {"quantity": int(qty), "product": master["product"] or PRODUCT_UPSTOX_DEFAULT,
               "validity": master["validity"] or "DAY", "price": master["price"],
               "trigger_price": master["trigger_price"], "tag": tag,
               "instrument_token": master["instrument_key"], "order_type": master["order_type"],
               "transaction_type": master["transaction_type"], "disclosed_quantity": 0,
               "is_amo": False, "slice": False}
    result = _upstox_request("POST", "/v3/order/place", UPSTOX_FOLLOWER_TOKEN, payload, order=True)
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
        if broker == "UPSTOX":
            oid, result = _place_upstox(master, qty, tag)
        elif broker == "ZERODHA":
            contract = _resolve_zerodha_contract(master["raw"])
            lot_size = int(contract.get("lot_size") or 0)
            if lot_size <= 0 or qty % lot_size:
                raise CopyError(f"Zerodha quantity {qty} is not a multiple of contract lot size {lot_size}.")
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


def copy_quantities(db_path, master_order_id, upstox_qty, zerodha_qty):
    if _setting(db_path, "copy_kill", "0") == "1":
        raise CopyError("Copy kill switch is ON.")
    if not (_is_nifty_option(_get_master_payload(db_path, master_order_id))):
        raise CopyError("This master order is not a recognized NIFTY option order.")
    with _connect(db_path) as c:
        row = c.execute("SELECT payload,copy_state FROM copy_master_orders WHERE master_order_id=?", (str(master_order_id),)).fetchone()
    if not row:
        raise CopyError("Master order not found. It may not have been detected by the Upstox stream.")
    if row["copy_state"] != "AWAITING_QTY":
        raise CopyError(f"This master order is not awaiting quantities ({row['copy_state']}).")
    master = json.loads(row["payload"])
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
        missing = []
        if not MASTER_TOKEN: missing.append("master Upstox token")
        if not UPSTOX_FOLLOWER_TOKEN and int(upstox_qty) > 0: missing.append("Upstox follower token")
        if not KITE_API_KEY or not KITE_ACCESS_TOKEN: missing.append("Zerodha API key/access token (needed for current NIFTY lot-size mapping)")
        if int(zerodha_qty) > 0 and os.getenv("ZERODHA_STATIC_IP_CONFIRMED", "false").lower() != "true":
            missing.append("confirmed Zerodha-whitelisted static outbound IP")
        if missing:
            raise CopyError("Live copy preflight blocked. Configure: " + ", ".join(missing) + ".")
        if master.get("is_amo"):
            raise CopyError("AMO master orders are not supported in this release; no follower order submitted.")
        n = datetime.now(IST)
        if n.weekday() >= 5 or not (n.replace(hour=9,minute=15,second=0,microsecond=0) <= n <= n.replace(hour=15,minute=30,second=0,microsecond=0)):
            raise CopyError("Live copy execution is restricted to regular NSE market hours (weekdays 09:15–15:30 IST).")
        contract = _resolve_zerodha_contract(master["raw"])
        lot_size = int(contract.get("lot_size") or 0)
        if lot_size <= 0 or (int(upstox_qty) > 0 and int(upstox_qty) % lot_size) or (int(zerodha_qty) > 0 and int(zerodha_qty) % lot_size):
            raise CopyError(f"Follower quantities must be multiples of the current NIFTY lot size ({lot_size}).")
        if MAX_COPY_LOTS > 0 and max(int(upstox_qty), int(zerodha_qty)) > lot_size * MAX_COPY_LOTS:
            raise CopyError(f"Follower quantity exceeds COPY_MAX_LOTS={MAX_COPY_LOTS} (current lot size {lot_size}). Increase the cap only after testing.")
    results=[]
    errors=[]
    for broker, qty in (("UPSTOX", int(upstox_qty)), ("ZERODHA", int(zerodha_qty))):
        if qty < 0:
            raise CopyError("Follower quantities cannot be negative. Use 0 to skip a follower.")
        try:
            results.append(_copy_one(db_path, master, broker, qty))
        except Exception as e:
            errors.append(f"{broker}: {e}")
    state = "COPIED" if not errors else "PARTIAL_OR_FAILED"
    with _connect(db_path) as c:
        c.execute("UPDATE copy_master_orders SET copy_state=? WHERE master_order_id=?", (state, str(master_order_id)))
    _audit(db_path, str(master_order_id), "QUANTITIES_PROCESSED", {"upstox_qty":upstox_qty,"zerodha_qty":zerodha_qty,"results":results,"errors":errors})
    return "FINANDATA COPY RESULT\n" + "\n".join(results + errors) + "\nCheck /copyorders and both broker order books. Submitted does not mean filled."


def resize_quantities(db_path, master_order_id, upstox_qty, zerodha_qty):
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
    qtys = {"UPSTOX":int(upstox_qty), "ZERODHA":int(zerodha_qty)}
    if any(q < 0 for q in qtys.values()): raise CopyError("Quantities cannot be negative; use 0 to cancel a pending follower order.")
    if MODE == "live" and LIVE_ENABLED and qtys["ZERODHA"] > 0:
        contract = _resolve_zerodha_contract(master["raw"])
        lot_size = int(contract.get("lot_size") or 0)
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
    with _connect(db_path) as c:
        old = c.execute("SELECT payload,copy_state FROM copy_master_orders WHERE master_order_id=?", (mid,)).fetchone()
        if old is None:
            state = "TERMINAL_NO_COPY" if master["status"] in ("CANCELLED", "REJECTED") else "AWAITING_QTY"
            c.execute("INSERT INTO copy_master_orders(master_order_id,received_at,symbol,status,payload,copy_state) VALUES(?,?,?,?,?,?)",
                      (mid, datetime.now(IST).isoformat(), master["symbol"], master["status"], json.dumps(master), state))
            is_new = True
            previous = None
        else:
            previous = json.loads(old["payload"])
            is_new = False
            c.execute("UPDATE copy_master_orders SET symbol=?,status=?,payload=? WHERE master_order_id=?",
                      (master["symbol"], master["status"], json.dumps(master), mid))
    if is_new:
        if master["status"] not in ("CANCELLED", "REJECTED", "COMPLETE"):
            notify(f"FINANDATA | MASTER NIFTY ORDER DETECTED\nOrder ID: {mid}\n{master['symbol']} | {master['transaction_type']}\n"
                   f"Type: {master['order_type']} | Price: {master['price']} | Master qty: {master['quantity']}\n"
                   f"Enter follower quantities:\n/copyqty {mid} <UPSTOX_QTY> <ZERODHA_QTY>\nUse 0 to skip a follower. No follower order has been placed yet.")
        _audit(db_path, mid, "MASTER_ORDER_DETECTED", master)
        return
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
    if broker == "UPSTOX":
        data = _upstox_request("GET", "/v2/order/retrieve-all", UPSTOX_FOLLOWER_TOKEN, order=True)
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
    if broker == "UPSTOX":
        return _upstox_request("DELETE", "/v3/order/cancel", UPSTOX_FOLLOWER_TOKEN,
                               params={"order_id":order_id}, order=True)
    return _kite_request("DELETE", f"/orders/regular/{order_id}")


def _modify_follower(broker, order_id, master, quantity=None):
    if str(order_id).startswith("PAPER-"):
        return {"status":"PAPER_MODIFIED"}
    if broker == "UPSTOX":
        payload = {"order_id":order_id, "order_type":master["order_type"], "validity":master["validity"]}
        if quantity is not None: payload["quantity"] = int(quantity)
        if master["order_type"] in ("LIMIT", "SL"): payload["price"] = master["price"]
        if master["order_type"] in ("SL", "SL-M"): payload["trigger_price"] = master["trigger_price"]
        return _upstox_request("PUT", "/v3/order/modify", UPSTOX_FOLLOWER_TOKEN, payload, order=True)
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
    r = requests.get(UPSTOX_API + "/v2/feed/portfolio-stream-feed/authorize",
                     headers={"Authorization":f"Bearer {MASTER_TOKEN}", "Accept":"application/json"},
                     params={"update_types":"order"}, timeout=REQUEST_TIMEOUT)
    r.raise_for_status()
    j = r.json()
    data = j.get("data", {})
    url = data.get("authorized_redirect_uri") or data.get("authorizedRedirectUri")
    if not url:
        raise CopyError(f"Upstox did not return an authorized portfolio WebSocket URL: {j}")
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
            ws = websocket.create_connection(url, timeout=30, enable_multithread=True, suppress_origin=True)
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


def all_accounts_positions_report():
    """Read-only consolidated positions for master Upstox and both followers."""
    accounts = [
        ("UPSTOX MASTER", MASTER_TOKEN,
         os.getenv("MASTER_UPSTOX_LABEL", "Rakesh Gupta")),
        ("UPSTOX FOLLOWER", UPSTOX_FOLLOWER_TOKEN,
         os.getenv("FOLLOWER_UPSTOX_LABEL", "Yash Gupta")),
    ]
    lines = ["FINANDATA | CURRENT POSITIONS (READ-ONLY)",
             f"Updated: {datetime.now(IST):%d-%b-%Y %I:%M:%S %p IST}"]
    grand_pnl = 0.0
    pnl_accounts = 0

    for role, token, label in accounts:
        lines.append(f"\n{role} | {label}")
        if not token:
            lines.append("Status: NOT CONFIGURED")
            continue
        try:
            rows = _account_positions_upstox(token)
            open_rows = [r for r in rows if float(r.get("quantity", r.get("net_quantity", 0)) or 0) != 0]
            if not open_rows:
                lines.append("No open positions")
                # A successful empty response is distinct from a connection failure.
                continue
            account_pnl = 0.0
            has_pnl = False
            for r in open_rows:
                symbol = (r.get("trading_symbol") or r.get("tradingsymbol") or
                          r.get("instrument_token") or r.get("instrument_key") or "Unknown")
                qty = r.get("quantity", r.get("net_quantity", 0))
                avg = r.get("average_price", r.get("buy_price", 0))
                ltp = r.get("last_price", r.get("ltp", 0))
                pnl = r.get("pnl")
                if pnl is None:
                    unreal = float(r.get("unrealised", r.get("unrealised_profit", 0)) or 0)
                    realised = float(r.get("realised", r.get("realised_profit", 0)) or 0)
                    pnl = unreal + realised
                account_pnl += float(pnl or 0)
                has_pnl = True
                lines.append(f"{symbol} | Qty {qty} | Avg ₹{_fmt_num(avg)} | LTP ₹{_fmt_num(ltp)} | P&L ₹{_fmt_num(pnl)}")
            if has_pnl:
                grand_pnl += account_pnl
                pnl_accounts += 1
                lines.append(f"Account P&L: ₹{_fmt_num(account_pnl)}")
        except Exception as exc:
            LOG.exception("Positions fetch failed for %s", role)
            lines.append(f"Status: ERROR - {type(exc).__name__}: {exc}")

    lines.append("\nZERODHA FOLLOWER | " + os.getenv("ZERODHA_FOLLOWER_LABEL", "Manisha Gupta"))
    if not KITE_API_KEY or not KITE_ACCESS_TOKEN:
        lines.append("Status: NOT CONFIGURED")
    else:
        try:
            rows = _account_positions_zerodha()
            open_rows = [r for r in rows if float(r.get("quantity", 0) or 0) != 0]
            if not open_rows:
                lines.append("No open positions")
            else:
                account_pnl = 0.0
                for r in open_rows:
                    symbol = r.get("tradingsymbol") or r.get("trading_symbol") or r.get("instrument_token") or "Unknown"
                    qty = r.get("quantity", 0)
                    avg = r.get("average_price", 0)
                    ltp = r.get("last_price", 0)
                    pnl = r.get("pnl", 0) or 0
                    account_pnl += float(pnl)
                    lines.append(f"{symbol} | Qty {qty} | Avg ₹{_fmt_num(avg)} | LTP ₹{_fmt_num(ltp)} | P&L ₹{_fmt_num(pnl)}")
                lines.append(f"Account P&L: ₹{_fmt_num(account_pnl)}")
                grand_pnl += account_pnl
                pnl_accounts += 1
        except Exception as exc:
            LOG.exception("Positions fetch failed for Zerodha")
            lines.append(f"Status: ERROR - {type(exc).__name__}: {exc}")

    if pnl_accounts:
        lines.append(f"\nCombined reported P&L (successful accounts): ₹{_fmt_num(grand_pnl)}")
    lines.append("\nRead-only report. No orders were placed, modified, or cancelled.")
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
            f"Upstox follower token configured: {'Yes' if UPSTOX_FOLLOWER_TOKEN else 'No'}\n"
            f"Zerodha API key/token configured: {'Yes' if KITE_API_KEY and KITE_ACCESS_TOKEN else 'No'}\n"
            "Master orders: " + (", ".join(f"{x['copy_state']}={x['n']}" for x in counts) or "none") + "\n"
            "Follower mappings: " + (", ".join(f"{x['broker']} {x['status']}={x['n']}" for x in maps) or "none"))


def orders_text(db_path, limit=15):
    with _connect(db_path) as c:
        rows = c.execute("SELECT master_order_id,symbol,status,copy_state,received_at FROM copy_master_orders ORDER BY received_at DESC LIMIT ?", (limit,)).fetchall()
        maps = c.execute("SELECT broker,follower_order_id,requested_qty,filled_qty,status,master_order_id FROM copy_mappings ORDER BY id DESC LIMIT ?", (limit*2,)).fetchall()
    out=["FINANDATA COPY ORDERS | MASTER"]
    out += [f"{r['master_order_id']} | {r['symbol']} | {r['status']} | {r['copy_state']}" for r in rows] or ["No master NIFTY option orders captured."]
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
    parts = args.split()
    if len(parts) != 3:
        raise CopyError("Usage: /copyqty MASTER_ORDER_ID UPSTOX_QTY ZERODHA_QTY (use 0 to skip one follower).")
    return copy_quantities(db_path, parts[0], int(parts[1]), int(parts[2]))


def handle_resize_command(db_path, args):
    parts = args.split()
    if len(parts) != 3:
        raise CopyError("Usage: /copyresize MASTER_ORDER_ID NEW_UPSTOX_QTY NEW_ZERODHA_QTY (0 cancels a pending follower order).")
    return resize_quantities(db_path, parts[0], int(parts[1]), int(parts[2]))


def start_background(db_path, notify, stop_event):
    init_db(db_path)
    t = threading.Thread(target=stream_loop, args=(db_path, notify, stop_event),
                         name="finandata-copy-stream", daemon=True)
    t.start()
    return t
