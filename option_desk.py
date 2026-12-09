"""Finandata live option-chain and Telegram manual-order desk.

Market data is read from the Upstox master account. Orders are never sent from
natural-language messages: a fresh preview and explicit confirmation are
required. Live execution is disabled unless every independent gate is enabled.
"""
from __future__ import annotations
import json, os, re, sqlite3, hashlib
from datetime import datetime, timedelta, date
from zoneinfo import ZoneInfo

import copy_trading

IST = ZoneInfo("Asia/Kolkata")
NIFTY_KEY = os.getenv("NIFTY_INSTRUMENT_KEY", "NSE_INDEX|Nifty 50")
BANKNIFTY_KEY = os.getenv("BANKNIFTY_INSTRUMENT_KEY", "NSE_INDEX|Nifty Bank")
GOLDM_SYMBOL = "GOLDM"
MAX_LOTS = max(1, int(os.getenv("MANUAL_TRADE_MAX_LOTS", "1")))
PREVIEW_SECONDS = max(30, int(os.getenv("MANUAL_TRADE_PREVIEW_SECONDS", "90")))
SPREAD_LIMIT = float(os.getenv("MANUAL_TRADE_MAX_SPREAD_PCT", "0.20"))
LIVE_ENABLED = os.getenv("MANUAL_TRADE_LIVE_ENABLED", "false").lower() == "true"
ALLOW_NAKED_SELLS = os.getenv("ALLOW_NAKED_OPTION_SELLS", "false").lower() == "true"
_GOLDM_CONTRACT_CACHE = {"day": None, "futures": None, "contracts": None}

class DeskError(RuntimeError):
    pass


def _db(path):
    c = sqlite3.connect(path, timeout=30)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA busy_timeout=30000")
    return c


def init_db(path):
    with _db(path) as c:
        c.execute("""CREATE TABLE IF NOT EXISTS option_desk_state(
            chat_id TEXT PRIMARY KEY, symbol TEXT NOT NULL, expiry TEXT NOT NULL,
            updated_at TEXT NOT NULL)""")
        c.execute("""CREATE TABLE IF NOT EXISTS option_trade_previews(
            preview_id TEXT PRIMARY KEY, chat_id TEXT NOT NULL, payload TEXT NOT NULL,
            status TEXT NOT NULL, created_at TEXT NOT NULL, expires_at TEXT NOT NULL,
            result TEXT)""")
        # Additive-only paper ledger. This does not alter or migrate existing tables.
        c.execute("""CREATE TABLE IF NOT EXISTS manual_paper_orders(
            paper_order_id TEXT PRIMARY KEY,
            preview_id TEXT NOT NULL,
            chat_id TEXT NOT NULL,
            account_key TEXT NOT NULL,
            broker TEXT NOT NULL,
            leg_index INTEGER NOT NULL,
            symbol TEXT NOT NULL,
            expiry TEXT NOT NULL,
            strike REAL NOT NULL,
            option_type TEXT NOT NULL,
            action TEXT NOT NULL,
            quantity INTEGER NOT NULL,
            limit_price REAL NOT NULL,
            status TEXT NOT NULL,
            created_at TEXT NOT NULL,
            payload TEXT NOT NULL,
            UNIQUE(preview_id, account_key, leg_index))""")


def _underlying(symbol):
    s = str(symbol or "NIFTY").upper().replace(" ", "")
    if s in ("NIFTY", "NIFTY50"):
        return "NIFTY", NIFTY_KEY
    if s in ("BANKNIFTY", "BANKNIFTY50", "BANKNIFTYINDEX"):
        return "BANKNIFTY", BANKNIFTY_KEY
    if s in ("GOLDM", "GOLDMINI", "GOLDMINI FUT"):
        return GOLDM_SYMBOL, "MCX_FO|GOLDM"
    raise DeskError("Supported underlyings are NIFTY, BANKNIFTY and GOLDM (MCX Gold Mini).")


def _up_get(path, params=None):
    token = copy_trading.MASTER_TOKEN
    if not token:
        raise DeskError("Master Upstox token is not configured.")
    return copy_trading._upstox_request("GET", path, token, params=params)


def _rows(data, keys):
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for key in keys:
            if isinstance(data.get(key), list):
                return data[key]
    return []


def _goldm_option_contracts():
    """Resolve live GOLDM futures and their option contracts from Upstox metadata.

    MCX is not supported by Upstox's v2 put/call option-chain endpoint, so the
    chain is assembled from option-contract metadata plus full market quotes.
    No instrument keys or lot sizes are hard-coded.
    """
    today=datetime.now(IST).date()
    if _GOLDM_CONTRACT_CACHE["day"] == today and _GOLDM_CONTRACT_CACHE["contracts"] is not None:
        return _GOLDM_CONTRACT_CACHE["futures"], _GOLDM_CONTRACT_CACHE["contracts"]
    search = _up_get("/v2/instruments/search", {
        "query": "GOLDM", "exchanges": "MCX", "segments": "FO",
        "instrument_types": "FUT", "records": 30, "page_number": 1,
    })
    futures = _rows(search, ("data", "instruments", "results"))
    futures = [x for x in futures if str(x.get("exchange") or "").upper() == "MCX"
               and str(x.get("instrument_type") or "").upper() == "FUT"
               and "GOLDM" in (str(x.get("underlying_symbol") or "") + " " +
                                str(x.get("trading_symbol") or "") + " " +
                                str(x.get("name") or "")).upper()]
    if not futures:
        raise DeskError("Upstox instrument search did not return a GOLDM MCX futures contract. Confirm MCX segment access and API permissions.")
    contracts=[]
    for future in futures:
        future_key = future.get("instrument_key")
        if not future_key:
            continue
        try:
            data = _up_get("/v2/option/contract", {"instrument_key": future_key})
            contracts.extend(_rows(data, ("contracts", "data", "option_contracts")))
        except Exception:
            continue
    by_key={str(x.get("instrument_key")):x for x in contracts if x.get("instrument_key")}
    contracts=list(by_key.values())
    contracts=[x for x in contracts if "GOLDM" in str(x.get("underlying_symbol") or x.get("name") or "GOLDM").upper()]
    if not contracts:
        raise DeskError("Upstox returned no GOLDM option contracts for the available MCX futures. Check MCX options activation and instrument permissions.")
    _GOLDM_CONTRACT_CACHE.update(day=today, futures=futures, contracts=contracts)
    return futures, contracts


def _quote_rows(instrument_keys):
    keys=list(dict.fromkeys(str(x) for x in instrument_keys if x))
    out={}
    for start in range(0, len(keys), 500):
        batch=keys[start:start+500]
        data=_up_get("/v2/market-quote/quotes", {"instrument_key": ",".join(batch)})
        root=data.get("data", data) if isinstance(data, dict) else {}
        if isinstance(root, dict):
            for key, value in root.items():
                if isinstance(value, dict):
                    key_text=str(key)
                    actual=str(value.get("instrument_key") or (key_text if "|" in key_text else value.get("instrument_token") or key))
                    out[actual]=value
    return out


