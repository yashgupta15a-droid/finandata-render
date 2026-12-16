import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import web_ui


def test_participant_report_parser_maps_fii_pro_and_client():
    csv_text = """Report title,,,,
Client Type,Future Index Long,Future Index Short,Future Stock Long,Future Stock Short,Option Index Call Long,Option Index Put Long,Option Index Call Short,Option Index Put Short
FII,100,80,10,20,200,150,180,100
PRO,90,110,20,30,80,70,100,90
CLIENT,120,95,40,30,160,140,120,130
DII,10,5,2,3,4,5,6,7
"""
    result = web_ui._parse_participant_csv(csv_text, "2026-12-16")
    assert {row["participant"] for row in result["rows"]} == {"FII", "PRO", "CLIENT"}
    fii = next(row for row in result["rows"] if row["participant"] == "FII")
    assert fii["future_index_net"] == 20
    assert fii["option_index_net_bias"] == -30
    client = next(row for row in result["rows"] if row["participant"] == "CLIENT")
    assert client["label"] == "Client / Retail proxy"


def test_market_intelligence_calculates_pcr_max_pain_and_oi_levels(monkeypatch):
    monkeypatch.setattr(web_ui, "_participant_report", lambda force=False: {"rows": [], "history": [], "report_date": None})
    monkeypatch.setattr(web_ui, "market_data", lambda symbol, interval, _: {
        "symbol": symbol, "ltp": 25000,
        "candles": [{"time": "2026-12-16T10:00:00+05:30", "open": 24900, "high": 25100, "low": 24850, "close": 25000}],
        "levels": {"pivot": 24900, "r1": 25100, "r2": 25200, "s1": 24700, "s2": 24600},
        "technicals": {"market_regime": "Bullish"}})
    monkeypatch.setattr(web_ui.option_desk, "expiries", lambda symbol: (symbol, "key", ["2026-12-24"], []))
    monkeypatch.setattr(web_ui, "customer_chain", lambda symbol, expiry, _: {
        "symbol": symbol, "expiry": expiry, "spot": 25000, "rows": [
            {"strike": 24900, "ce": {"oi": 100, "volume": 20, "oi_change": 10, "ltp": 50}, "pe": {"oi": 300, "volume": 30, "oi_change": 20, "ltp": 40}},
            {"strike": 25000, "ce": {"oi": 200, "volume": 40, "oi_change": None, "ltp": 30}, "pe": {"oi": 250, "volume": 45, "oi_change": None, "ltp": 35}},
            {"strike": 25100, "ce": {"oi": 400, "volume": 50, "oi_change": -15, "ltp": 20}, "pe": {"oi": 120, "volume": 25, "oi_change": -5, "ltp": 55}},
        ]})
    result = web_ui._market_intelligence_payload("NIFTY")
    assert result["option"]["call_oi"] == 700
    assert result["option"]["put_oi"] == 670
    assert round(result["option"]["pcr"], 3) == 0.957
    assert result["option"]["max_call_oi_strike"] == 25100
    assert result["option"]["support_by_put_oi"] == 24900
    assert result["option"]["resistance_by_call_oi"] == 25100


def test_sensex_is_a_supported_option_underlying():
    symbol, key = web_ui.option_desk._underlying("SENSEX")
    assert symbol == "SENSEX"
    assert key
