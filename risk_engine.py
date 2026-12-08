"""Finandata V8 risk engine foundation.

Risk decisions fail closed: missing broker/account data is reported as UNKNOWN and
never interpreted as zero exposure. Daily realised P&L is sourced from the existing
performance.daily_pnl table; open-position P&L is kept separately.
"""
from __future__ import annotations
import json, sqlite3, os
from datetime import datetime, date
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
ACCOUNT_KEYS = {
    "MASTER": ("53CXHB", "Rakesh Gupta", "UPSTOX MASTER"),
    "UPSTOX": ("743256", "Yash Gupta", "UPSTOX FOLLOWER 1"),
    "UPSTOX2": (os.getenv("FOLLOWER2_UPSTOX_ACCOUNT_ID", "UPSTOX2"), os.getenv("FOLLOWER2_UPSTOX_LABEL", "Upstox Follower 2"), "UPSTOX FOLLOWER 2"),
    "ZERODHA": ("ES1839", "Manisha Gupta", "ZERODHA FOLLOWER"),
}

class RiskError(RuntimeError): pass

def connect(db_path):
    c = sqlite3.connect(db_path, timeout=30)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA busy_timeout=30000")
    return c

def init_db(db_path):
    with connect(db_path) as c:
        c.execute("""CREATE TABLE IF NOT EXISTS risk_settings(
            key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL)""")
        c.execute("""CREATE TABLE IF NOT EXISTS risk_events(
            id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, severity TEXT NOT NULL,
            event TEXT NOT NULL, details TEXT NOT NULL)""")
        c.execute("""CREATE TABLE IF NOT EXISTS risk_snapshots(
            id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, account_key TEXT NOT NULL,
            daily_realised REAL, unrealised REAL, total_daily REAL, capital REAL,
            drawdown_pct REAL, coverage TEXT NOT NULL, details TEXT)""")
        c.execute("INSERT OR IGNORE INTO risk_settings(key,value,updated_at) VALUES('monitor_enabled','1',?)", (datetime.now(IST).isoformat(),))
        c.execute("INSERT OR IGNORE INTO risk_settings(key,value,updated_at) VALUES('max_drawdown_pct','5',?)", (datetime.now(IST).isoformat(),))
        c.execute("INSERT OR IGNORE INTO risk_settings(key,value,updated_at) VALUES('risk_lock','0',?)", (datetime.now(IST).isoformat(),))

def setting(db_path, key, default=None):
    with connect(db_path) as c:
        r=c.execute("SELECT value FROM risk_settings WHERE key=?",(key,)).fetchone()
    return r["value"] if r else default

def set_setting(db_path,key,value):
    with connect(db_path) as c:
        c.execute("INSERT INTO risk_settings(key,value,updated_at) VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at",
                  (key,str(value),datetime.now(IST).isoformat()))

def audit(db_path,severity,event,details):
    with connect(db_path) as c:
        c.execute("INSERT INTO risk_events(ts,severity,event,details) VALUES(?,?,?,?)",
                  (datetime.now(IST).isoformat(),severity,event,json.dumps(details,default=str)))

def _num(v):
    try: return float(v or 0)
    except (TypeError,ValueError): return 0.0

def _position_unrealised(rows):
    total=0.0
    for r in rows:
        if r.get("unrealised") is not None:
            total += _num(r.get("unrealised"))
        elif r.get("unrealised_profit") is not None:
            total += _num(r.get("unrealised_profit"))
        else:
            # Never infer zero unrealised P&L from a generic combined `pnl` field.
            return None
    return total

def _daily_realised_detail(db_path, account_id, trade_date):
    """Return fully reconciled net P&L and separately disclose any partial broker figure."""
    with connect(db_path) as c:
        exists=c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='daily_pnl'").fetchone()
        if not exists:
            return None, None, "daily_pnl table unavailable", "UNKNOWN"
        rows=c.execute("SELECT net_pnl,gross_pnl,coverage_status,coverage_note FROM daily_pnl WHERE account_id=? AND trade_date=?",
                       (account_id,trade_date)).fetchall()
    if not rows:
        return None, None, "no daily realised P&L record", "MISSING"
    known=[]
    for row in rows:
        value=row["net_pnl"] if row["net_pnl"] is not None else row["gross_pnl"]
        if value is not None:
            known.append(_num(value))
    known_total=sum(known) if known else None
    bad=[r for r in rows if str(r["coverage_status"]).upper() not in ("COMPLETE","OK","SUCCESS") or r["net_pnl"] is None]
    if bad:
        notes="; ".join(str(r["coverage_note"] or r["coverage_status"]) for r in bad)
        return None, known_total, notes or "realised P&L coverage is partial", "PARTIAL"
    return sum(_num(r["net_pnl"]) for r in rows), known_total, "complete", "COMPLETE"