def _goldm_chain(expiry, contracts):
    selected=[x for x in contracts if str(x.get("expiry") or x.get("expiry_date") or "")[:10] == expiry]
    if not selected:
        raise DeskError(f"No GOLDM option contracts found for expiry {expiry}.")
    future_keys=[x.get("underlying_key") for x in selected if x.get("underlying_key")]
    quote_map=_quote_rows([x.get("instrument_key") for x in selected] + future_keys)
    grouped={}
    for meta in selected:
        strike=float(meta.get("strike_price") or 0)
        side=str(meta.get("instrument_type") or "").upper()
        if strike <= 0 or side not in ("CE", "PE"):
            continue
        ik=str(meta.get("instrument_key") or "")
        q=quote_map.get(ik, {})
        depth=q.get("depth") or {}
        buys=depth.get("buy") or []
        sells=depth.get("sell") or []
        bid=float(q.get("bid_price") or (buys[0].get("price") if buys else 0) or 0)
        ask=float(q.get("ask_price") or (sells[0].get("price") if sells else 0) or 0)
        md={"ltp":float(q.get("last_price") or q.get("ltp") or 0),
            "bid_price":bid,"ask_price":ask,
            "bid_qty":float(q.get("bid_qty") or (buys[0].get("quantity") if buys else 0) or 0),
            "ask_qty":float(q.get("ask_qty") or (sells[0].get("quantity") if sells else 0) or 0),
            "volume":float(q.get("volume") or q.get("volume_traded") or 0),"oi":float(q.get("oi") or q.get("open_interest") or 0)}
        grouped.setdefault(strike,{"strike_price":strike})["call_options" if side=="CE" else "put_options"]={
            "instrument_key":ik,"market_data":md,"option_greeks":{},
        }
    rows=[]
    for strike,row in sorted(grouped.items()):
        row.setdefault("call_options",{"instrument_key":None,"market_data":{},"option_greeks":{}})
        row.setdefault("put_options",{"instrument_key":None,"market_data":{},"option_greeks":{}})
        underlying_key=next((x.get("underlying_key") for x in selected if abs(float(x.get("strike_price") or 0)-strike)<0.001 and x.get("underlying_key")), None)
        uq=quote_map.get(str(underlying_key),{}) if underlying_key else {}
        row["underlying_spot_price"]=float(uq.get("last_price") or uq.get("ltp") or 0) or None
        rows.append(row)
    if not rows:
        raise DeskError("No usable GOLDM option strikes were returned by Upstox.")
    return rows


def expiries(symbol="NIFTY"):
    sym, key = _underlying(symbol)
    if sym == GOLDM_SYMBOL:
        _futures, contracts = _goldm_option_contracts()
        dates=sorted({str(x.get("expiry") or x.get("expiry_date") or "")[:10]
                      for x in contracts if x.get("expiry") or x.get("expiry_date")})
        today=datetime.now(IST).date().isoformat()
        dates=[x for x in dates if x >= today]
        if not dates:
            raise DeskError("No future GOLDM MCX option expiries returned by Upstox.")
        return sym, key, dates, contracts
    contracts = []
    try:
        data = _up_get("/v2/option/contract", {"instrument_key": key})
        contracts.extend(_rows(data, ("contracts", "data", "option_contracts")))
    except Exception:
        # Compatibility fallback for API responses that require an expiry selector.
        for period in ("current_week", "next_week", "far_week", "current_month", "next_month", "far_month"):
            try:
                data = _up_get("/v2/option/contract", {"instrument_key": key, "expiry_date": period})
                contracts.extend(_rows(data, ("contracts", "data", "option_contracts")))
            except Exception:
                continue
    by_key = {}
    for row in contracts:
        k = row.get("instrument_key") or json.dumps(row, sort_keys=True)
        by_key[k] = row
    contracts = list(by_key.values())
    dates = sorted({str(x.get("expiry") or x.get("expiry_date") or "")[:10]
                    for x in contracts if x.get("expiry") or x.get("expiry_date")})
    today = datetime.now(IST).date().isoformat()
    dates = [x for x in dates if x >= today]
    if not dates:
        raise DeskError(f"No future {sym} option expiries returned by Upstox.")
    return sym, key, dates, contracts


def _contract_meta(contracts, expiry, strike, opt_type):
    matches = []
    for row in contracts:
        exp = str(row.get("expiry") or row.get("expiry_date") or "")[:10]
        typ = str(row.get("instrument_type") or row.get("option_type") or "").upper()
        try:
            st = float(row.get("strike_price", row.get("strike", 0)) or 0)
        except (TypeError, ValueError):
            continue
        if exp == expiry and typ == opt_type and abs(st - float(strike)) < 0.001:
            matches.append(row)
    if len(matches) != 1:
        raise DeskError(f"Upstox contract metadata matched {len(matches)} contracts for {expiry} {strike:g} {opt_type}; refusing to guess.")
    row = matches[0]
    lot = int(row.get("lot_size") or 0)
    ik = row.get("instrument_key")
    if not ik or lot <= 0:
        raise DeskError("Contract instrument key or lot size is missing.")
    return row


def _chain(symbol, expiry):
    sym, key, dates, contracts = expiries(symbol)
    if expiry not in dates:
        raise DeskError(f"Expiry {expiry} is not in the current Upstox expiry list. Use /expiries {sym}.")
    if sym == GOLDM_SYMBOL:
        return sym, key, contracts, _goldm_chain(expiry, contracts)
    data = _up_get("/v2/option/chain", {"instrument_key": key, "expiry_date": expiry})
    rows = _rows(data, ("option_chain", "data", "chain"))
    if not rows:
        raise DeskError("Upstox returned an empty option chain for this expiry.")
    return sym, key, contracts, rows


def _opt(row, side):
    raw = row.get("call_options" if side == "CE" else "put_options", {}) or {}
    md = raw.get("market_data", {}) or {}
    gr = raw.get("option_greeks", {}) or {}
    def num(k):
        try: return float(md.get(k) or 0)
        except (TypeError, ValueError): return 0.0
    def greek(k):
        try: return float(gr[k]) if gr.get(k) is not None else None
        except (TypeError, ValueError): return None
    return {"instrument_key": raw.get("instrument_key"), "ltp": num("ltp"),
            "bid": num("bid_price"), "ask": num("ask_price"),
            "bid_qty": num("bid_qty"), "ask_qty": num("ask_qty"),
            "volume": num("volume"), "oi": num("oi"),
            "delta": greek("delta"), "iv": greek("iv"),
            "theta": greek("theta"), "gamma": greek("gamma"),
            "vega": greek("vega"), "strike": float(row.get("strike_price") or 0),
            "type": side}


def _fmt_num(v, digits=2):
    return "—" if v is None else f"{v:,.{digits}f}"


def format_chain(symbol, expiry, rows):
    spots = [float(x.get("underlying_spot_price")) for x in rows if x.get("underlying_spot_price")]
    spot = spots[0] if spots else None
    lines = [f"FINANDATA LIVE OPTION CHAIN | {symbol}", f"Expiry: {expiry} | Spot: {_fmt_num(spot)}",
             "CE: Bid/Ask | LTP | OI | Δ | IV     STRIKE     PE: Bid/Ask | LTP | OI | Δ | IV"]
    for row in sorted(rows, key=lambda x: float(x.get("strike_price") or 0)):
        ce, pe = _opt(row, "CE"), _opt(row, "PE")
        strike = ce["strike"]
        c = f"{ce['bid']:.2f}/{ce['ask']:.2f} {ce['ltp']:.2f} {ce['oi']:.0f} {_fmt_num(ce['delta'],2)} {_fmt_num(ce['iv'],1)}"
        p = f"{pe['bid']:.2f}/{pe['ask']:.2f} {pe['ltp']:.2f} {pe['oi']:.0f} {_fmt_num(pe['delta'],2)} {_fmt_num(pe['iv'],1)}"
        lines.append(f"{c:>39} | {strike:>8.0f} | {p}")
    lines.append("\nQuotes are snapshots from Upstox at retrieval time, not guaranteed execution prices.")
    return "\n".join(lines)


