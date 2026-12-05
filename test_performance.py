import io
import os
import tempfile
import unittest
from unittest.mock import patch

from openpyxl import Workbook

import performance


class PerformanceImportTests(unittest.TestCase):
    def make_zerodha_equity_report(self):
        wb = Workbook()
        ws = wb.active
        ws.title = "Equity"
        ws["B7"] = "Client ID"
        ws["C7"] = "ES1839"
        ws["B11"] = "P&L Statement for Equity from 2026-04-01 to 2026-11-30"
        ws["B15"] = "Charges"
        ws["C15"] = 100.0
        ws["B16"] = "Other Credit & Debit"
        ws["C16"] = -10.0
        ws["B17"] = "Realized P&L"
        ws["C17"] = 1000.0
        ws["B18"] = "Unrealized P&L"
        ws["C18"] = -5000.0
        stream = io.BytesIO()
        wb.save(stream)
        return stream.getvalue()

    def test_zerodha_net_excludes_unrealised(self):
        report = performance.parse_report_xlsx(self.make_zerodha_equity_report(), "zerodha.xlsx")
        self.assertEqual(report["account_id"], "ES1839")
        self.assertAlmostEqual(report["net_pnl"], 890.0)
        self.assertAlmostEqual(report["unrealised_pnl"], -5000.0)

    def test_import_is_repeatable(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = os.path.join(td, "performance.db")
            performance.init_db(db_path)
            payload = self.make_zerodha_equity_report()
            performance.import_report(db_path, payload, "zerodha.xlsx")
            performance.import_report(db_path, payload, "zerodha.xlsx")
            with performance._db(db_path) as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM pnl_reports").fetchone()[0], 1)

    def test_daily_rows_are_idempotent_and_keep_unrealised_out(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = os.path.join(td, "performance.db")
            performance.init_db(db_path)
            performance._save_daily_row(db_path, "53CXHB", "Rakesh Gupta", "UPSTOX",
                "2026-12-07", "OPTIONS", 1200.0, 100.0, 1100.0, "COMPLETE",
                "charges included", "test")
            # Simulate a retry of the scheduler: same account/date/segment is replaced.
            performance._save_daily_row(db_path, "53CXHB", "Rakesh Gupta", "UPSTOX",
                "2026-12-07", "OPTIONS", 1200.0, 100.0, 1100.0, "COMPLETE",
                "charges included", "test")
            with performance._db(db_path) as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM daily_pnl").fetchone()[0], 1)
            text = performance.daily_pnl_report(db_path, "2026-12-07")
            self.assertIn("₹1,100.00", text)
            self.assertIn("Unrealised P&L is excluded", text)

    def test_daily_sync_fetches_two_upstox_accounts_and_zerodha_read_only(self):
        import copy_trading
        with tempfile.TemporaryDirectory() as td:
            db_path = os.path.join(td, "performance.db")
            performance.init_db(db_path)
            def fake_api(method, url, headers, params=None):
                if "profit-loss/metadata" in url:
                    return {"page_size_limit": 5000, "trades_count": 1}
                if "profit-loss/data" in url:
                    return [{"buy_amount": 1000.0, "sell_amount": 1300.0}]
                if "profit-loss/charges" in url:
                    return {"charges_breakdown": {"total": 10.0}}
                if "portfolio/positions" in url:
                    return {"day": [
                        {"exchange": "NFO", "tradingsymbol": "NIFTY26DEC25000CE", "realised": 50.0, "unrealised": 999.0},
                        {"exchange": "NSE", "tradingsymbol": "ABC", "realised": 25.0, "unrealised": -500.0},
                    ]}
                raise AssertionError(url)
            with patch.object(copy_trading, "MASTER_TOKEN", "master-token"), \
                 patch.object(copy_trading, "UPSTOX_FOLLOWER_TOKEN", "follower-token"), \
                 patch.object(copy_trading, "KITE_API_KEY", "kite-key"), \
                 patch.object(copy_trading, "KITE_ACCESS_TOKEN", "kite-token"), \
                 patch.object(performance, "_api_json", side_effect=fake_api):
                result = performance.sync_daily_realised_pnl(db_path, "2026-12-07")
            self.assertTrue(any("Rakesh Gupta OPTIONS" in x for x in result))
            with performance._db(db_path) as conn:
                up = conn.execute("SELECT net_pnl FROM daily_pnl WHERE account_id='53CXHB' AND segment='OPTIONS'").fetchone()
                zopt = conn.execute("SELECT gross_pnl,net_pnl FROM daily_pnl WHERE account_id='ES1839' AND segment='OPTIONS'").fetchone()
                zeq = conn.execute("SELECT gross_pnl,net_pnl FROM daily_pnl WHERE account_id='ES1839' AND segment='EQUITY'").fetchone()
            self.assertAlmostEqual(up["net_pnl"], 290.0)
            self.assertAlmostEqual(zopt["gross_pnl"], 50.0)
            self.assertIsNone(zopt["net_pnl"])
            self.assertAlmostEqual(zeq["gross_pnl"], 25.0)
            self.assertIsNone(zeq["net_pnl"])

    def test_performance_report_appends_daily_rows_after_imported_period(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = os.path.join(td, "performance.db")
            performance.init_db(db_path)
            with performance._db(db_path) as conn:
                conn.execute("""INSERT INTO pnl_reports(account_id,account_name,broker,segment,period_start,period_end,
                    gross_pnl,net_pnl,charges,other_adjustments,unrealised_pnl,monthly_detail_available,
                    trade_detail_available,source_file,imported_at)
                    VALUES('53CXHB','Rakesh Gupta','UPSTOX','OPTIONS','2026-04-01','2026-11-30',1000,900,100,0,0,0,0,'baseline.xlsx','now')""")
            performance._save_daily_row(db_path, "53CXHB", "Rakesh Gupta", "UPSTOX",
                "2026-12-07", "OPTIONS", 200.0, 20.0, 180.0, "COMPLETE", "daily", "test")
            report = performance.performance_report(db_path)
            self.assertIn("Period: 2026-04-01 to 2026-12-07", report)
            self.assertIn("₹1,080.00", report)


if __name__ == "__main__":
    unittest.main()
