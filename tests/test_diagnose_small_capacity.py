import unittest
from scripts.diagnose_small_capacity import diagnose


class DiagnosticTests(unittest.TestCase):
    def test_decomposition(self):
        trade={"state":"resolved","identity":"NSE_EQ:1","buy":100.1,
               "sell":101.898,"shares":10,"net":-42.02}
        run={"state":"complete_proxy","slippage_bps_per_side":10,
             "trades":[trade],"counts":{"resolved":1},"resolved_net":-42.02}
        r=diagnose(run,60)
        self.assertEqual(r["mean_raw_gross"],20)
        self.assertEqual(r["mean_slippage_cost"],2.02)
        self.assertEqual(r["mean_net"],-42.02)
        self.assertEqual(r["positive_raw_gross"],1)
        self.assertEqual(r["positive_net"],0)

    def test_unresolved_not_imputed(self):
        trade={"state":"unresolved_exit","identity":"NSE_EQ:1"}
        run={"state":"blocked_unresolved_exit","slippage_bps_per_side":5,
             "trades":[trade],"counts":{"unresolved_exit":1},"resolved_net":0}
        r=diagnose(run,60)
        self.assertEqual(r["unresolved"],[trade])
        self.assertIsNone(r["mean_net"])

    def test_inconsistent_net_rejected(self):
        trade={"state":"resolved","identity":"NSE_EQ:1","buy":100,
               "sell":101,"shares":10,"net":100}
        run={"state":"complete_proxy","slippage_bps_per_side":0,
             "trades":[trade],"counts":{"resolved":1},"resolved_net":100}
        with self.assertRaises(ValueError):
            diagnose(run,60)


if __name__=="__main__":
    unittest.main()
