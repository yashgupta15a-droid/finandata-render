"""Historical P&L analytics for Finandata.

Imports broker-generated XLSX reports through Telegram document uploads.
All historical performance is read-only. Broker summary net P&L is preserved;
monthly trade rows are reported as gross because broker charges are period-level.
"""
from __future__ import annotations

import io
import os
import re
import sqlite3
import logging
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo
import requests
import upstox_transport
from collections import defaultdict
from contextlib import contextmanager
from typing import Any

from openpyxl import load_workbook

LOG = logging.getLogger("finandata.performance")
IST = ZoneInfo("Asia/Kolkata")
UPSTOX_API = "https://api.upstox.com"
KITE_API = "https://api.kite.trade"

ACCOUNT_LABELS = {
    "53CXHB": os.getenv("PERF_UPSTOX_MASTER_LABEL", "Rakesh Gupta"),
    "743256": os.getenv("PERF_UPSTOX_FOLLOWER_LABEL", "Yash Gupta"),
    os.getenv("FOLLOWER2_UPSTOX_ACCOUNT_ID", os.getenv("PERF_UPSTOX2_ACCOUNT_ID", "UPSTOX2")): os.getenv("FOLLOWER2_UPSTOX_LABEL", os.getenv("PERF_UPSTOX2_LABEL", "Upstox Follower 2")),
    "ES1839": os.getenv("PERF_ZERODHA_LABEL", "Manisha Gupta"),
}


@contextmanager
def _db(db_path: str):
    c = sqlite3.connect(db_path, timeout=30)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA busy_timeout=30000")
    try:
        yield c
        c.commit()
    except Exception:
        c.rollback()
        raise
    finally:
        c.close()


def init_db(db_path: str):
    with _db(db_path) as c:
        c.execute("""CREATE TABLE IF NOT EXISTS pnl_reports (
            account_id TEXT NOT NULL, account_name TEXT NOT NULL, broker TEXT NOT NULL,
            segment TEXT NOT NULL, period_start TEXT NOT NULL, period_end TEXT NOT NULL,
            gross_pnl REAL, net_pnl REAL NOT NULL, charges REAL DEFAULT 0,
            other_adjustments REAL DEFAULT 0, unrealised_pnl REAL DEFAULT 0,
            monthly_detail_available INTEGER DEFAULT 0, trade_detail_available INTEGER DEFAULT 0,
            source_file TEXT, imported_at TEXT NOT NULL,
            PRIMARY KEY(account_id, segment, period_start, period_end)
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS pnl_trades (
            id INTEGER PRIMARY KEY AUTOINCREMENT, account_id TEXT NOT NULL,
            segment TEXT NOT NULL, symbol TEXT, instrument_type TEXT, option_type TEXT,
            quantity REAL, buy_date TEXT, sell_date TEXT, holding_days REAL,
            buy_amount REAL, sell_amount REAL, gross_pnl REAL,
            strike REAL, expiry TEXT, source_file TEXT,
            period_start TEXT, period_end TEXT
        )""")
        # Migrate databases created by an earlier dashboard build.
        trade_cols = {r[1] for r in c.execute("PRAGMA table_info(pnl_trades)").fetchall()}
        if "period_start" not in trade_cols:
            c.execute("ALTER TABLE pnl_trades ADD COLUMN period_start TEXT")
        if "period_end" not in trade_cols:
            c.execute("ALTER TABLE pnl_trades ADD COLUMN period_end TEXT")
        c.execute("CREATE INDEX IF NOT EXISTS idx_pnl_trades_sell_date ON pnl_trades(sell_date)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_pnl_reports_period ON pnl_reports(period_start,period_end)")
        c.execute("""CREATE TABLE IF NOT EXISTS daily_pnl (
            account_id TEXT NOT NULL, account_name TEXT NOT NULL, broker TEXT NOT NULL,
            trade_date TEXT NOT NULL, segment TEXT NOT NULL,
            gross_pnl REAL NOT NULL DEFAULT 0, charges REAL, net_pnl REAL,
            coverage_status TEXT NOT NULL, coverage_note TEXT,
            source TEXT NOT NULL, updated_at TEXT NOT NULL,
            PRIMARY KEY(account_id, trade_date, segment)
        )""")
        c.execute("CREATE INDEX IF NOT EXISTS idx_daily_pnl_date ON daily_pnl(trade_date,segment)")


def _num(v, default=0.0):
    try:
        if v is None or str(v).strip() == "":
            return default
        return float(v)
    except (TypeError, ValueError):
        return default


