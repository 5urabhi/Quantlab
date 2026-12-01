import unittest
import numpy as np
from scripts import study_small_capacity_signals as s


DAY = "2026-09-03"
TARGET = "NSE_EQ:5097"


def panel():
    base = np.full((375, 5), 100.)
    result = {f"NSE_EQ:{i}": {DAY: base.copy()} for i in range(1,11)}
    a = base.copy()
    a[15, :4] = 99.
    a[32, 0] = 102.
    result[TARGET] = {DAY: a}
    return result


class SignalStudyTests(unittest.TestCase):
    def test_common_schedule(self):
        times = list(s.schedule())
        self.assertTrue(times)
        self.assertTrue(all(t+1+s.ENTRY_DELAY+max(s.HORIZONS)<=s.CUTOFF for t in times))
        self.assertGreater(times[-1]+15+1+s.ENTRY_DELAY+max(s.HORIZONS),s.CUTOFF)

    def test_matched_control_and_delay(self):
        r = s.study(panel(), [DAY])
        outcome = r["residual_reversion_15m"]["outcomes"][0]
        self.assertEqual(outcome["identity"], TARGET)
        self.assertEqual(outcome["entry_minute"], 17)
        self.assertEqual(outcome["exit_minute"], 32)
        self.assertAlmostEqual(outcome["gross_bps"], 200)
        self.assertEqual(outcome["control_bps"], 0)
        self.assertAlmostEqual(outcome["excess_bps"], 200)
        self.assertEqual(r["residual_reversion_15m"]["counts"]["matched_outcomes"],1)
        self.assertEqual(r["residual_reversion_120m"]["counts"]["scheduled"],len(list(s.schedule())))

    def test_missing_selected_exit_not_replaced(self):
        p=panel()
        p[TARGET][DAY][32,0]=np.nan
        r=s.study(p,[DAY])["residual_reversion_15m"]
        self.assertEqual(r["counts"]["missing_selected_endpoint"],1)
        self.assertEqual(r["outcomes"],[])

    def test_missing_controls_reported(self):
        p=panel()
        for key in ("NSE_EQ:1","NSE_EQ:2","NSE_EQ:3"):
            p[key][DAY][32,0]=np.nan
        r=s.study(p,[DAY])["residual_reversion_15m"]
        self.assertEqual(r["counts"]["insufficient_control_outcomes"],1)
        self.assertEqual(r["outcomes"],[])

    def test_original_exit_audit(self):
        p=panel()
        p[TARGET][DAY][360:,0]=np.nan
        trade={"state":"unresolved_exit","day":DAY,"identity":TARGET,"planned_exit_minute":362}
        ref={"runs":{"a":{"earlier":{"trades":[trade,trade]}}}}
        r=s.audit_exits(ref,p,lambda identity,day:375)
        self.assertEqual(len(r),1)
        self.assertEqual(r[0]["last_observed_open_minute"],359)
        self.assertFalse(r[0]["planned_exit_observed"])
        self.assertEqual(r[0]["missing_before_15_00"],[])


if __name__=="__main__":
    unittest.main()