def set_expiry(path, chat_id, symbol, expiry):
    sym, _, dates, _ = expiries(symbol)
    if expiry not in dates:
        raise DeskError(f"Invalid expiry. Available dates: {', '.join(dates)}")
    with _db(path) as c:
        c.execute("INSERT OR REPLACE INTO option_desk_state(chat_id,symbol,expiry,updated_at) VALUES(?,?,?,?)",
                  (str(chat_id), sym, expiry, datetime.now(IST).isoformat()))
    return sym, expiry


def selected_expiry(path, chat_id):
    with _db(path) as c:
        r = c.execute("SELECT symbol,expiry FROM option_desk_state WHERE chat_id=?", (str(chat_id),)).fetchone()
    return (r["symbol"], r["expiry"]) if r else (None, None)


def expiry_text(symbol="NIFTY"):
    sym, _, dates, _ = expiries(symbol)
    return f"{sym} available expiries (IST):\n" + "\n".join(f"{i+1}. {x}" for i, x in enumerate(dates)) + f"\n\nSelect one with: /chain {sym} YYYY-MM-DD"


def chain_text(path, chat_id, symbol, expiry):
    sym, expiry = set_expiry(path, chat_id, symbol, expiry)
    sym, _, _, rows = _chain(sym, expiry)
    return format_chain(sym, expiry, rows)


def _lot_and_meta(contracts, expiry, strike, opt_type):
    row = _contract_meta(contracts, expiry, strike, opt_type)
    return int(row["lot_size"]), row


def _delta_candidate(symbol, expiry, lots=1, delta_min=0.10, delta_max=0.25, allow_naked=False, leg_side=None):
    sym, _, contracts, rows = _chain(symbol, expiry)
    if lots < 1 or lots > MAX_LOTS:
        raise DeskError(f"Strategy size must be between 1 and configured MANUAL_TRADE_MAX_LOTS={MAX_LOTS} lots.")
    try:
        delta_min, delta_max = float(delta_min), float(delta_max)
    except (TypeError, ValueError):
        raise DeskError("Delta band must contain numeric absolute-delta limits.")
    if not (0 < delta_min < delta_max <= 1):
        raise DeskError("Delta band must satisfy 0 < minimum < maximum ≤ 1.")
    target_delta = (delta_min + delta_max) / 2
    spots = [float(x.get("underlying_spot_price")) for x in rows if x.get("underlying_spot_price")]
    if not spots: raise DeskError("Spot price missing from option chain.")
    spot = spots[0]
    calls, puts = [], []
    for row in rows:
        for side, dest in (("CE", calls), ("PE", puts)):
            opt = _opt(row, side)
            if not opt["instrument_key"] or opt["delta"] is None or opt["bid"] <= 0 or opt["ask"] <= 0:
                continue
            if opt["volume"] <= 0 or opt["oi"] <= 0: continue
            spread = (opt["ask"] - opt["bid"]) / max(opt["ask"], 0.01)
            if spread > SPREAD_LIMIT: continue
            try:
                lot, meta = _lot_and_meta(contracts, expiry, opt["strike"], side)
            except DeskError:
                continue
            opt["lot_size"] = lot; opt["meta"] = meta
            if side == "CE" and opt["strike"] > spot and delta_min <= abs(opt["delta"]) <= delta_max:
                dest.append(opt)
            if side == "PE" and opt["strike"] < spot and delta_min <= abs(opt["delta"]) <= delta_max:
                dest.append(opt)
    if not calls or not puts:
        raise DeskError(f"No sufficiently liquid OTM CE/PE pair found in {delta_min:.2f}–{delta_max:.2f} absolute delta band. No strategy suggested.")
    if leg_side:
        leg_side = str(leg_side).upper()
        if leg_side not in ("CE", "PE"):
            raise DeskError("Single-leg side must be CE or PE.")
        pool = calls if leg_side == "CE" else puts
        if not pool:
            raise DeskError(f"No sufficiently liquid OTM {leg_side} found in {delta_min:.2f}–{delta_max:.2f} absolute delta band. No strategy suggested.")
        selected = min(pool, key=lambda x: abs(abs(x["delta"]) - target_delta))
        lot = selected["lot_size"]
        credit = selected["bid"]
        if credit <= 0:
            raise DeskError("Estimated single-leg credit is not positive after bid/ask.")
        leg = {**selected, "action": "SELL", "price": round(selected["bid"], 2),
               "role": f"short {'call' if leg_side == 'CE' else 'put'}"}
        leg["quantity"] = lot * lots
        return {"symbol": sym, "expiry": expiry, "spot": spot, "lots": lots, "lot_size": lot,
                "strategy": f"SINGLE_LEG_SHORT_{leg_side}", "credit_points": credit,
                "max_profit": credit * lot * lots, "max_loss": None,
                "net_delta": -selected["delta"] * lot * lots,
                "delta_min": delta_min, "delta_max": delta_max, "legs": [leg]}
    ce = min(calls, key=lambda x: abs(abs(x["delta"]) - target_delta))
    pe = min(puts, key=lambda x: abs(abs(x["delta"]) - target_delta))
    if ce["lot_size"] != pe["lot_size"]: raise DeskError("Call and put lot sizes differ; strategy preview blocked.")
    lot=ce["lot_size"]
    if allow_naked:
        credit = ce["bid"] + pe["bid"]
        if credit <= 0: raise DeskError("Estimated naked strangle credit is not positive after bid/ask.")
        legs=[{**pe,"action":"SELL","price":round(pe["bid"],2),"role":"short put"},
              {**ce,"action":"SELL","price":round(ce["bid"],2),"role":"short call"}]
        for leg in legs: leg["quantity"]=lot*lots
        net_delta=(-ce["delta"]-pe["delta"])*lot*lots
        return {"symbol":sym,"expiry":expiry,"spot":spot,"lots":lots,"lot_size":lot,
                "strategy":"NAKED_SHORT_STRANGLE","credit_points":credit,
                "max_profit":credit*lot*lots,"max_loss":None,"net_delta":net_delta,
                "delta_min":delta_min,"delta_max":delta_max,"legs":legs}
    width = float(os.getenv("DELTA_CONDOR_WING_WIDTH", "100"))
    lc_pool = [x for x in rows if float(x.get("strike_price") or 0) >= ce["strike"] + width]
    lp_pool = [x for x in rows if float(x.get("strike_price") or 0) <= pe["strike"] - width]
    if not lc_pool or not lp_pool: raise DeskError("Protective wing strikes are not available in the returned chain.")
    def wing(pool, side):
        choices=[]
        for row in pool:
            opt=_opt(row,side)
            if not opt["instrument_key"] or opt["delta"] is None or opt["ask"]<=0 or opt["bid"]<=0 or opt["volume"]<=0 or opt["oi"]<=0:
                continue
            if (opt["ask"]-opt["bid"])/max(opt["ask"],0.01)>SPREAD_LIMIT: continue
            try:
                lot,meta=_lot_and_meta(contracts,expiry,opt["strike"],side)
            except DeskError: continue
            opt["lot_size"]=lot; opt["meta"]=meta; choices.append(opt)
        if not choices: raise DeskError(f"No liquid protective {side} wing with valid Greeks and quotes.")
        return min(choices,key=lambda x:x["strike"]) if side=="CE" else max(choices,key=lambda x:x["strike"])
    lc=wing(lc_pool,"CE"); lp=wing(lp_pool,"PE")
    if any(x["lot_size"]!=lot for x in (pe,lc,lp)): raise DeskError("Selected legs have inconsistent lot sizes.")
    credit=ce["bid"]+pe["bid"]-lc["ask"]-lp["ask"]
    max_width=max(lc["strike"]-ce["strike"],pe["strike"]-lp["strike"])
    max_profit=max(0,credit)*lot*lots
    max_loss=max(0,max_width-credit)*lot*lots
    net_delta=(-ce["delta"]+lc["delta"]-pe["delta"]+lp["delta"])*lot*lots
    if credit <= 0: raise DeskError("Estimated net credit is not positive after bid/ask; no condor preview created.")
    max_risk=float(os.getenv("MAX_CONDOR_RISK_INR","10000"))
    max_delta=float(os.getenv("MAX_ABS_CONDOR_DELTA","20"))
    if max_loss > max_risk: raise DeskError(f"Estimated per-account max loss ₹{max_loss:,.2f} exceeds MAX_CONDOR_RISK_INR ₹{max_risk:,.2f}.")
    if abs(net_delta) > max_delta: raise DeskError(f"Estimated position delta {net_delta:.2f} exceeds MAX_ABS_CONDOR_DELTA {max_delta:.2f}.")
    legs=[
        {**lp,"action":"BUY","price":round(lp["ask"],2),"role":"protective put wing"},
        {**lc,"action":"BUY","price":round(lc["ask"],2),"role":"protective call wing"},
        {**pe,"action":"SELL","price":round(pe["bid"],2),"role":"short put"},
        {**ce,"action":"SELL","price":round(ce["bid"],2),"role":"short call"},
    ]
    for leg in legs: leg["quantity"]=lot*lots
    return {"symbol":sym,"expiry":expiry,"spot":spot,"lots":lots,"lot_size":lot,
            "strategy":"IRON_CONDOR","credit_points":credit,"max_profit":max_profit,"max_loss":max_loss,
            "net_delta":net_delta,"delta_min":delta_min,"delta_max":delta_max,"legs":legs}


