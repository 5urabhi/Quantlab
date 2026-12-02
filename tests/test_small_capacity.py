import unittest
import numpy as np
from scripts import benchmark_small_capacity as b


DAY = "2026-11-27"


def panel():
    a = np.full((375, 5), 100.)
    c = a.copy()
    a[15:, :4] = 99.
    return {"NSE_EQ:1": {DAY: a}, "NSE_EQ:2": {DAY: c}}


class SmallCapacityTests(unittest.TestCase):
    def test_future_changes_do_not_change_decision(self):
        p = panel()
        old = b.signals(p, DAY, 15, 15, 2)
        p["NSE_EQ:1"][DAY][16:, 3] = 200
        self.assertEqual(old, b.signals(p, DAY, 15, 15, 2))
        self.assertEqual(b.choose(old, "residual_reversion", 40)[0], "NSE_EQ:1")

    def test_missing_formation_not_filled(self):
        p = panel()
        p["NSE_EQ:1"][DAY][3, 3] = np.nan
        self.assertEqual(b.signals(p, DAY, 15, 15, 2), {})

    def test_fixed_cost_and_slippage(self):
        p = panel()
        r = b.simulate(p, [DAY], policy="residual_reversion",
                       slippage_bps=0, min_peers=2)
        self.assertEqual(r["counts"]["resolved"], 1)
        self.assertEqual(r["resolved_net"], -60)
        self.assertEqual(r["trades"][0]["entry_minute"], 17)
        self.assertEqual(r["trades"][0]["exit_minute"], 32)
        s = b.simulate(p, [DAY], policy="residual_reversion",
                       slippage_bps=10, min_peers=2)
        self.assertLess(s["resolved_net"], r["resolved_net"])

    def test_unresolved_exit_blocks(self):
        p = panel()
        p["NSE_EQ:1"][DAY][32, 0] = np.nan
        r = b.simulate(p, [DAY], policy="residual_reversion",
                       slippage_bps=0, min_peers=2)
        self.assertEqual(r["state"], "blocked_unresolved_exit")
        self.assertEqual(r["counts"]["unresolved_exit"], 1)
        self.assertEqual(r["trades"][0]["state"], "unresolved_exit")

    def test_entry_gap_cannot_resize(self):
        p = panel()
        p["NSE_EQ:1"][DAY][17, 0] = 300
        r = b.simulate(p, [DAY], policy="residual_reversion",
                       slippage_bps=0, min_peers=2)
        self.assertEqual(r["counts"]["entry_budget_exceeded"], 1)
        self.assertEqual(len(r["trades"]), 0)

    def test_no_trade_is_valid(self):
        r = b.simulate(panel(), [DAY], policy="residual_reversion",
                       slippage_bps=0, min_peers=2, threshold=1000)
        self.assertEqual(r["trades"], [])
        self.assertEqual(r["realized_equity"], 100000)


if __name__ == "__main__":
    unittest.main()
