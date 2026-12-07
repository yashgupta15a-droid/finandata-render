"""Conservative NIFTY Iron Condor trading layer for Finandata V5.

All order placement is gated by an expiring Telegram preview confirmation.
Protective wings are submitted before short options. Orders are LIMIT orders.
This module intentionally does not automate exits or retry uncertain orders.
"""
import os, json, time, uuid, logging
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from urllib.parse import quote
import requests
import upstox_transport

IST = ZoneInfo("Asia/Kolkata")
UP = "https://api.upstox.com"
ORDER_URL = os.getenv("UPSTOX_ORDER_URL", "https://api-hft.upstox.com")
TOKEN = os.getenv("UPSTOX_ACCESS_TOKEN", "").strip()
ORDER_TOKEN = os.getenv("UPSTOX_ORDER_ACCESS_TOKEN", "").strip() or TOKEN
LIVE_ENABLED = os.getenv("LIVE_TRADING_ENABLED", "false").lower() == "true"
MODE = os.getenv("TRADING_MODE", "live").lower()
CONFIRM_SECONDS = int(os.getenv("TRADE_CONFIRM_SECONDS", "90"))
MAX_LOTS = int(os.getenv("MAX_LOTS", "1"))
MAX_RISK = float(os.getenv("MAX_CONDOR_RISK_INR", "10000"))
WING_WIDTH = float(os.getenv("IRON_WING_WIDTH_POINTS", "100"))
TARGET_DELTA = float(os.getenv("IRON_SHORT_DELTA", "0.18"))
MAX_ABS_NET_DELTA = float(os.getenv("MAX_ABS_CONDOR_DELTA", "20"))
MAX_SPREAD_PCT = float(os.getenv("MAX_OPTION_SPREAD_PCT", "0.20"))
PRODUCT = os.getenv("UPSTOX_PRODUCT", "D")
LOG = logging.getLogger("finandata.trading")

class TradeError(RuntimeError): pass

def api_get(path, params=None):
    if not TOKEN: raise TradeError("UPSTOX_ACCESS_TOKEN is not configured")
    r = upstox_transport.request("GET", UP + path, headers={"Authorization": f"Bearer {TOKEN}", "Accept": "application/json"}, params=params, timeout=20)
    r.raise_for_status(); j = r.json()
    if j.get("status") == "error": raise TradeError(str(j))
    return j.get("data", j)

def api_order(payload):
    if not ORDER_TOKEN: raise TradeError("UPSTOX_ORDER_ACCESS_TOKEN (or UPSTOX_ACCESS_TOKEN fallback) is not configured")
    r = upstox_transport.request("POST", ORDER_URL + "/v3/order/place", headers={"Authorization": f"Bearer {ORDER_TOKEN}", "Accept": "application/json", "Content-Type": "application/json"}, json=payload, timeout=25)
    r.raise_for_status(); j = r.json()
    if j.get("status") == "error" or j.get("errors"):
        raise TradeError(f"Upstox order rejected: {j}")
    return j.get("data", j)

def positions():
    data = api_get("/v2/portfolio/short-term-positions")
    return data if isinstance(data, list) else data.get("positions", data.get("data", []))

def orders():
    if not ORDER_TOKEN: raise TradeError("Order access token is not configured")
    r=upstox_transport.request("GET", ORDER_URL+"/v2/order/retrieve-all",headers={"Authorization":f"Bearer {ORDER_TOKEN}","Accept":"application/json"},timeout=20)
    r.raise_for_status(); j=r.json()
    if j.get("status")=="error": raise TradeError(str(j))
    data=j.get("data",j)
    return data if isinstance(data,list) else data.get("orders",data.get("data",[]))

def money(x): return f"₹{float(x):,.2f}"

def _nested(opt, key):
    return opt.get(key, {}) if isinstance(opt.get(key), dict) else {}

def _option_fields(row, side):
    opt = row.get("call_options" if side == "CE" else "put_options", {}) or {}
    md = _nested(opt, "market_data")
    gr = _nested(opt, "option_greeks")
    return {
        "instrument_key": opt.get("instrument_key") or md.get("instrument_key"),
        "ltp": float(md.get("ltp", 0) or 0),
        "bid": float(md.get("bid_price", 0) or 0),
        "ask": float(md.get("ask_price", 0) or 0),
        "volume": float(md.get("volume", 0) or 0),
        "oi": float(md.get("oi", 0) or 0),
        "delta": float(gr.get("delta")) if gr.get("delta") is not None else None,
        "iv": float(gr.get("iv")) if gr.get("iv") is not None else None,
        "strike": float(row.get("strike_price")),
        "type": side,
    }