def delta_neutral_text(symbol, expiry, lots=1):
    c=_delta_candidate(symbol,expiry,lots)
    lines=[f"FINANDATA DELTA-NEUTRAL IRON CONDOR IDEA | {c['symbol']}",
           f"Expiry: {expiry} | Spot: {c['spot']:.2f}",
           f"Size: {lots} lot(s) × {c['lot_size']} units | Estimated net credit: {c['credit_points']:.2f} points",""]
    for leg in c["legs"]:
        lines.append(f"{leg['action']} {leg['strike']:.0f} {leg['type']} @ ₹{leg['price']:.2f} — {leg['role']} (Δ {leg['delta']:.3f})")
    lines += [f"\nIndicative max profit before charges: ₹{c['max_profit']:,.2f}",
              f"Estimated max loss before charges: ₹{c['max_loss']:,.2f}",
              f"Estimated position delta: {c['net_delta']:.2f} units",
              "Research candidate only. Check margin, event risk, existing positions, costs and live quotes."]
    return "\n".join(lines)


def create_delta_preview(path, chat_id, symbol, expiry, lots=1, targets=None):
    c=_delta_candidate(symbol,expiry,lots)
    target_keys=targets or ["MASTER","UPSTOX","UPSTOX2","ZERODHA"]
    allowed={"MASTER","UPSTOX","UPSTOX2","ZERODHA"}
    if not target_keys or any(x not in allowed for x in target_keys) or len(set(target_keys))!=len(target_keys):
        raise DeskError("Invalid account targets.")
    payload={"strategy":"IRON_CONDOR","symbol":c["symbol"],"expiry":expiry,
             "lots":lots,"lot_size":c["lot_size"],"quantity":c["lot_size"]*lots,
             "targets":target_keys,"legs":c["legs"],
             "product_upstox":os.getenv("MANUAL_UPSTOX_PRODUCT",copy_trading.PRODUCT_UPSTOX_DEFAULT),
             "product_zerodha":os.getenv("MANUAL_ZERODHA_PRODUCT",copy_trading.PRODUCT_KITE_DEFAULT),
             "max_profit":c["max_profit"],"max_loss":c["max_loss"],"net_delta":c["net_delta"]}
    pid=hashlib.sha256((str(chat_id)+datetime.now(IST).isoformat()+json.dumps(payload,sort_keys=True)).encode()).hexdigest()[:8].upper()
    created=datetime.now(IST); expires=created+timedelta(seconds=PREVIEW_SECONDS)
    with _db(path) as db:
        db.execute("INSERT INTO option_trade_previews(preview_id,chat_id,payload,status,created_at,expires_at) VALUES(?,?,?,?,?,?)",
                   (pid,str(chat_id),json.dumps(payload),"PREVIEW",created.isoformat(),expires.isoformat()))
    lines=[f"FINANDATA DELTA-NEUTRAL MULTI-ACCOUNT PREVIEW {pid}",
           f"{c['symbol']} | Expiry {expiry} | Spot {c['spot']:.2f} | {lots} lot(s) × {c['lot_size']} units per account",
           f"Targets: {', '.join(target_keys)}","Protective wings are ordered before short legs:"]
    for leg in c["legs"]:
        lines.append(f"{leg['action']} {leg['strike']:.0f} {leg['type']} × {leg['quantity']} @ ₹{leg['price']:.2f} — {leg['role']}")
    lines += [f"Indicative max profit: ₹{c['max_profit']:,.2f} | Estimated max loss: ₹{c['max_loss']:,.2f}",
              f"Estimated net delta: {c['net_delta']:.2f} units",f"Expires {expires.strftime('%H:%M:%S')} IST",
              f"No orders placed. Confirm with /tradeconfirm {pid}. Live gates and broker routing checks apply."]
    return "\n".join(lines)

def parse_instruction(text, symbol_default="NIFTY"):
    s = str(text or "").strip().upper()
    # Examples: SELL NIFTY 25400 PE 2 LOTS; SELL 25400 PE 2 LOTS
    m = re.fullmatch(r"\s*(BUY|SELL)\s+(?:(NIFTY|BANK\s*NIFTY|GOLDM|GOLD\s*MINI)\s+)?(\d{4,6})\s+(CE|PE)\s+(\d+)\s+LOTS?\s*", s)
    if not m:
        raise DeskError("Trade format: SELL NIFTY 25400 PE 1 LOT (or BUY ...). Select expiry first with /chain.")
    side, sym, strike, opt_type, lots = m.groups()
    sym = (sym or symbol_default).replace(" ", "")
    sym, _ = _underlying(sym)
    return {"transaction_type": side, "symbol": sym, "strike": float(strike), "option_type": opt_type, "lots": int(lots)}