def _daily_realised(db_path, account_id, trade_date):
    realised, _known, note, _status = _daily_realised_detail(db_path, account_id, trade_date)
    return realised, note

def _cumulative_realised(db_path, account_id, since):
    with connect(db_path) as c:
        rows=c.execute("SELECT net_pnl,coverage_status FROM daily_pnl WHERE account_id=? AND trade_date>=?",
                       (account_id,since)).fetchall()
    if not rows: return None
    if any(str(r["coverage_status"]).upper() not in ("COMPLETE","OK","SUCCESS") for r in rows): return None
    return sum(_num(r["net_pnl"]) for r in rows)

def collect_snapshot(db_path, positions_by_account):
    """Fetch-derived snapshot; keep realised and unrealised coverage independent."""
    day=datetime.now(IST).date().isoformat(); out={}
    combined={"daily_realised":None,"known_realised":0.0,"unrealised":None,"total_daily":None,
              "capital":0.0,"coverage":True,"realised_complete":True,"unrealised_complete":True,
              "coverage_details":[]}
    known_realised_any=False
    for key,(account_id,label,broker_label) in ACCOUNT_KEYS.items():
        if key not in positions_by_account or positions_by_account[key] is None:
            out[key]={"label":label,"coverage":"BROKER DATA UNAVAILABLE","daily_realised":None,
                      "known_realised":None,"realised_status":"UNKNOWN","unrealised":None,
                      "total_daily":None,"positions":None}
            combined["coverage"]=False; combined["realised_complete"]=False; combined["unrealised_complete"]=False
            combined["coverage_details"].append(f"{label}: broker positions unavailable")
            continue
        rows=positions_by_account[key]
        realised,known_realised,realised_note,realised_status=_daily_realised_detail(db_path,account_id,day)
        unrealised=_position_unrealised(rows)
        capital_raw=setting(db_path,"capital_"+key)
        capital=_num(capital_raw) if capital_raw else None
        coverage=[]
        if realised is None:
            coverage.append("realised P&L "+realised_status.lower()+": "+realised_note)
            combined["realised_complete"]=False
        if known_realised is not None:
            combined["known_realised"]+=known_realised; known_realised_any=True
        if unrealised is None:
            coverage.append("unrealised P&L unavailable/ambiguous")
            combined["unrealised_complete"]=False
        total=(realised+unrealised) if realised is not None and unrealised is not None else None
        dd=None
        baseline_date=setting(db_path,"baseline_date_"+key)
        if capital and baseline_date:
            cumulative=_cumulative_realised(db_path,account_id,baseline_date)
            if cumulative is not None and unrealised is not None:
                dd=max(0.0,-(cumulative+unrealised)/capital*100.0)
        out[key]={"label":label,"daily_realised":realised,"known_realised":known_realised,
                  "realised_status":realised_status,"realised_note":realised_note,
                  "unrealised":unrealised,"total_daily":total,"capital":capital,
                  "drawdown_pct":dd,"coverage":"; ".join(coverage) if coverage else "COMPLETE",
                  "positions":len([r for r in rows if _num(r.get('quantity',r.get('net_quantity',0)))!=0])}
        if capital: combined["capital"]+=capital
        if coverage:
            combined["coverage"]=False
            combined["coverage_details"].append(f"{label}: "+"; ".join(coverage))
    combined["known_realised"]=combined["known_realised"] if known_realised_any else None
    if combined["realised_complete"]:
        combined["daily_realised"]=sum(a["daily_realised"] for a in out.values())
    if combined["unrealised_complete"]:
        combined["unrealised"]=sum(a["unrealised"] for a in out.values())
    if combined["realised_complete"] and combined["unrealised_complete"]:
        combined["total_daily"]=combined["daily_realised"]+combined["unrealised"]
    combined_capital_raw=setting(db_path,"capital_COMBINED")
    combined_baseline=setting(db_path,"baseline_date_COMBINED")
    if combined_capital_raw and combined_baseline and combined["unrealised_complete"]:
        cumulative_values=[]
        for account_id,_,_ in ACCOUNT_KEYS.values():
            value=_cumulative_realised(db_path,account_id,combined_baseline)
            if value is None:
                cumulative_values=[]; break
            cumulative_values.append(value)
        if cumulative_values:
            combined["capital"]=_num(combined_capital_raw)
            cumulative_total=sum(cumulative_values)+combined["unrealised"]
            combined["drawdown_pct"]=max(0.0,-cumulative_total/combined["capital"]*100.0) if combined["capital"]>0 else None
    elif combined["capital"]>0 and combined["coverage"] is False and all(a.get("capital") for a in out.values()) and combined["total_daily"] is not None:
        combined["drawdown_pct"]=max(0.0,-combined["total_daily"]/combined["capital"]*100.0)
    elif combined["capital"]>0 and combined["coverage"] and all(a.get("capital") for a in out.values()) and combined["total_daily"] is not None:
        combined["drawdown_pct"]=max(0.0,-combined["total_daily"]/combined["capital"]*100.0)
    combined["coverage_label"]="COMPLETE" if combined["coverage"] else "PARTIAL"
    return {"accounts":out,"combined":combined,"asof":datetime.now(IST).isoformat()}