def build_candidate(underlying_key):
    """Construct a 1-lot, defined-risk condor from live option-chain data."""
    # Resolve nearest current-week expiry from contract endpoint.
    raw = api_get("/v2/option/contract", {"instrument_key": underlying_key, "expiry_date": "current_week"})
    contracts = raw if isinstance(raw, list) else raw.get("contracts", [])
    if not contracts:
        raw = api_get("/v2/option/contract", {"instrument_key": underlying_key, "expiry_date": "current_month"})
        contracts = raw if isinstance(raw, list) else raw.get("contracts", [])
    expiries = sorted({x.get("expiry") for x in contracts if x.get("expiry")})
    if not expiries: raise TradeError("No NIFTY option expiry returned by Upstox")
    expiry = expiries[0]
    chain_data = api_get("/v2/option/chain", {"instrument_key": underlying_key, "expiry_date": expiry})
    rows = chain_data if isinstance(chain_data, list) else chain_data.get("option_chain", chain_data.get("data", []))
    if not rows: raise TradeError("Upstox returned an empty NIFTY option chain")
    lot_sizes = {}
    for c in contracts:
        ik = c.get("instrument_key")
        if ik: lot_sizes[ik] = int(c.get("lot_size") or 0)
    spot_values = [float(r.get("underlying_spot_price")) for r in rows if r.get("underlying_spot_price")]
    if not spot_values: raise TradeError("Option chain did not provide underlying_spot_price")
    spot = spot_values[0]
    calls, puts = [], []
    for row in rows:
        try:
            ce, pe = _option_fields(row, "CE"), _option_fields(row, "PE")
            if ce["instrument_key"] and ce["delta"] is not None and ce["bid"] > 0 and ce["ask"] > 0:
                ce["lot_size"] = lot_sizes.get(ce["instrument_key"], 0); calls.append(ce)
            if pe["instrument_key"] and pe["delta"] is not None and pe["bid"] > 0 and pe["ask"] > 0:
                pe["lot_size"] = lot_sizes.get(pe["instrument_key"], 0); puts.append(pe)
        except (TypeError, ValueError):
            continue
    calls = [x for x in calls if x["strike"] > spot and x["lot_size"] > 0]
    puts = [x for x in puts if x["strike"] < spot and x["lot_size"] > 0]
    if not calls or not puts: raise TradeError("Insufficient liquid OTM CE/PE contracts with live Greeks and bid/ask")
    # Closest delta to target on each side, with minimum liquidity and usable quotes.
    sc = min(calls, key=lambda x: abs(x["delta"] - TARGET_DELTA))
    sp = min(puts, key=lambda x: abs(abs(x["delta"]) - TARGET_DELTA))
    if not (0.10 <= sc["delta"] <= 0.25 and 0.10 <= abs(sp["delta"]) <= 0.25):
        raise TradeError("No short strikes found inside the permitted 0.10–0.25 absolute delta band")
    if sc["volume"] <= 0 or sp["volume"] <= 0: raise TradeError("Selected short options have zero reported volume; no trade suggested")
    for opt in (sc, sp):
        if (opt["ask"]-opt["bid"])/max(opt["ask"], 0.01) > MAX_SPREAD_PCT:
            raise TradeError(f"Selected short strike {opt['strike']:.0f}{opt['type']} has a wide bid/ask spread")
    lc_candidates = [x for x in calls if x["strike"] >= sc["strike"] + WING_WIDTH]
    lp_candidates = [x for x in puts if x["strike"] <= sp["strike"] - WING_WIDTH]
    if not lc_candidates or not lp_candidates: raise TradeError("Could not find both protective wings at configured width")
    lc = min(lc_candidates, key=lambda x: x["strike"])
    lp = max(lp_candidates, key=lambda x: x["strike"])
    for opt in (lc, lp):
        if opt["volume"] <= 0 or (opt["ask"]-opt["bid"])/max(opt["ask"], 0.01) > MAX_SPREAD_PCT:
            raise TradeError(f"Protective wing {opt['strike']:.0f}{opt['type']} is illiquid or has a wide spread")
    lot = sc["lot_size"]
    if any(x["lot_size"] != lot for x in (sp, lc, lp)): raise TradeError("Option lot sizes do not match across selected legs")
    net_credit = sc["bid"] + sp["bid"] - lc["ask"] - lp["ask"]
    width = max(lc["strike"]-sc["strike"], sp["strike"]-lp["strike"])
    max_loss = max(0.0, width-net_credit) * lot * MAX_LOTS
    max_profit = max(0.0, net_credit) * lot * MAX_LOTS
    # Position-signed portfolio delta, in underlying units (option delta × quantity).
    net_delta = (-sc["delta"] + lc["delta"] - sp["delta"] + lp["delta"]) * lot * MAX_LOTS
    if net_credit <= 0: raise TradeError("Estimated condor credit is not positive after bid/ask; no trade suggested")
    if max_loss > MAX_RISK: raise TradeError(f"Estimated max loss {money(max_loss)} exceeds MAX_CONDOR_RISK_INR {money(MAX_RISK)}")
    if abs(net_delta) > MAX_ABS_NET_DELTA: raise TradeError(f"Estimated net delta {net_delta:.2f} exceeds configured absolute limit {MAX_ABS_NET_DELTA:.2f}")
    legs = [
        {**lp, "action":"BUY", "price":round(lp["ask"], 2), "role":"protective put wing"},
        {**lc, "action":"BUY", "price":round(lc["ask"], 2), "role":"protective call wing"},
        {**sp, "action":"SELL", "price":round(sp["bid"], 2), "role":"short put"},
        {**sc, "action":"SELL", "price":round(sc["bid"], 2), "role":"short call"},
    ]
    for leg in legs:
        leg["quantity"] = lot * MAX_LOTS
    return {"symbol":"NIFTY", "expiry":expiry, "spot":spot, "lot_size":lot, "lots":MAX_LOTS,
            "credit_points":net_credit, "max_profit":max_profit, "max_loss":max_loss,
            "net_delta":net_delta, "width":width, "legs":legs,
            "created_at":datetime.now(IST).isoformat(), "expires_at":(datetime.now(IST)+timedelta(seconds=CONFIRM_SECONDS)).isoformat()}