def create_preview(path, chat_id, instruction, targets=None, execution_mode="live", limit_price=None, order_type="LIMIT"):
    parsed = parse_instruction(instruction)
    sym, expiry = selected_expiry(path, chat_id)
    if not expiry or sym != parsed["symbol"]:
        raise DeskError(f"Select {parsed['symbol']} expiry first using /expiries {parsed['symbol']} then /chain {parsed['symbol']} YYYY-MM-DD.")
    if parsed["lots"] > MAX_LOTS:
        raise DeskError(f"Requested {parsed['lots']} lots exceeds MANUAL_TRADE_MAX_LOTS={MAX_LOTS}. No preview created. Review risk limits before increasing this setting.")
    sym, _, contracts, rows = _chain(sym, expiry)
    matches = [r for r in rows if abs(float(r.get("strike_price") or 0)-parsed["strike"])<0.001]
    if len(matches) != 1: raise DeskError("Requested strike is not uniquely present in the selected expiry chain.")
    opt = _opt(matches[0], parsed["option_type"])
    lot, meta = _lot_and_meta(contracts, expiry, parsed["strike"], parsed["option_type"])
    if not opt["instrument_key"] or opt["bid"] <= 0 or opt["ask"] <= 0:
        raise DeskError("Live bid/ask or instrument key missing; order preview blocked.")
    spread = (opt["ask"]-opt["bid"])/max(opt["ask"],0.01)
    if spread > SPREAD_LIMIT: raise DeskError(f"Bid/ask spread {spread:.1%} exceeds MANUAL_TRADE_MAX_SPREAD_PCT={SPREAD_LIMIT:.0%}.")
    qty = lot * parsed["lots"]
    quote_reference_price = float(opt["bid"] if parsed["transaction_type"] == "SELL" else opt["ask"])
    requested_order_type = str(order_type or "LIMIT").strip().upper()
    if requested_order_type not in ("LIMIT", "MARKET"):
        raise DeskError("Order type must be LIMIT or MARKET.")
    price = quote_reference_price
    if requested_order_type == "LIMIT":
        if limit_price is not None:
            try:
                manual_price = float(limit_price)
            except (TypeError, ValueError):
                raise DeskError("Enter a valid positive limit price.")
            if not 0 < manual_price < 1_000_000:
                raise DeskError("Limit price must be greater than zero.")
            # Preserve the user's exact limit price. The broker/exchange remains
            # authoritative for contract tick validation at order placement.
            price = round(manual_price, 2)
    else:
        # Market orders carry no user-entered limit price; broker API receives 0.
        price = 0.0
    mode = str(execution_mode or "live").strip().lower()
    if mode not in ("paper", "live"):
        raise DeskError("Execution mode must be paper or live.")
    if parsed["transaction_type"] == "SELL" and mode == "live" and not ALLOW_NAKED_SELLS:
        raise DeskError("Single-leg live option selling is blocked by default. Use a defined-risk strategy or review the required risk and margin controls.")
    target_keys = targets or ["MASTER", "UPSTOX", "UPSTOX2", "ZERODHA"]
    allowed = {"MASTER", "UPSTOX", "UPSTOX2", "ZERODHA"}
    if not target_keys or any(x not in allowed for x in target_keys) or len(set(target_keys)) != len(target_keys):
        raise DeskError("Invalid account targets.")
    payload = {**parsed, "expiry": expiry, "instrument_key": opt["instrument_key"],
               "tradingsymbol": meta.get("trading_symbol") or meta.get("tradingsymbol"),
               "exchange": "MCX" if sym == GOLDM_SYMBOL else "NSE",
               "segment": "MCX_FO" if sym == GOLDM_SYMBOL else "NSE_FO",
               "lot_size": lot, "quantity": qty, "upstox_quantity": parsed["lots"] if sym == GOLDM_SYMBOL else qty,
               "tick_size": float(meta.get("tick_size") or 0.05),
               "limit_price": round(price,2),
               "order_type": requested_order_type,
               "quote_reference_price": round(quote_reference_price,2),
               "bid": opt["bid"], "ask": opt["ask"], "ltp": opt["ltp"],
               "delta": opt["delta"], "iv": opt["iv"], "targets": target_keys,
               "execution_mode": mode,
               "product_upstox": os.getenv("MANUAL_UPSTOX_MCX_PRODUCT", "I") if sym == GOLDM_SYMBOL else os.getenv("MANUAL_UPSTOX_PRODUCT", copy_trading.PRODUCT_UPSTOX_DEFAULT),
               "product_zerodha": os.getenv("MANUAL_ZERODHA_MCX_PRODUCT", "NRML") if sym == GOLDM_SYMBOL else os.getenv("MANUAL_ZERODHA_PRODUCT", copy_trading.PRODUCT_KITE_DEFAULT)}
    pid = hashlib.sha256((str(chat_id)+datetime.now(IST).isoformat()+json.dumps(payload,sort_keys=True)).encode()).hexdigest()[:8].upper()
    created = datetime.now(IST); expires = created + timedelta(seconds=PREVIEW_SECONDS)
    with _db(path) as c:
        c.execute("INSERT INTO option_trade_previews(preview_id,chat_id,payload,status,created_at,expires_at) VALUES(?,?,?,?,?,?)",
                  (pid,str(chat_id),json.dumps(payload),"PREVIEW",created.isoformat(),expires.isoformat()))
    price_line = (f"Proposed LIMIT price: ₹{price:.2f}\n" if requested_order_type == "LIMIT"
                  else "Order type: MARKET (broker executes at available market price)\n")
    return (
        f"FINANDATA ORDER PREVIEW {pid}\n{parsed['transaction_type']} {sym} {parsed['strike']:.0f} {parsed['option_type']} | Expiry {expiry}\n"
        f"Requested size: {parsed['lots']} lots × {lot} = {qty} units per account\n"
        f"Snapshot: bid ₹{opt['bid']:.2f} | ask ₹{opt['ask']:.2f} | LTP ₹{opt['ltp']:.2f} | Δ {_fmt_num(opt['delta'],3)} | IV {_fmt_num(opt['iv'],1)}\n"
        + price_line
        + f"Execution mode: {mode.upper()} {'(simulation only; no broker API calls)' if mode == 'paper' else '(real broker submission; all live gates apply)'}\n"
        + f"Targets: {', '.join(target_keys)}\n"
        + f"Accounts configured: MASTER={'yes' if copy_trading.MASTER_TOKEN else 'no'}, UPSTOX={'yes' if copy_trading.UPSTOX_FOLLOWER_TOKEN else 'no'}, UPSTOX2={'yes' if copy_trading.UPSTOX_FOLLOWER2_TOKEN else 'no'}, ZERODHA={'yes' if copy_trading.KITE_API_KEY and copy_trading.KITE_ACCESS_TOKEN else 'no'}\n"
        + f"Preview expires: {expires.strftime('%H:%M:%S')} IST\n\n"
        + ("No broker order has been placed. Confirm this paper simulation in the web terminal." if mode == "paper" else f"No order has been placed. Confirm in the web terminal or with /tradeconfirm {pid}. Live-trading, risk and broker routing checks apply.")
    )


_ZERODHA_MCX_CACHE = {"day": None, "rows": None}
def _zerodha_mcx_instruments():
    today=datetime.now(IST).date()
    if _ZERODHA_MCX_CACHE["day"] == today and _ZERODHA_MCX_CACHE["rows"] is not None:
        return _ZERODHA_MCX_CACHE["rows"]
    if not copy_trading.KITE_API_KEY or not copy_trading.KITE_ACCESS_TOKEN:
        raise DeskError("Zerodha API credentials are missing; cannot resolve the MCX contract.")
    r=copy_trading.upstox_transport.request(
        "GET", copy_trading.KITE_API + "/instruments/MCX",
        headers={"X-Kite-Version":"3", "Authorization":f"token {copy_trading.KITE_API_KEY}:{copy_trading.KITE_ACCESS_TOKEN}"},
        timeout=30)
    r.raise_for_status()
    rows=list(copy_trading.csv.DictReader(copy_trading.io.StringIO(r.text)))
    _ZERODHA_MCX_CACHE.update(day=today, rows=rows)
    return rows


