import unittest
import numpy as np
from scripts import audit_small_capacity_cohort as c
from scripts import study_small_capacity_signals as s


EARLY = "2026-09-03"
LATE = "2026-11-27"
DATES = {"earlier":[EARLY],"later":[LATE]}


class CohortTests(unittest.TestCase):
    def test_excludes_names_missing_in_later_window(self):
        a = np.full((375,5),100.)
        panel={"NSE_EQ:1":{EARLY:a,LATE:a},
               "NSE_EQ:2":{EARLY:a}}
        cov, days=c.coverage(panel,DATES)
        self.assertEqual(c.select_common(cov),["NSE_EQ:1"])
        self.assertEqual(days["earlier"][EARLY]["mean_eligible_names"],2)
        self.assertEqual(days["later"][LATE]["mean_eligible_names"],1)
        self.assertEqual(cov["NSE_EQ:2"]["later"]["fraction"],0)

    def test_formation_not_future_outcome(self):
        a = np.full((375,5),100.)
        a[32,0]=np.nan
        self.assertTrue(c.formation_available(a,15))
        a[14,3]=np.nan
        self.assertFalse(c.formation_available(a,15))

    def test_full_cohort_required_at_decision(self):
        a=np.full((375,5),100.)
        panel={f"NSE_EQ:{i}":{EARLY:a.copy()} for i in range(10)}
        panel["NSE_EQ:0"][EARLY][15,3]=99
        panel["NSE_EQ:1"][EARLY][14,3]=np.nan
        r=s.study(panel,[EARLY],min_peers=10)["residual_reversion_15m"]
        self.assertGreater(r["counts"].get("insufficient_formation",0),0)
        self.assertEqual(r["outcomes"],[])

    def test_all_controls_required(self):
        a=np.full((375,5),100.)
        panel={f"NSE_EQ:{i}":{EARLY:a.copy()} for i in range(10)}
        panel["NSE_EQ:0"][EARLY][15,3]=99
        panel["NSE_EQ:1"][EARLY][32,0]=np.nan
        r=s.study(panel,[EARLY],min_peers=10)["residual_reversion_15m"]
        self.assertEqual(r["counts"].get("insufficient_control_outcomes"),1)
        self.assertEqual(r["outcomes"],[])

    def test_coverage_threshold(self):
        cov={"a":{"earlier":{"fraction":.90},"later":{"fraction":.90}},
             "b":{"earlier":{"fraction":.99},"later":{"fraction":.89}}}
        self.assertEqual(c.select_common(cov),["a"])


if __name__=="__main__":
    unittest.main()
