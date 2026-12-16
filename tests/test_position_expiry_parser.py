"""Focused regression tests for _parse_option_position symbol parsing.

Run from the repository root with:
    python tests/test_position_expiry_parser.py
The function is extracted from web_ui.py's AST to avoid initializing broker clients.
"""
import ast
import calendar
import re
from datetime import date, datetime, timedelta
from pathlib import Path

source = Path(__file__).resolve().parents[1] / "web_ui.py"
tree = ast.parse(source.read_text(encoding="utf-8"))
function = next(node for node in tree.body
                if isinstance(node, ast.FunctionDef) and node.name == "_parse_option_position")
namespace = {"re": re, "date": date, "datetime": datetime,
             "timedelta": timedelta, "calendar": calendar}
exec(compile(ast.Module(body=[function], type_ignores=[]), str(source), "exec"), namespace)
parse_position = namespace["_parse_option_position"]

cases = {
    "NIFTY26DEC25300PE": ("2026-12-29", 25300.0, "PE"),
    "NIFTY26DEC26350CE": ("2026-12-29", 26350.0, "CE"),
    "NIFTY26DEC26500CE": ("2026-12-29", 26500.0, "CE"),
    "NIFTY26DEC2925300PE": ("2026-12-29", 25300.0, "PE"),
    "NIFTY26D2224500PE": ("2026-12-22", 24500.0, "PE"),
    "NIFTY26D2227200CE": ("2026-12-22", 27200.0, "CE"),
    "NIFTY26D2424700PE": ("2026-12-24", 24700.0, "PE"),
}

for symbol, expected in cases.items():
    parsed = parse_position({"trading_symbol": symbol, "quantity": -65, "average_price": 10})
    assert parsed is not None, f"Could not parse {symbol}"
    actual = (parsed["expiry"], parsed["strike"], parsed["type"])
    assert actual == expected, f"{symbol}: expected {expected}, got {actual}"
    print(f"PASS {symbol}: expiry={actual[0]}, strike={actual[1]:g}, type={actual[2]}")

print(f"\n{len(cases)} expiry parser regression tests passed.")