def _zerodha_contract(symbol, expiry, strike, opt_type):
    matches = []
    instrument_rows = _zerodha_mcx_instruments() if symbol == GOLDM_SYMBOL else copy_trading._zerodha_nfo_instruments()
    for row in instrument_rows:
        try:
            row_name=re.sub(r"[^A-Z0-9]", "", str(row.get("name") or "").upper())
            row_symbol=re.sub(r"[^A-Z0-9]", "", str(row.get("tradingsymbol") or "").upper())
            if symbol == GOLDM_SYMBOL:
                if row_name not in ("GOLDM", "GOLDMINI") and not row_symbol.startswith("GOLDM"):
                    continue
            elif row_name != symbol.upper():
                continue
            if row.get("instrument_type","").upper() != opt_type: continue
            if abs(float(row.get("strike") or 0)-strike) > 0.001: continue
            if row.get("expiry") != expiry: continue
            matches.append(row)
        except (TypeError, ValueError):
            continue
    if len(matches) != 1:
        raise DeskError(f"Zerodha contract lookup returned {len(matches)} matches for {expiry} {strike:g} {opt_type}; refusing to guess.")
    return matches[0]


def _account_tokens():
    return {"MASTER": copy_trading.MASTER_TOKEN,
            "UPSTOX": copy_trading.UPSTOX_FOLLOWER_TOKEN,
            "UPSTOX2": copy_trading.UPSTOX_FOLLOWER2_TOKEN}


def _place_upstox(account, payload, leg, tag):
    token = _account_tokens().get(account)
    if not token: raise DeskError(f"{account} Upstox token is not configured.")
    broker_order_type = str(payload.get("order_type") or "LIMIT").upper()
    order = {"quantity": int(payload.get("upstox_quantity", leg["quantity"])) if payload.get("exchange")=="MCX" else int(leg["quantity"]), "product": payload["product_upstox"],
             "validity":"DAY", "price":float(leg.get("price", payload.get("limit_price", 0))) if broker_order_type == "LIMIT" else 0,
             "tag":tag, "instrument_token":leg["instrument_key"], "order_type":broker_order_type,
             "transaction_type":leg["action"], "disclosed_quantity":0,
             "trigger_price":0, "is_amo":False, "slice":True}
    result = copy_trading._upstox_request("POST", "/v3/order/place", token, data=order, order=True, broker_label=account)
    return str(result.get("order_id") or (result.get("order_ids") or [""])[0]), result


def _place_zerodha(payload, leg, tag):
    if os.getenv("ZERODHA_STATIC_IP_CONFIRMED", "false").lower() != "true":
        raise DeskError("ZERODHA_STATIC_IP_CONFIRMED is not true; Zerodha live order routing is blocked.")
    if os.getenv("UPSTOX_SSH_TUNNEL_ENABLED", "false").lower() != "true":
        raise DeskError("Upstox/Lightsail SSH SOCKS tunnel is not enabled; Zerodha static-IP routing is not verified.")
    if not copy_trading.KITE_API_KEY or not copy_trading.KITE_ACCESS_TOKEN:
        raise DeskError("Zerodha API key/access token is not configured.")
    contract = _zerodha_contract(payload["symbol"], payload["expiry"], leg["strike"], leg["type"])
    qty = int(leg["quantity"])
    kite_lot = int(float(contract.get("lot_size") or 0))
    if kite_lot <= 0 or qty % kite_lot:
        raise DeskError("Zerodha lot-size metadata is missing or differs from Upstox; refusing to submit.")
    product = payload["product_zerodha"]
    if product not in ("MIS", "NRML"):
        raise DeskError("Zerodha product must be MIS or NRML.")
    if payload.get("exchange") == "MCX" and product != "NRML":
        raise DeskError("Zerodha blocks MIS for GOLDM commodity options. Use NRML; the broker may apply contract-specific restrictions near expiry.")
    broker_order_type = str(payload.get("order_type") or "LIMIT").upper()
    data = {"exchange":"MCX" if payload.get("exchange")=="MCX" else "NFO", "tradingsymbol":contract["tradingsymbol"],
            "transaction_type":leg["action"], "quantity":qty,
            "product":product, "order_type":broker_order_type, "validity":"DAY",
            "price":float(leg.get("price", payload.get("limit_price", 0))) if broker_order_type == "LIMIT" else 0,
            "tag":tag[:20]}
    result = copy_trading._kite_request("POST", "/orders/regular", data)
    return str(result.get("order_id") or ""), result


def _validate_fresh_quotes(payload, selected_legs=None):
    sym, _, _, rows = _chain(payload["symbol"], payload["expiry"])
    max_drift = float(os.getenv("MANUAL_TRADE_MAX_PRICE_DRIFT_PCT", "0.03"))
    legs = selected_legs if selected_legs is not None else (payload.get("legs") or [{"strike":payload["strike"],"type":payload["option_type"],
                                    "action":payload["transaction_type"],"price":payload["limit_price"]}])
    for leg in legs:
        match = [r for r in rows if abs(float(r.get("strike_price") or 0)-float(leg["strike"]))<0.001]
        if len(match) != 1: raise DeskError("Contract disappeared from fresh option chain; request a new preview.")
        quote = _opt(match[0], leg["type"])
        live_px = quote["bid"] if leg["action"] == "SELL" else quote["ask"]
        if live_px <= 0: raise DeskError("Fresh executable bid/ask is unavailable; request a new preview.")
        old_px = float(leg.get("quote_reference_price", payload.get("quote_reference_price", leg["price"])))
        drift = abs(live_px-old_px)/max(old_px,0.01)
        if drift > max_drift:
            raise DeskError(f"{leg['strike']:.0f}{leg['type']} quote moved {drift:.1%} since preview (limit {max_drift:.1%}); request a fresh preview.")


def _market_session_guard(payload):
    # Preserve the existing user-requested NSE app behaviour. Only add the MCX
    # session boundary needed for GOLDM; broker/exchange checks remain final.
    if payload.get("exchange") != "MCX":
        return
    now=datetime.now(IST)
    if now.weekday() >= 5:
        raise DeskError("MCX is closed on Saturday and Sunday. No GOLDM order submitted.")
    start=now.replace(hour=9,minute=0,second=0,microsecond=0)
    end=now.replace(hour=23,minute=30,second=0,microsecond=0)
    if not start <= now <= end:
        raise DeskError("GOLDM MCX orders are allowed by Finandata only Monday-Friday, 09:00-23:30 IST. Exchange holidays and broker restrictions still apply.")