def evaluate(db_path,snapshot):
    limits={"daily_combined":setting(db_path,"max_daily_loss_combined"),
            "daily_account":setting(db_path,"max_daily_loss_account"),
            "drawdown":_num(setting(db_path,"max_drawdown_pct","5"))}
    breaches=[]; c=snapshot["combined"]
    if limits["daily_combined"] and c.get("total_daily") is not None and c["total_daily"] <= -_num(limits["daily_combined"]):
        breaches.append({"scope":"COMBINED","type":"DAILY_LOSS","value":c["total_daily"],"limit":_num(limits["daily_combined"])})
    if limits["daily_account"]:
        for key,a in snapshot["accounts"].items():
            if a.get("total_daily") is not None and a["total_daily"] <= -_num(limits["daily_account"]):
                breaches.append({"scope":key,"type":"ACCOUNT_DAILY_LOSS","value":a["total_daily"],"limit":_num(limits["daily_account"])})
    if c.get("drawdown_pct") is not None and c["drawdown_pct"] >= limits["drawdown"]:
        breaches.append({"scope":"COMBINED","type":"PORTFOLIO_DRAWDOWN","value":c["drawdown_pct"],"limit":limits["drawdown"]})
    for key,a in snapshot["accounts"].items():
        if a.get("drawdown_pct") is not None and a["drawdown_pct"] >= limits["drawdown"]:
            breaches.append({"scope":key,"type":"ACCOUNT_DRAWDOWN","value":a["drawdown_pct"],"limit":limits["drawdown"]})
    required_complete=True
    if limits["daily_combined"] and c.get("total_daily") is None:
        required_complete=False
    if limits["daily_account"] and any(a.get("total_daily") is None for a in snapshot["accounts"].values()):
        required_complete=False
    if setting(db_path,"capital_COMBINED") and c.get("drawdown_pct") is None:
        required_complete=False
    for key in ACCOUNT_KEYS:
        if setting(db_path,"capital_"+key) and snapshot["accounts"][key].get("drawdown_pct") is None:
            required_complete=False
    return {"breaches":breaches,"limits":limits,"data_complete":bool(c.get("coverage")),
            "required_data_complete":required_complete, "risk_evaluation_status": "EVALUATED" if c.get("total_daily") is not None else "INCOMPLETE_DATA"}

def record_snapshot(db_path,snapshot):
    with connect(db_path) as c:
        for key,a in snapshot["accounts"].items():
            c.execute("INSERT INTO risk_snapshots(ts,account_key,daily_realised,unrealised,total_daily,capital,drawdown_pct,coverage,details) VALUES(?,?,?,?,?,?,?,?,?)",
                      (snapshot["asof"],key,a.get("daily_realised"),a.get("unrealised"),a.get("total_daily"),a.get("capital"),a.get("drawdown_pct"),a.get("coverage","UNKNOWN"),json.dumps(a,default=str)))