def _date(v):
    if isinstance(v, datetime):
        return v.date().isoformat()
    if isinstance(v, date):
        return v.isoformat()
    if v is None or str(v).strip() == "":
        return None
    s = str(v).strip()
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(s[:10], fmt).date().isoformat()
        except ValueError:
            pass
    try:
        return datetime.fromisoformat(s).date().isoformat()
    except ValueError:
        return None


def _find_header(ws, required):
    for r in range(1, min(ws.max_row, 100) + 1):
        values = {str(ws.cell(r, c).value or "").strip().lower() for c in range(1, ws.max_column + 1)}
        if all(x.lower() in values for x in required):
            return r
    return None


def _metadata_value(ws, label):
    for row in ws.iter_rows():
        for idx, cell in enumerate(row[:-1]):
            if str(cell.value or "").strip().lower() == label.lower():
                return row[idx + 1].value
    return None


def _period_from_text(text):
    if not text:
        return None, None
    m = re.search(r"(\d{4}-\d{2}-\d{2}).{1,20}?(\d{4}-\d{2}-\d{2})", str(text))
    if m:
        return m.group(1), m.group(2)
    m = re.search(r"(\d{2}-\d{2}-\d{4}).{1,20}?(\d{2}-\d{2}-\d{4})", str(text))
    if m:
        return _date(m.group(1)), _date(m.group(2))
    return None, None


def _summary_cell(ws, label):
    for row in ws.iter_rows():
        for idx, cell in enumerate(row[:-1]):
            if str(cell.value or "").strip().lower() == label.lower():
                return _num(row[idx + 1].value)
    return None


def _parse_upstox(wb, filename):
    ws = wb["REALIZED_PNL"]
    account_id = str(_metadata_value(ws, "UCC") or "").strip()
    account_name = str(_metadata_value(ws, "Name") or "").strip().title()
    segment_raw = str(_metadata_value(ws, "Segment") or "").strip().upper()
    segment = "OPTIONS" if segment_raw == "FO" else "EQUITY" if segment_raw == "EQ" else None
    if not account_id or not segment:
        raise ValueError("Upstox report is missing UCC or a supported EQ/FO segment.")
    period_text = _metadata_value(ws, "Report Time Period")
    start, end = _period_from_text(period_text)
    if not start or not end:
        raise ValueError("Could not read the Upstox report period.")
    net_pnl = _summary_cell(ws, "Net P&L")
    gross_pnl = _summary_cell(ws, "Gross P&L")
    if net_pnl is None:
        raise ValueError("Upstox report does not contain Net P&L.")
    charges = max(0.0, (gross_pnl or net_pnl) - net_pnl)
    header_row = _find_header(ws, ["Scrip Name", "Sell Date", "Total PL", "Days"])
    trades = []
    if header_row:
        headers = {str(ws.cell(header_row, c).value or "").strip().lower(): c for c in range(1, ws.max_column + 1)}
        def col(name): return headers.get(name.lower())
        for r in range(header_row + 1, ws.max_row + 1):
            symbol = ws.cell(r, col("Symbol") or col("Scrip Name")).value
            pnlv = ws.cell(r, col("Total PL")).value
            sell_date = _date(ws.cell(r, col("Sell Date")).value)
            if symbol is None or pnlv is None:
                continue
            opt = str(ws.cell(r, col("Scrip Opt")).value or "").upper() if col("Scrip Opt") else ""
            instrument_type = "OPTION" if opt in ("CE", "PE") else ("EQUITY" if segment == "EQUITY" else "OTHER_FO")
            trades.append({
                "symbol": str(symbol).strip(), "instrument_type": instrument_type,
                "option_type": opt if opt in ("CE", "PE") else None,
                "quantity": _num(ws.cell(r, col("Qty")).value) if col("Qty") else None,
                "buy_date": _date(ws.cell(r, col("Buy Date")).value) if col("Buy Date") else None,
                "sell_date": sell_date,
                "holding_days": _num(ws.cell(r, col("Days")).value) if col("Days") else None,
                "buy_amount": _num(ws.cell(r, col("Buy Amt")).value) if col("Buy Amt") else None,
                "sell_amount": _num(ws.cell(r, col("Sell Amt")).value) if col("Sell Amt") else None,
                "gross_pnl": _num(pnlv),
                "strike": _num(ws.cell(r, col("Strike Price")).value) if col("Strike Price") else None,
                "expiry": _date(ws.cell(r, col("Expiry Date")).value) if col("Expiry Date") else None,
            })
    return {
        "account_id": account_id, "account_name": ACCOUNT_LABELS.get(account_id, account_name or account_id),
        "broker": "UPSTOX", "segment": segment, "period_start": start, "period_end": end,
        "gross_pnl": gross_pnl, "net_pnl": net_pnl, "charges": charges,
        "other_adjustments": 0.0, "unrealised_pnl": 0.0,
        "monthly_detail_available": bool(trades), "trade_detail_available": bool(trades),
        "trades": trades, "source_file": filename,
    }