def confirm_paper(path, chat_id, preview_id, kill_switch=False):
    """Accept a paper order into the local ledger; never call broker APIs."""
    if kill_switch:
        raise DeskError("Trading/risk kill switch is ON. No paper or live orders submitted.")
    now = datetime.now(IST)
    with _db(path) as c:
        row = c.execute(
            "SELECT * FROM option_trade_previews WHERE preview_id=? AND chat_id=?",
            (preview_id, str(chat_id)),
        ).fetchone()
        if not row:
            raise DeskError("Preview not found for this web terminal session.")
        if row["status"] != "PREVIEW":
            raise DeskError(f"Preview status is {row['status']}; duplicate submission blocked.")
        if datetime.fromisoformat(row["expires_at"]) < now:
            raise DeskError("Preview expired. Request a fresh quote and preview.")
        payload = json.loads(row["payload"])
        if payload.get("execution_mode") != "paper":
            raise DeskError("This preview is not a paper order. Create a new paper preview.")
        changed = c.execute(
            "UPDATE option_trade_previews SET status='EXECUTING' WHERE preview_id=? AND status='PREVIEW'",
            (preview_id,),
        ).rowcount
        if changed != 1:
            raise DeskError("Preview is already being processed; duplicate submission blocked.")

    try:
        # Require a fresh quote snapshot, but do not require broker order credentials
        # and do not submit anything to a broker.
        _validate_fresh_quotes(payload)
    except Exception as exc:
        with _db(path) as c:
            c.execute(
                "UPDATE option_trade_previews SET status='STALE',result=? WHERE preview_id=?",
                (json.dumps({"reason": str(exc)}), preview_id),
            )
        raise DeskError(f"Paper preview is stale; no paper order recorded. {exc}")

    if payload.get("legs"):
        legs = payload["legs"]
    else:
        legs = [{
            "strike": payload["strike"], "type": payload["option_type"],
            "action": payload["transaction_type"], "quantity": payload["quantity"],
            "price": payload["limit_price"],
        }]
    targets = payload.get("targets") or []
    allowed = {"MASTER", "UPSTOX", "UPSTOX2", "ZERODHA"}
    if not targets or any(x not in allowed for x in targets) or len(set(targets)) != len(targets):
        with _db(path) as c:
            c.execute("UPDATE option_trade_previews SET status='REJECTED',result=? WHERE preview_id=?",
                      (json.dumps({"reason": "Invalid explicit account selection"}), preview_id))
        raise DeskError("Select at least one valid account. No paper order recorded.")

    broker_for = {"MASTER": "Upstox", "UPSTOX": "Upstox", "UPSTOX2": "Upstox", "ZERODHA": "Zerodha"}
    created = datetime.now(IST).isoformat()
    recorded = []
    with _db(path) as c:
        for account in targets:
            for index, leg in enumerate(legs, start=1):
                paper_id = f"PAPER-{preview_id}-{account}-{index}"
                order_doc = {
                    "paper_order_id": paper_id, "preview_id": preview_id,
                    "account_key": account, "broker": broker_for[account],
                    "leg_index": index, "symbol": payload["symbol"],
                    "expiry": payload["expiry"], "strike": float(leg["strike"]),
                    "option_type": leg["type"], "action": leg["action"],
                    "quantity": int(leg["quantity"]), "limit_price": float(leg.get("price", payload.get("limit_price", 0))),
                    "status": "PAPER_ACCEPTED", "created_at": created,
                }
                c.execute("""INSERT INTO manual_paper_orders(
                    paper_order_id,preview_id,chat_id,account_key,broker,leg_index,
                    symbol,expiry,strike,option_type,action,quantity,limit_price,
                    status,created_at,payload)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (paper_id, preview_id, str(chat_id), account, broker_for[account], index,
                     payload["symbol"], payload["expiry"], float(leg["strike"]), leg["type"],
                     leg["action"], int(leg["quantity"]), float(leg.get("price", payload.get("limit_price", 0))),
                     "PAPER_ACCEPTED", created, json.dumps(order_doc)))
                recorded.append(order_doc)
        result_doc = {"mode": "PAPER", "broker_api_called": False,
                      "status": "PAPER_ACCEPTED", "orders": recorded}
        c.execute("UPDATE option_trade_previews SET status='PAPER_ACCEPTED',result=? WHERE preview_id=?",
                  (json.dumps(result_doc), preview_id))

    lines = [f"FINANDATA PAPER ORDER ACCEPTED | {preview_id}",
             "Simulation ledger only. No Upstox or Zerodha order API was called.",
             "PAPER_ACCEPTED is not a fill and does not represent a real broker order."]
    for item in recorded:
        lines.append(f"{item['account_key']} | {item['action']} {item['symbol']} {item['strike']:.0f} {item['option_type']} | {item['quantity']} units @ ₹{item['limit_price']:.2f} | {item['paper_order_id']}")
    return "\n".join(lines)


def confirm_web(path, chat_id, preview_id, kill_switch=False):
    """Dispatch a web preview by its persisted mode; never trust the browser mode alone."""
    with _db(path) as c:
        row = c.execute("SELECT payload FROM option_trade_previews WHERE preview_id=? AND chat_id=?",
                        (preview_id, str(chat_id))).fetchone()
    if not row:
        raise DeskError("Preview not found for this web terminal session.")
    payload = json.loads(row["payload"])
    if payload.get("execution_mode") == "paper":
        return confirm_paper(path, chat_id, preview_id, kill_switch=kill_switch)
    return confirm(path, chat_id, preview_id, kill_switch=kill_switch, web_authorized=True)


def confirm(path, chat_id, preview_id, kill_switch=False, web_authorized=False):
    if kill_switch: raise DeskError("Trading kill switch is ON. No orders submitted.")
    if not LIVE_ENABLED or os.getenv("TRADING_MODE", "paper").lower() != "live" or os.getenv("LIVE_TRADING_ENABLED", "false").lower() != "true":
        raise DeskError("Live order gates are OFF. Require MANUAL_TRADE_LIVE_ENABLED=true, TRADING_MODE=live and LIVE_TRADING_ENABLED=true.")
    if os.getenv("UPSTOX_SSH_TUNNEL_ENABLED", "false").lower() != "true":
        raise DeskError("Lightsail SSH tunnel is not enabled. Live multi-account execution is blocked to prevent an unverified outbound IP.")
    if not web_authorized and not os.getenv("TELEGRAM_ALLOWED_CHAT_IDS", "").strip():
        raise DeskError("Explicit TELEGRAM_ALLOWED_CHAT_IDS allow-list is required for live order execution.")
    n = datetime.now(IST)
    with _db(path) as c:
        row = c.execute("SELECT * FROM option_trade_previews WHERE preview_id=? AND chat_id=?", (preview_id,str(chat_id))).fetchone()
        if not row: raise DeskError("Preview not found for this Telegram chat.")
        if row["status"] != "PREVIEW": raise DeskError(f"Preview status is {row['status']}; duplicate submission blocked.")
        if datetime.fromisoformat(row["expires_at"]) < n: raise DeskError("Preview expired. Request a fresh quote and preview.")
        payload = json.loads(row["payload"])
        _market_session_guard(payload)
        # Atomic claim: prevent duplicate Telegram updates from submitting twice.
        changed = c.execute("UPDATE option_trade_previews SET status='EXECUTING' WHERE preview_id=? AND status='PREVIEW'", (preview_id,)).rowcount
        if changed != 1: raise DeskError("Preview is already being processed; duplicate submission blocked.")
    try:
        _validate_fresh_quotes(payload)
    except Exception as exc:
        with _db(path) as c:
            c.execute("UPDATE option_trade_previews SET status='STALE',result=? WHERE preview_id=?",
                      (json.dumps({"reason":str(exc)}),preview_id))
        raise
    results=[]; errors=[]
    if payload.get("strategy") == "IRON_CONDOR":
        # Stage 1: submit only protective long wings. Short legs are not sent
        # until the user runs /tradecontinue and every wing is confirmed filled.
        legs=payload["legs"][:2]
    elif payload.get("legs"):
        legs=payload["legs"]
    else:
        legs=[{"instrument_key":payload["instrument_key"],"strike":payload["strike"],
               "type":payload["option_type"],"action":payload["transaction_type"],
               "quantity":payload["quantity"],"price":payload["limit_price"]}]
    for account in payload["targets"]:
        account_results=[]; failed=False
        for index, leg in enumerate(legs, start=1):
            tag=("FND"+hashlib.sha256((preview_id+account+str(index)).encode()).hexdigest()[:12]).upper()
            try:
                if account == "ZERODHA": oid, raw = _place_zerodha(payload, leg, tag)
                else: oid, raw = _place_upstox(account, payload, leg, tag)
                account_results.append({"leg":index,"side":leg["action"],"strike":leg["strike"],"type":leg["type"],"status":"SUBMITTED","order_id":oid})
            except Exception as exc:
                account_results.append({"leg":index,"side":leg["action"],"strike":leg["strike"],"type":leg["type"],"status":"FAILED_OR_UNKNOWN","error":str(exc)})
                failed=True
                break
        results.append({"account":account,"status":"PARTIAL_OR_UNKNOWN" if failed else "SUBMITTED","legs":account_results})
        if failed: errors.append(account)
    staged = payload.get("strategy") == "IRON_CONDOR"
    status = ("WINGS_SUBMITTED" if staged and not errors else "PARTIAL_OR_UNKNOWN" if errors else "SUBMITTED")
    result_doc={"accounts":results,"wings_submitted_at":datetime.now(IST).isoformat() if staged else None}
    with _db(path) as c:
        c.execute("UPDATE option_trade_previews SET status=?,result=? WHERE preview_id=?",
                  (status,json.dumps(result_doc,default=str),preview_id))
    lines=[f"FINANDATA MULTI-ACCOUNT ORDER RESULT | {preview_id}"]
    for x in results:
        lines.append(f"{x['account']}: {x['status']}")
        for leg_result in x.get("legs", []):
            lines.append(f"  Leg {leg_result['leg']}: {leg_result['side']} {leg_result['strike']:.0f}{leg_result['type']} | {leg_result['status']} | {leg_result.get('order_id', leg_result.get('error','—'))}")
    if staged and not errors:
        lines.append(f"Protective wings submitted. Check that BOTH wings are FILLED in all four accounts, then run /tradecontinue {preview_id}. Short legs have NOT been sent.")
    else:
        lines.append("Submitted is not the same as filled. Check each broker order book. FAILED_OR_UNKNOWN must be reconciled before any retry; do not resubmit blindly.")
    return "\n".join(lines)



def _account_order_book(account):
    if account == "ZERODHA":
        data = copy_trading._kite_request("GET", "/orders")
        return data if isinstance(data, list) else data.get("orders", [])
    token = _account_tokens().get(account)
    if not token: raise DeskError(f"{account} Upstox token is not configured.")
    data = copy_trading._upstox_request("GET", "/v2/order/retrieve-all", token, order=False)
    return data if isinstance(data, list) else data.get("orders", data.get("data", []))


def continue_delta_trade(path, chat_id, preview_id, kill_switch=False, web_authorized=False):
    if kill_switch: raise DeskError("Trading/risk kill switch is ON. No short legs submitted.")
    if not LIVE_ENABLED or os.getenv("TRADING_MODE", "paper").lower() != "live" or os.getenv("LIVE_TRADING_ENABLED", "false").lower() != "true":
        raise DeskError("Live order gates are OFF. No short legs submitted.")
    if os.getenv("UPSTOX_SSH_TUNNEL_ENABLED", "false").lower() != "true":
        raise DeskError("Lightsail tunnel is not enabled. No short legs submitted.")
    with _db(path) as c:
        row=c.execute("SELECT * FROM option_trade_previews WHERE preview_id=? AND chat_id=?",(preview_id,str(chat_id))).fetchone()
        if not row: raise DeskError("Preview not found for this Telegram chat.")
        if row["status"] != "WINGS_SUBMITTED": raise DeskError(f"Preview status is {row['status']}; /tradecontinue is only valid after successful wing submission.")
        payload=json.loads(row["payload"]); result_doc=json.loads(row["result"] or "{}")
    _market_session_guard(payload)
    wing_time=datetime.fromisoformat(result_doc.get("wings_submitted_at") or row["created_at"])
    if datetime.now(IST)-wing_time > timedelta(minutes=10):
        raise DeskError("Protective-wing submission is older than 10 minutes. Reconcile/cancel manually; no short legs sent.")
    if not web_authorized and not os.getenv("TELEGRAM_ALLOWED_CHAT_IDS","").strip():
        raise DeskError("Explicit TELEGRAM_ALLOWED_CHAT_IDS allow-list is required.")
    # Verify every protective wing has fully filled before any short option is sent.
    not_filled=[]
    account_results={x["account"]:x for x in result_doc.get("accounts",[])}
    for account in payload["targets"]:
        account_result=account_results.get(account) or {}
        submitted=account_result.get("legs",[])
        if len(submitted)!=2 or any(x.get("status")!="SUBMITTED" or not x.get("order_id") for x in submitted):
            not_filled.append(f"{account}: missing/uncertain protective wing order IDs")
            continue
        try:
            book=_account_order_book(account)
            by_id={str(x.get("order_id") or x.get("order_id")):x for x in book if isinstance(x,dict)}
            for item in submitted:
                order=by_id.get(str(item["order_id"]))
                if not order:
                    not_filled.append(f"{account}: order {item['order_id']} not found in broker order book")
                    continue
                st=str(order.get("status") or "").upper()
                filled=int(order.get("filled_quantity") or order.get("filled",0) or 0)
                qty=int(order.get("quantity") or order.get("quantity",0) or 0)
                if st not in ("COMPLETE","COMPLETED","FILLED") and not (qty>0 and filled>=qty):
                    not_filled.append(f"{account}: wing order {item['order_id']} status {st or 'UNKNOWN'}; filled {filled}/{qty}")
        except Exception as exc:
            not_filled.append(f"{account}: order-book check failed ({exc})")
    if not_filled:
        return "NO SHORT LEGS SENT. Protective wings must be fully filled in every target account:\n"+"\n".join(not_filled)
    short_legs=payload.get("legs",[])[2:]
    if len(short_legs)!=2: raise DeskError("Saved condor preview does not contain the expected two short legs.")
    _validate_fresh_quotes(payload,short_legs)
    with _db(path) as c:
        changed=c.execute("UPDATE option_trade_previews SET status='EXECUTING' WHERE preview_id=? AND status='WINGS_SUBMITTED'",(preview_id,)).rowcount
        if changed!=1: raise DeskError("Preview already being processed; duplicate short-leg submission blocked.")
    final_accounts=[]; errors=[]
    for account in payload["targets"]:
        leg_results=[]
        for index,leg in enumerate(short_legs,start=3):
            tag=("FND"+hashlib.sha256((preview_id+account+str(index)).encode()).hexdigest()[:12]).upper()
            try:
                if account=="ZERODHA": oid,raw=_place_zerodha(payload,leg,tag)
                else: oid,raw=_place_upstox(account,payload,leg,tag)
                leg_results.append({"leg":index,"side":leg["action"],"strike":leg["strike"],"type":leg["type"],"status":"SUBMITTED","order_id":oid})
            except Exception as exc:
                leg_results.append({"leg":index,"side":leg["action"],"strike":leg["strike"],"type":leg["type"],"status":"FAILED_OR_UNKNOWN","error":str(exc)})
                errors.append(account)
                break
        final_accounts.append({"account":account,"short_legs":leg_results})
    status="PARTIAL_OR_UNKNOWN" if errors else "SUBMITTED"
    result_doc["short_leg_results"]=final_accounts
    with _db(path) as c:
        c.execute("UPDATE option_trade_previews SET status=?,result=? WHERE preview_id=?",(status,json.dumps(result_doc,default=str),preview_id))
    lines=[f"FINANDATA DELTA-NEUTRAL SHORT-LEG RESULT | {preview_id}"]
    for account in final_accounts:
        lines.append(account["account"])
        for leg in account["short_legs"]:
            lines.append(f"  {leg['side']} {leg['strike']:.0f}{leg['type']}: {leg['status']} | {leg.get('order_id',leg.get('error','—'))}")
    lines.append("Check fills and positions in every broker account. A submission is not a fill. Reconcile uncertain orders before any retry.")
    return "\n".join(lines)