def assert_trade_allowed(db_path):
    if setting(db_path,"risk_lock","0")=="1":
        raise RiskError("Finandata risk lock is ON. New trades and copy orders are blocked; review /risk before resuming.")

def format_report(snapshot, evaluation, db_path):
    lines=["FINANDATA V8 | RISK DASHBOARD",f"As of: {snapshot['asof']}",
           f"Monitor: {'ON' if setting(db_path,'monitor_enabled','1')=='1' else 'OFF'} | Risk lock: {'ON' if setting(db_path,'risk_lock','0')=='1' else 'OFF'}",
           f"Combined daily P&L: {'₹'+format(snapshot['combined']['total_daily'],',.2f') if snapshot['combined'].get('total_daily') is not None else 'UNKNOWN — incomplete broker/P&L data'}",
           f"Combined drawdown: {(format(snapshot['combined']['drawdown_pct'],'.2f')+'%') if snapshot['combined'].get('drawdown_pct') is not None else 'NOT AVAILABLE — set capital baselines and complete P&L history'}",
           f"Combined daily loss limit: {('₹'+format(float(evaluation['limits']['daily_combined']),',.2f')) if evaluation['limits']['daily_combined'] else 'NOT CONFIGURED'}",
           f"Account daily loss limit: {('₹'+format(float(evaluation['limits']['daily_account']),',.2f')) if evaluation['limits']['daily_account'] else 'NOT CONFIGURED'}",
           f"Drawdown limit: {evaluation['limits']['drawdown']:.2f}%"]
    for key,a in snapshot['accounts'].items():
        def money(v): return 'UNKNOWN' if v is None else '₹'+format(v,',.2f')
        lines += [f"\n{a['label']} ({key})",f"  Realised today: {money(a.get('daily_realised'))}",
                  f"  Open-position P&L: {money(a.get('unrealised'))}",f"  Total daily: {money(a.get('total_daily'))}",
                  f"  Drawdown: {(format(a['drawdown_pct'],'.2f')+'%') if a.get('drawdown_pct') is not None else 'N/A'}",
                  f"  Data: {a.get('coverage','UNKNOWN')}"]
    if evaluation['breaches']:
        lines.append("\nBREACHES: " + json.dumps(evaluation['breaches'],default=str))
    elif not evaluation['data_complete']:
        lines.append("\nPROTECTION STATUS: DATA INCOMPLETE. No zero-risk assumption; automated thresholds cannot be evaluated reliably.")
    else: lines.append("\nProtection status: No configured threshold breach detected.")
    lines.append("Greeks and live margin checks are not yet enabled in this foundation build.")
    return "\n".join(lines)

def configure_daily_limit(db_path, scope, amount):
    if amount<=0: raise RiskError("Daily loss limit must be greater than zero.")
    key="max_daily_loss_combined" if scope.upper()=="COMBINED" else "max_daily_loss_account"
    set_setting(db_path,key,amount); audit(db_path,"INFO","DAILY_LIMIT_UPDATED",{"scope":scope.upper(),"amount":amount})

def configure_capital(db_path, scope, amount):
    if amount<=0: raise RiskError("Capital baseline must be greater than zero.")
    scope=scope.upper()
    if scope not in ("COMBINED",*ACCOUNT_KEYS.keys()): raise RiskError("Use COMBINED, MASTER, UPSTOX, UPSTOX2 or ZERODHA.")
    targets=list(ACCOUNT_KEYS) if scope=="COMBINED" else [scope]
    # Combined capital is allocated equally only if account baselines have not been entered separately.
    # To avoid fabricating account allocations, COMBINED sets only the combined baseline.
    if scope=="COMBINED":
        set_setting(db_path,"capital_COMBINED",amount); set_setting(db_path,"baseline_date_COMBINED",datetime.now(IST).date().isoformat())
    else:
        set_setting(db_path,"capital_"+scope,amount); set_setting(db_path,"baseline_date_"+scope,datetime.now(IST).date().isoformat())
    audit(db_path,"INFO","CAPITAL_BASELINE_UPDATED",{"scope":scope,"amount":amount})

def unlock(db_path):
    set_setting(db_path,"risk_lock","0"); audit(db_path,"WARNING","RISK_LOCK_MANUALLY_CLEARED",{})
