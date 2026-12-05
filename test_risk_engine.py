import os, tempfile, unittest
import risk_engine

class RiskEngineTests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix='.db')
        os.close(fd)
        risk_engine.init_db(self.path)

    def tearDown(self):
        try: os.remove(self.path)
        except OSError: pass

    def test_defaults_daily_limit_unconfigured_and_drawdown_five(self):
        self.assertIsNone(risk_engine.setting(self.path, 'max_daily_loss_combined'))
        self.assertEqual(risk_engine.setting(self.path, 'max_drawdown_pct'), '5')

    def test_trade_lock_blocks_new_trades(self):
        risk_engine.set_setting(self.path, 'risk_lock', '1')
        with self.assertRaises(risk_engine.RiskError):
            risk_engine.assert_trade_allowed(self.path)

    def test_combined_daily_loss_breach(self):
        risk_engine.configure_daily_limit(self.path, 'COMBINED', 10000)
        snap = {'combined': {'total_daily': -10001, 'coverage': True, 'drawdown_pct': None},
                'accounts': {}}
        result = risk_engine.evaluate(self.path, snap)
        self.assertEqual(result['breaches'][0]['type'], 'DAILY_LOSS')

    def test_drawdown_breach(self):
        snap = {'combined': {'total_daily': -1, 'coverage': True, 'drawdown_pct': 5.1},
                'accounts': {}}
        result = risk_engine.evaluate(self.path, snap)
        self.assertTrue(any(x['type'] == 'PORTFOLIO_DRAWDOWN' for x in result['breaches']))

    def test_incomplete_data_is_not_zero(self):
        rows = {'MASTER': None, 'UPSTOX': [], 'ZERODHA': []}
        snap = risk_engine.collect_snapshot(self.path, rows)
        self.assertIsNone(snap['accounts']['MASTER']['total_daily'])
        self.assertFalse(snap['combined']['coverage'])
        self.assertIsNone(snap['combined']['total_daily'])

    def test_unrealised_requires_explicit_broker_field(self):
        self.assertIsNone(risk_engine._position_unrealised([{'pnl': -500}]))
        self.assertEqual(risk_engine._position_unrealised([{'unrealised': -500}]), -500)

if __name__ == '__main__':
    unittest.main()