def _parse_zerodha(wb, filename):
    sheet = next((s for s in wb.sheetnames if s.strip().lower() in ("equity", "f&o", "fo")), None)
    if not sheet:
        raise ValueError("Unrecognised Zerodha P&L statement: expected Equity or F&O sheet.")
    ws = wb[sheet]
    account_id = str(_metadata_value(ws, "Client ID") or "").strip()
    if not account_id:
        raise ValueError("Zerodha statement is missing Client ID.")
    segment = "OPTIONS" if sheet.strip().lower() in ("f&o", "fo") else "EQUITY"
    period_text = None
    for row in ws.iter_rows():
        for cell in row:
            v = str(cell.value or "")
            if "P&L Statement for" in v:
                period_text = v
                break
        if period_text:
            break
    start, end = _period_from_text(period_text)
    if not start or not end:
        raise ValueError("Could not read the Zerodha statement period.")
    charges = _summary_cell(ws, "Charges")
    other = _summary_cell(ws, "Other Credit & Debit")
    realised = _summary_cell(ws, "Realized P&L")
    unrealised = _summary_cell(ws, "Unrealized P&L") or 0.0
    if realised is None or charges is None:
        raise ValueError("Zerodha statement is missing realised P&L or charges summary.")
    # Historical realised net P&L excludes unrealised holdings P&L by design.
    net = realised - charges + (other or 0.0)
    return {
        "account_id": account_id, "account_name": ACCOUNT_LABELS.get(account_id, account_id),
        "broker": "ZERODHA", "segment": segment, "period_start": start, "period_end": end,
        "gross_pnl": realised, "net_pnl": net, "charges": charges,
        "other_adjustments": other or 0.0, "unrealised_pnl": unrealised,
        "monthly_detail_available": False, "trade_detail_available": False,
        "trades": [], "source_file": filename,
    }


def parse_report_xlsx(file_bytes: bytes, filename: str):
    if not filename.lower().endswith((".xlsx", ".xlsm")):
        raise ValueError("Please upload an Excel .xlsx report.")
    wb = load_workbook(io.BytesIO(file_bytes), data_only=True, read_only=False)
    if "REALIZED_PNL" in wb.sheetnames:
        return _parse_upstox(wb, filename)
    if any(s.strip().lower() in ("equity", "f&o", "fo") for s in wb.sheetnames):
        return _parse_zerodha(wb, filename)
    raise ValueError("Unrecognised report. Upload Upstox Realized P&L or Zerodha P&L Statement XLSX.")


def import_report(db_path: str, file_bytes: bytes, filename: str):
    report = parse_report_xlsx(file_bytes, filename)
    with _db(db_path) as c:
        c.execute("""INSERT OR REPLACE INTO pnl_reports(
            account_id,account_name,broker,segment,period_start,period_end,gross_pnl,net_pnl,
            charges,other_adjustments,unrealised_pnl,monthly_detail_available,trade_detail_available,
            source_file,imported_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (report["account_id"], report["account_name"], report["broker"], report["segment"],
             report["period_start"], report["period_end"], report["gross_pnl"], report["net_pnl"],
             report["charges"], report["other_adjustments"], report["unrealised_pnl"],
             int(report["monthly_detail_available"]), int(report["trade_detail_available"]),
             report["source_file"], datetime.now().astimezone().isoformat()))
        c.execute("DELETE FROM pnl_trades WHERE account_id=? AND segment=? AND period_start=? AND period_end=?",
                  (report["account_id"], report["segment"], report["period_start"], report["period_end"]))
        for t in report["trades"]:
            c.execute("""INSERT INTO pnl_trades(
                account_id,segment,symbol,instrument_type,option_type,quantity,buy_date,sell_date,
                holding_days,buy_amount,sell_amount,gross_pnl,strike,expiry,source_file,period_start,period_end)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (report["account_id"], report["segment"], t["symbol"], t["instrument_type"], t["option_type"],
                 t["quantity"], t["buy_date"], t["sell_date"], t["holding_days"], t["buy_amount"],
                 t["sell_amount"], t["gross_pnl"], t["strike"], t["expiry"], report["source_file"],
                 report["period_start"], report["period_end"]))
    return report



