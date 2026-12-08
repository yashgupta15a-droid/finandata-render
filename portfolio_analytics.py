"""Position-level option Greek aggregation and conservative stress scenarios.

All outputs are estimates based on per-contract broker/option-chain Greeks.
Position quantities are signed net quantities (long positive, short negative).
"""
from __future__ import annotations

GREEK_KEYS = ("delta", "gamma", "vega", "theta")


def _number(value):
    try:
        if value is None or value == "":
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def _quantity(row):
    for key in ("quantity", "net_quantity", "net_qty"):
        if key in row and row.get(key) is not None:
            return _number(row.get(key)) or 0.0
    return 0.0


def _symbol(row):
    return str(row.get("trading_symbol") or row.get("tradingsymbol") or row.get("symbol") or "").upper()


def _is_option(row):
    sym = _symbol(row)
    exchange = str(row.get("exchange") or row.get("exchange_segment") or "").upper()
    instrument_type = str(row.get("instrument_type") or row.get("instrument_type_name") or "").upper()
    return (exchange in ("NFO", "NSE_FO", "NSEFO") and bool(sym)) or instrument_type in ("CE", "PE", "OPTIDX", "OPTSTK") or (sym.startswith("NIFTY") and sym.endswith(("CE", "PE")))


def _direct_greeks(row):
    for key in ("option_greeks", "greeks"):
        value = row.get(key)
        if isinstance(value, dict):
            return {g: _number(value.get(g)) for g in GREEK_KEYS}
    # Some normalized feeds flatten Greeks onto the position row.
    if any(row.get(g) is not None for g in GREEK_KEYS):
        return {g: _number(row.get(g)) for g in GREEK_KEYS}
    return None


def _lookup_greeks(row, lookup):
    direct = _direct_greeks(row)
    if direct and all(direct.get(g) is not None for g in GREEK_KEYS):
        return direct
    keys = [row.get("instrument_key"), row.get("instrument_token"),
            row.get("tradingsymbol"), row.get("trading_symbol"), row.get("symbol"),
            row.get("_nifty_contract_identity")]
    if not row.get("_nifty_contract_identity"):
        try:
            identity = None
            import copy_trading
            for field in ("trading_symbol", "tradingsymbol", "symbol"):
                identity = copy_trading._nifty_contract_identity(row.get(field))
                if identity:
                    break
            if identity:
                keys.append(identity)
        except Exception:
            pass
    for key in keys:
        if key is None:
            continue
        found = lookup.get(key)
        if found is None:
            found = lookup.get(str(key))
        if isinstance(found, dict):
            return {g: _number(found.get(g)) for g in GREEK_KEYS}
    return direct


def analyse_positions(rows, greek_lookup=None):
    """Return enriched positions and per-Greek aggregates; unknowns stay unknown."""
    greek_lookup = greek_lookup or {}
    enriched = []
    totals = {g: 0.0 for g in GREEK_KEYS}
    missing_by_greek = {g: [] for g in GREEK_KEYS}
    option_count = 0
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        qty = _quantity(row)
        if qty == 0:
            continue
        item = dict(row)
        item["_quantity"] = qty
        if _is_option(row):
            option_count += 1
            greeks = _lookup_greeks(row, greek_lookup)
            item["_greeks"] = greeks
            label = _symbol(row) or str(row.get("instrument_key") or "Unknown option")
            for greek in GREEK_KEYS:
                value = _number(greeks.get(greek)) if isinstance(greeks, dict) else None
                if value is None:
                    missing_by_greek[greek].append(label)
                else:
                    totals[greek] += qty * value
        else:
            item["_greeks"] = None
        enriched.append(item)
    completeness = {g: not missing_by_greek[g] for g in GREEK_KEYS}
    for greek in GREEK_KEYS:
        if not completeness[greek]:
            totals[greek] = None
    missing = sorted({name for values in missing_by_greek.values() for name in values})
    return {
        "positions": enriched,
        "greeks": totals,
        "greeks_complete": all(completeness.values()),
        "greek_complete_by_key": completeness,
        "option_positions": option_count,
        "missing_greeks": missing,
        "missing_by_greek": missing_by_greek,
    }


def stress_scenarios(greeks, spot_moves=(-200.0, 200.0), iv_moves=(-2.0, 2.0), theta_days=1.0):
    """First/second-order scenario estimates, using IV moves in vol percentage points."""
    required = ("delta", "gamma", "vega", "theta")
    if not isinstance(greeks, dict) or any(_number(greeks.get(k)) is None for k in required):
        raise ValueError("Complete Delta, Gamma, Vega and Theta are required for stress estimates.")
    d, g, v, t = (float(greeks[k]) for k in required)
    out = []
    for move in spot_moves:
        pnl = d * move + 0.5 * g * move * move
        out.append({"scenario": f"NIFTY {move:+.0f} points; IV unchanged", "estimated_pnl": pnl})
    for move in iv_moves:
        pnl = v * move
        out.append({"scenario": f"Implied volatility {move:+.1f} vol points; spot unchanged", "estimated_pnl": pnl})
    out.append({"scenario": f"One day theta decay; spot and IV unchanged", "estimated_pnl": t * theta_days})
    return out