def format_candidate(c, preview_id):
    lines=[f"FINANDATA | NIFTY IRON CONDOR PREVIEW {preview_id}",
           f"Spot: {c['spot']:,.2f} | Expiry: {c['expiry']}",f"Size: {c['lots']} lot × {c['lot_size']} qty",
           "\nLEGS (LIMIT orders; wings submitted first):"]
    for x in c["legs"]:
        lines.append(f"{x['action']} {x['strike']:.0f}{x['type']} @ ₹{x['price']:.2f} — {x['role']}")
    lines += [f"\nIndicative net credit: {c['credit_points']:.2f} points",
              f"Indicative max profit: {money(c['max_profit'])}",f"Estimated max loss: {money(c['max_loss'])}",
              f"Estimated net delta: {c['net_delta']:.2f} (qty-adjusted)",
              f"Risk cap: {money(MAX_RISK)} | Preview valid {CONFIRM_SECONDS}s",
              "\nPrices are option-chain bid/ask snapshots, not guaranteed fills. Margin, charges, slippage and gap risk are not included.",
              "No order has been placed. To submit these exact four LIMIT orders, send:",f"/confirm {preview_id}"]
    return "\n".join(lines)

def make_order_payload(leg):
    return {"quantity":int(leg["quantity"]),"product":PRODUCT,"validity":"DAY",
            "price":float(leg["price"]),"tag":"FNDV5IC","instrument_token":leg["instrument_key"],
            "order_type":"LIMIT","transaction_type":leg["action"],"disclosed_quantity":0,
            "trigger_price":0,"is_amo":False,"slice":False}

def _order_id(result):
    if isinstance(result, dict):
        if result.get("order_id"): return result["order_id"]
        if result.get("order_ids"): return result["order_ids"][0]
        if isinstance(result.get("data"), dict):
            d=result["data"]
            return d.get("order_id") or ((d.get("order_ids") or [None])[0])
    if isinstance(result, list) and result and isinstance(result[0], dict): return result[0].get("order_id")
    return None

def _wait_filled(order_id, quantity, timeout=35):
    """Return true only when Upstox orderbook reports the full quantity complete."""
    deadline=time.time()+timeout
    while time.time() < deadline:
        try:
            for item in orders():
                if str(item.get("order_id")) == str(order_id):
                    status=str(item.get("status", "")).lower()
                    filled=int(item.get("filled_quantity", 0) or 0)
                    if status in ("rejected", "cancelled", "canceled"): return False
                    if status in ("complete", "completed") and filled >= int(quantity): return True
        except Exception as e:
            LOG.warning("Unable to verify fill for %s: %s", order_id, e)
        time.sleep(2)
    return False

def submit_condor(candidate):
    if MODE != "live" or not LIVE_ENABLED:
        raise TradeError("Live order placement is disabled. Set TRADING_MODE=live and LIVE_TRADING_ENABLED=true in Render")
    # The order list is arranged: protective put, protective call, short put, short call.
    # Each short leg is blocked unless its corresponding wing is confirmed fully filled.
    results=[]
    for idx, leg in enumerate(candidate["legs"]):
        try:
            result=api_order(make_order_payload(leg))
            oid=_order_id(result)
            item={"leg":leg,"result":result,"order_id":oid,"status":"submitted"}
            results.append(item)
            if idx < 2:
                if not oid or not _wait_filled(oid, leg["quantity"]):
                    item["status"]="not_filled_protective_wing"
                    item["warning"]="Protective wing not confirmed fully filled; remaining legs were blocked. Check/cancel the pending order manually."
                    break
        except Exception as e:
            results.append({"leg":leg,"status":"failed","error":str(e)})
            break
    return results


def cancel_order(order_id):
    if not ORDER_TOKEN: raise TradeError("UPSTOX_ORDER_ACCESS_TOKEN is not configured")
    r=upstox_transport.request("DELETE", ORDER_URL+"/v3/order/cancel",headers={"Authorization":f"Bearer {ORDER_TOKEN}","Accept":"application/json"},params={"order_id":order_id},timeout=20)
    r.raise_for_status(); return r.json()