def _api_json(method, url, headers, params=None):
    # Both Upstox and Zerodha broker APIs must use the configured transport.
    # Zerodha requires the registered static egress IP; a direct requests call
    # bypasses the Lightsail SOCKS tunnel and can be rejected even when the
    # same Kite credentials work through copy_trading._kite_request.
    if url.startswith((UPSTOX_API + "/", KITE_API + "/")):
        response = upstox_transport.request(method, url, headers=headers, params=params, timeout=20)
    else:
        response = requests.request(method, url, headers=headers, params=params, timeout=20)
    response.raise_for_status()
    payload = response.json()
    if payload.get("status") == "error" or payload.get("errors"):
        raise RuntimeError(str(payload.get("errors") or payload.get("message") or payload))
    return payload.get("data", payload)


def _upstox_daily_segment(token, trade_day, segment):
    """Fetch broker trade-wise realised P&L and charges for one account/day/segment."""
    d = datetime.strptime(trade_day, "%Y-%m-%d").strftime("%d-%m-%Y")
    fy_start = trade_day[:4] if trade_day[5:7] >= "04" else str(int(trade_day[:4]) - 1)
    fy = fy_start[-2:] + str(int(fy_start) + 1)[-2:]
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    meta_payload = _api_json("GET", UPSTOX_API + "/v2/trade/profit-loss/metadata", headers,
        {"from_date": d, "to_date": d, "segment": segment, "financial_year": fy})
    page_size = int(meta_payload.get("page_size_limit", 0)) if isinstance(meta_payload, dict) else 0
    trades_count = int(meta_payload.get("trades_count", 0)) if isinstance(meta_payload, dict) else 0
    if page_size <= 0:
        raise RuntimeError("Upstox P&L metadata did not return a valid page_size_limit.")
    rows = []
    page = 1
    while page <= max(1, (trades_count + page_size - 1) // page_size):
        payload = _api_json("GET", UPSTOX_API + "/v2/trade/profit-loss/data", headers,
            {"from_date": d, "to_date": d, "segment": segment, "financial_year": fy,
             "page_number": page, "page_size": page_size})
        data = payload if isinstance(payload, list) else payload.get("data", []) if isinstance(payload, dict) else []
        rows.extend(x for x in data if isinstance(x, dict))
        if not data:
            break
        page += 1
        if page > 100:
            raise RuntimeError("Upstox P&L pagination exceeded safety limit.")

    gross = 0.0
    for row in rows:
        value = row.get("profit_loss", row.get("pnl"))
        if value is None:
            buy = row.get("buy_amount")
            sell = row.get("sell_amount")
            if buy is None or sell is None:
                raise RuntimeError("Upstox P&L row lacks profit_loss and buy/sell amounts; refusing to estimate.")
            value = _num(sell) - _num(buy)
        gross += _num(value)

    charge_payload = _api_json("GET", UPSTOX_API + "/v2/trade/profit-loss/charges", headers,
        {"from_date": d, "to_date": d, "segment": segment, "financial_year": fy})
    breakdown = charge_payload.get("charges_breakdown", {}) if isinstance(charge_payload, dict) else {}
    charges = breakdown.get("total")
    if charges is None:
        raise RuntimeError("Upstox did not return total charges; daily net P&L not recorded.")
    return gross, _num(charges), len(rows)


def _save_daily_row(db_path, account_id, account_name, broker, trade_day, segment,
                    gross, charges, net, status, note, source):
    with _db(db_path) as c:
        c.execute("""INSERT INTO daily_pnl(account_id,account_name,broker,trade_date,segment,
            gross_pnl,charges,net_pnl,coverage_status,coverage_note,source,updated_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(account_id,trade_date,segment) DO UPDATE SET
            gross_pnl=excluded.gross_pnl,charges=excluded.charges,net_pnl=excluded.net_pnl,
            coverage_status=excluded.coverage_status,coverage_note=excluded.coverage_note,
            source=excluded.source,updated_at=excluded.updated_at""",
            (account_id, account_name, broker, trade_day, segment, gross, charges, net,
             status, note, source, datetime.now(IST).isoformat()))


def sync_daily_realised_pnl(db_path: str, trade_day: str | None = None):
    """Read-only daily capture. Upstox: realised P&L + charges. Zerodha: broker-reported
    realised position P&L; delivery equity back-office P&L is not exposed by Kite Connect.
    Safe to rerun: account/date/segment rows are replaced, never duplicated.
    """
    trade_day = trade_day or datetime.now(IST).date().isoformat()
    datetime.strptime(trade_day, "%Y-%m-%d")
    from copy_trading import MASTER_TOKEN, UPSTOX_FOLLOWER_TOKEN, UPSTOX_FOLLOWER2_TOKEN, KITE_API_KEY, KITE_ACCESS_TOKEN
    accounts = [
        ("53CXHB", ACCOUNT_LABELS["53CXHB"], "UPSTOX", MASTER_TOKEN),
        ("743256", ACCOUNT_LABELS["743256"], "UPSTOX", UPSTOX_FOLLOWER_TOKEN),
        (os.getenv("FOLLOWER2_UPSTOX_ACCOUNT_ID", os.getenv("PERF_UPSTOX2_ACCOUNT_ID", "UPSTOX2")), ACCOUNT_LABELS[os.getenv("FOLLOWER2_UPSTOX_ACCOUNT_ID", os.getenv("PERF_UPSTOX2_ACCOUNT_ID", "UPSTOX2"))], "UPSTOX", UPSTOX_FOLLOWER2_TOKEN),
    ]
    outcomes = []
    for account_id, label, broker, token in accounts:
        if not token:
            outcomes.append(f"{label}: token missing")
            continue
        try:
            # Upstox positions expose `realised` as the day's P&L from closed
            # positions. The trade-wise P&L report can lag/omit intraday exits,
            # so use this endpoint for the live daily card. Keep it explicitly
            # gross/broker-reported because this endpoint does not provide a
            # reconciled per-day charge total.
            headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
            payload = _api_json("GET", UPSTOX_API + "/v2/portfolio/short-term-positions", headers)
            position_rows = payload if isinstance(payload, list) else (payload.get("data", []) if isinstance(payload, dict) else [])
            totals = {"OPTIONS": 0.0, "EQUITY": 0.0}
            counts = {"OPTIONS": 0, "EQUITY": 0}
            for row in position_rows:
                if not isinstance(row, dict):
                    continue
                exchange = str(row.get("exchange") or "").upper()
                symbol = str(row.get("trading_symbol") or row.get("tradingsymbol") or "").upper()
                segment = "OPTIONS" if exchange in ("NFO", "BFO", "CDS", "BCD") or symbol.endswith(("CE", "PE")) else "EQUITY"
                if row.get("realised") is not None:
                    totals[segment] += _num(row.get("realised"))
                    counts[segment] += 1
            for segment in ("OPTIONS", "EQUITY"):
                note = (f"{counts[segment]} Upstox position rows; broker-reported realised P&L from closed positions. "
                        "Charges are not reconciled in this endpoint; value is shown before charges.")
                _save_daily_row(db_path, account_id, label, broker, trade_day, segment,
                    totals[segment], None, None, "PARTIAL", note, "Upstox short-term positions realised")
                outcomes.append(f"{label} {segment}: broker realised {_fmt(totals[segment])} before charges")
        except Exception as exc:
            LOG.exception("Daily Upstox realised positions sync failed: %s", label)
            outcomes.append(f"{label}: ERROR {type(exc).__name__}: {exc}")

    # Kite's positions endpoint provides broker-computed realised/unrealised fields
    # for the current day. We only persist the realised field; unrealised is excluded.
    if KITE_API_KEY and KITE_ACCESS_TOKEN:
        try:
            headers = {"X-Kite-Version": "3", "Authorization": f"token {KITE_API_KEY}:{KITE_ACCESS_TOKEN}"}
            payload = _api_json("GET", KITE_API + "/portfolio/positions", headers)
            if not isinstance(payload, dict) or not isinstance(payload.get("day"), list):
                keys = sorted(payload.keys()) if isinstance(payload, dict) else [type(payload).__name__]
                raise RuntimeError(f"Kite positions response did not contain the expected data.day list; response keys/types: {keys}")
            day_rows = payload["day"]
            LOG.info("Zerodha daily positions fetched successfully: %d day rows for %s", len(day_rows), trade_day)
            totals = {"OPTIONS": 0.0, "EQUITY": 0.0}
            nrows = {"OPTIONS": 0, "EQUITY": 0}
            closed_fallback_rows = {"OPTIONS": 0, "EQUITY": 0}
            for row in day_rows:
                exchange = str(row.get("exchange", "")).upper()
                symbol = str(row.get("tradingsymbol", "")).upper()
                seg = "OPTIONS" if exchange in ("NFO", "BFO", "CDS", "BCD") or symbol.endswith(("CE", "PE")) else "EQUITY"

                # Kite can return a fully closed day position with quantity=0,
                # realised=0, while pnl contains the booked result (some API
                # responses also mirror that amount in `unrealised`). For a
                # closed row there is no open quantity left, so `pnl` is the
                # safe broker-reported fallback. Never use total pnl as realised
                # for a row that still has an open quantity: that would include
                # unrealised MTM and overstate realised profit.
                realised_raw = row.get("realised")
                realised_value = _num(realised_raw, None) if realised_raw is not None else None
                quantity_raw = row.get("quantity")
                try:
                    is_fully_closed = quantity_raw is not None and float(quantity_raw) == 0.0
                except (TypeError, ValueError):
                    is_fully_closed = False
                pnl_value = _num(row.get("pnl"), None) if row.get("pnl") is not None else None
                used_closed_fallback = (
                    is_fully_closed and pnl_value is not None and pnl_value != 0.0
                    and (realised_value is None or realised_value == 0.0)
                )
                if used_closed_fallback:
                    realised_value = pnl_value
                    closed_fallback_rows[seg] += 1
                totals[seg] += realised_value if realised_value is not None else 0.0
                nrows[seg] += 1

            # Options and intraday equity realised values are broker-reported.
            for seg in ("OPTIONS", "EQUITY"):
                note = (f"{nrows[seg]} Zerodha day-position rows; broker-reported realised values. "
                        f"Used closed-position pnl fallback for {closed_fallback_rows[seg]} rows where quantity=0 and realised=0. "
                        "Delivery equity P&L may not be fully represented by this endpoint; upload the daily Console report to complete it.")
                _save_daily_row(db_path, "ES1839", ACCOUNT_LABELS["ES1839"], "ZERODHA", trade_day,
                    seg, totals[seg], None, None, "PARTIAL", note, "Kite positions day.realised with closed-row pnl fallback")
                outcomes.append(f"{ACCOUNT_LABELS['ES1839']} {seg}: broker realised {_fmt(totals[seg])} (charges/delivery coverage incomplete; closed-row fallback {closed_fallback_rows[seg]})")
            LOG.info("Zerodha daily P&L saved for %s: OPTIONS=%s EQUITY=%s", trade_day, _fmt(totals["OPTIONS"]), _fmt(totals["EQUITY"]))
        except Exception as exc:
            LOG.exception("Daily Zerodha P&L sync failed")
            outcomes.append(f"Manisha Gupta: ERROR {type(exc).__name__}: {exc}")
    else:
        outcomes.append("Manisha Gupta: Zerodha API credentials missing")
    return outcomes


def daily_pnl_report(db_path: str, trade_day: str | None = None):
    trade_day = trade_day or datetime.now(IST).date().isoformat()
    with _db(db_path) as c:
        rows = c.execute("SELECT * FROM daily_pnl WHERE trade_date=? ORDER BY account_id,segment", (trade_day,)).fetchall()
    if not rows:
        return f"No daily realised P&L snapshot found for {trade_day}. The daily sync runs after market close."
    lines = [f"FINANDATA | DAILY REALISED P&L | {trade_day}", "Unrealised P&L is excluded.", ""]
    total_known = 0.0
    for r in rows:
        val = r["net_pnl"] if r["net_pnl"] is not None else r["gross_pnl"]
        total_known += _num(val)
        qualifier = "net" if r["net_pnl"] is not None else "gross/broker realised; charges unavailable"
        lines.append(f"{r['account_name']} | {r['segment']} | {qualifier}: {_fmt(val)} | {r['coverage_status']}")
        if r["coverage_note"]:
            lines.append("  " + r["coverage_note"])
    lines += ["", f"Known daily realised P&L (mixed coverage): {_fmt(total_known)}",
              "Do not treat this combined figure as fully reconciled net P&L until Zerodha delivery and charges are supplied."]
    return "\n".join(lines)


def daily_pnl_status(db_path: str):
    with _db(db_path) as c:
        rows = c.execute("SELECT trade_date,account_name,segment,coverage_status,updated_at FROM daily_pnl ORDER BY trade_date DESC,account_id,segment LIMIT 18").fetchall()
    if not rows:
        return "Daily P&L capture has not recorded any trading day yet."
    lines = ["FINANDATA | DAILY P&L SYNC STATUS"]
    for r in rows:
        lines.append(f"{r['trade_date']} | {r['account_name']} | {r['segment']} | {r['coverage_status']} | {r['updated_at']}")
    return "\n".join(lines)

def _fmt(v):
    return f"₹{float(v or 0):,.2f}"


def _reports(db_path, period=None):
    with _db(db_path) as c:
        rows = c.execute("SELECT * FROM pnl_reports ORDER BY period_start,account_id,segment").fetchall()
    if period:
        rows = [r for r in rows if r["period_start"] == period[0] and r["period_end"] == period[1]]
    return rows


def performance_report(db_path: str, segment: str | None = None):
    rows = _reports(db_path)
    if not rows:
        return "No historical P&L reports imported yet. Upload the six broker XLSX reports to this Telegram chat. Send /pnlimport for instructions."
    # Only aggregate a common reporting period to avoid double counting overlapping uploads.
    periods = sorted({(r["period_start"], r["period_end"]) for r in rows})
    period = periods[-1]
    rows = [r for r in rows if (r["period_start"], r["period_end"]) == period]
    with _db(db_path) as c:
        daily = c.execute("SELECT * FROM daily_pnl WHERE trade_date>? ORDER BY trade_date", (period[1],)).fetchall()
    if segment:
        rows = [r for r in rows if r["segment"] == segment]
        daily = [r for r in daily if r["segment"] == segment]
    if not rows and not daily:
        return f"No {segment or 'matching'} reports found for the latest imported period."
    title = "FINANDATA | HISTORICAL PERFORMANCE" if segment is None else f"FINANDATA | {segment} PERFORMANCE"
    end_date = max([period[1]] + [r["trade_date"] for r in daily])
    lines = [title, f"Period: {period[0]} to {end_date}", "Historical realised P&L; unrealised holdings P&L excluded.", ""]
    grouped = defaultdict(lambda: {"OPTIONS": 0.0, "EQUITY": 0.0})
    for r in rows:
        grouped[r["account_name"]][r["segment"]] += float(r["net_pnl"] or 0)
    daily_known = 0.0
    for r in daily:
        value = r["net_pnl"] if r["net_pnl"] is not None else r["gross_pnl"]
        grouped[r["account_name"]][r["segment"]] += _num(value)
        daily_known += _num(value)
    lines.append("ACCOUNT-WISE P&L (historical baseline + daily additions)")
    for name, vals in grouped.items():
        if segment:
            lines.append(f"{name}: {_fmt(vals.get(segment, 0))}")
        else:
            lines.append(f"{name} | Options: {_fmt(vals['OPTIONS'])} | Equity: {_fmt(vals['EQUITY'])} | Total: {_fmt(vals['OPTIONS']+vals['EQUITY'])}")
    options = sum(float(r["net_pnl"] or 0) for r in rows if r["segment"] == "OPTIONS") + sum(_num(r["net_pnl"] if r["net_pnl"] is not None else r["gross_pnl"]) for r in daily if r["segment"] == "OPTIONS")
    equity = sum(float(r["net_pnl"] or 0) for r in rows if r["segment"] == "EQUITY") + sum(_num(r["net_pnl"] if r["net_pnl"] is not None else r["gross_pnl"]) for r in daily if r["segment"] == "EQUITY")
    if segment == "OPTIONS": total = options
    elif segment == "EQUITY": total = equity
    else: total = options + equity
    mixed_coverage = any(r["net_pnl"] is None for r in daily)
    lines += ["", f"Options/F&O recorded realised P&L: {_fmt(options)}", f"Equity recorded realised P&L: {_fmt(equity)}",
              f"TOTAL RECORDED REALISED P&L: {_fmt(total)}"]
    if daily:
        lines += ["", f"Daily records appended after imported baseline: {len(daily)} account/segment rows."]
        if mixed_coverage:
            lines.append("IMPORTANT: This total has mixed coverage. Zerodha daily values are broker-reported realised gross values; charges and delivery-equity realised P&L may be incomplete. Do not treat it as fully reconciled net P&L.")
    lines.append("")
    lines.append("REPORT COVERAGE")
    for r in rows:
        lines.append(f"{r['account_name']} | {r['broker']} {r['segment']} | net {_fmt(r['net_pnl'])} | charges {_fmt(r['charges'])}")
    if any(not r["trade_detail_available"] for r in rows):
        lines += ["", "Note: Zerodha P&L statements provide period totals, not dated trade rows. Monthly and delivery/intraday breakdowns for that account require a detailed tradebook export."]
    lines += ["", "Source: uploaded broker reports. This is not a live broker quote or current-position valuation."]
    return "\n".join(lines)


def segment_report(db_path: str, segment: str):
    return performance_report(db_path, segment)


def monthly_report(db_path: str):
    rows = _reports(db_path)
    if not rows:
        return performance_report(db_path)
    period = sorted({(r["period_start"], r["period_end"]) for r in rows})[-1]
    rows = [r for r in rows if (r["period_start"], r["period_end"]) == period]
    with _db(db_path) as c:
        trades = c.execute("""SELECT t.account_id,r.account_name,t.segment,t.sell_date,
            SUM(t.gross_pnl) AS pnl,COUNT(*) AS n
            FROM pnl_trades t JOIN pnl_reports r
              ON r.account_id=t.account_id AND r.segment=t.segment
             AND r.period_start=t.period_start AND r.period_end=t.period_end
            WHERE t.sell_date IS NOT NULL AND t.period_start=? AND t.period_end=?
            GROUP BY t.account_id,r.account_name,t.segment,t.sell_date""", period).fetchall()
    monthly = defaultdict(lambda: defaultdict(lambda: {"OPTIONS": 0.0, "EQUITY": 0.0, "count": 0}))
    for t in trades:
        month = t["sell_date"][:7]
        item = monthly[month][t["account_name"]]
        item[t["segment"]] += float(t["pnl"] or 0)
        item["count"] += int(t["n"] or 0)
    with _db(db_path) as c:
        daily_rows = c.execute("SELECT * FROM daily_pnl WHERE trade_date>? ORDER BY trade_date", (period[1],)).fetchall()
    for r in daily_rows:
        month = r["trade_date"][:7]
        item = monthly[month][r["account_name"]]
        item[r["segment"]] += _num(r["net_pnl"] if r["net_pnl"] is not None else r["gross_pnl"])
        item["count"] += 0
    if not monthly:
        return "Monthly trade-level P&L is not available in the imported Zerodha statements. Upload dated tradebooks to generate monthly account-wise results."
    report_end = max([period[1]] + [r["trade_date"] for r in daily_rows])
    lines = ["FINANDATA | MONTHLY REALISED P&L", f"Report period: {period[0]} to {report_end}",
             "Imported trade rows are gross where charges were only period-level; daily Upstox rows are net, Zerodha daily rows may be gross/incomplete.", ""]
    for month in sorted(monthly):
        lines.append(month)
        combined_options = combined_equity = 0.0
        for account_name, v in sorted(monthly[month].items()):
            combined_options += v["OPTIONS"]
            combined_equity += v["EQUITY"]
            lines.append(f"  {account_name} | Options: {_fmt(v['OPTIONS'])} | Equity: {_fmt(v['EQUITY'])} | Trades: {v['count']}")
        lines.append(f"  Combined available | Options: {_fmt(combined_options)} | Equity: {_fmt(combined_equity)}")
    missing = [r["account_name"] for r in rows if not r["monthly_detail_available"]]
    if missing:
        lines += ["", "Monthly detail not supplied for: " + ", ".join(sorted(set(missing))) + ". Upload dated tradebooks for full three-account monthly totals."]
    if daily_rows:
        lines += ["", "Daily P&L additions include broker-reported realised amounts. Zerodha delivery equity and charges may be incomplete."]
    return "\n".join(lines)


def equity_style_report(db_path: str, style: str):
    rows = _reports(db_path)
    if not rows:
        return performance_report(db_path)
    period = sorted({(r["period_start"], r["period_end"]) for r in rows})[-1]
    with _db(db_path) as c:
        data = c.execute("""SELECT t.account_id,r.account_name,SUM(t.gross_pnl) pnl,COUNT(*) trades
            FROM pnl_trades t JOIN pnl_reports r ON r.account_id=t.account_id AND r.segment=t.segment
            WHERE t.segment='EQUITY' AND t.holding_days IS NOT NULL
            AND t.period_start=? AND t.period_end=? AND r.period_start=? AND r.period_end=?
            AND t.holding_days """ + ("= 0" if style == "INTRADAY" else "> 0") + " GROUP BY t.account_id,r.account_name", period + period).fetchall()
    lines = [f"FINANDATA | EQUITY {style} PERFORMANCE", f"Period: {period[0]} to {period[1]}",
             "Gross trade P&L before period-level charges."]
    if not data:
        return "No detailed equity trade rows available to classify delivery/intraday. Upload Upstox detailed realized P&L or broker tradebook reports."
    total = 0.0
    for r in data:
        total += float(r["pnl"] or 0)
        lines.append(f"{r['account_name']}: {_fmt(r['pnl'])} | Trades: {r['trades']}")
    lines.append(f"\nAvailable-account gross {style.lower()} P&L: {_fmt(total)}")
    lines.append("Zerodha account is excluded from this split until its dated tradebook is imported.")
    return "\n".join(lines)


def import_instructions():
    return ("FINANDATA HISTORICAL P&L IMPORT\n"
            "Upload the broker-generated XLSX files directly into this Telegram chat, one at a time.\n\n"
            "Required files for the current 01-Apr-2026 to 30-Nov-2026 period:\n"
            "1. Upstox Rakesh: Realized P&L Equity XLSX\n"
            "2. Upstox Rakesh: Realized P&L F&O XLSX\n"
            "3. Upstox Yash: Realized P&L Equity XLSX\n"
            "4. Upstox Yash: Realized P&L F&O XLSX\n"
            "5. Zerodha Manisha: Equity P&L Statement XLSX\n"
            "6. Zerodha Manisha: F&O P&L Statement XLSX\n\n"
            "The bot identifies account and segment from report contents. Do not send API keys, passwords or OTPs.")
