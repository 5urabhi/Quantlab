import unittest
from datetime import date
from scripts.benchmark_small_capacity import window_fingerprint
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

    def test_interval_fingerprint_ignores_appends_but_detects_repairs(self):
        start,end=date(2026,9,1),date(2026,12,1)
        a=np.full((375,5),100.)
        a[1,0]=np.nan
        base={EARLY:a}
        h=window_fingerprint(base,start,end)
        self.assertEqual(h,window_fingerprint({**base,"2026-12-02":a},start,end))
        changed=a.copy()
        changed[1,0]=100.
        self.assertNotEqual(h,window_fingerprint({EARLY:changed},start,end))
        changed=a.copy()
        changed[5,4]=101.
        self.assertNotEqual(h,window_fingerprint({EARLY:changed},start,end))
        self.assertNotEqual(h,window_fingerprint({EARLY:a,LATE:a},start,end))
        self.assertNotEqual(h,window_fingerprint(base,start,date(2026,12,2)))
        self.assertTrue(np.isnan(a[1,0]))

    def test_fingerprint_canonicalizes_missing_and_signed_zero(self):
        start,end=date(2026,9,1),date(2026,12,1)
        a=np.array([[float("nan"),-0.0,100.,100.,0.]])
        b=a.copy()
        b[0,0]=np.array([0x7ff8000000000042],dtype=np.uint64).view(np.float64)[0]
        b[0,1]=0.
        self.assertEqual(window_fingerprint({EARLY:a},start,end),
                         window_fingerprint({EARLY:b},start,end))

    def test_revision_policy_never_equates_unknown_legacy_drift(self):
        old={"state":"verified","sha256":"a"}
        current={"state":"verified","sha256":"b","window_fingerprint_v1":"x"}
        self.assertEqual(c.compare_revision(old,current),"legacy_window_unknown")
        self.assertEqual(c.compare_revision({**old,"window_fingerprint_v1":"x"},current),"window_unchanged")
        self.assertEqual(c.compare_revision({**old,"window_fingerprint_v1":"y"},current),"window_changed")
        self.assertEqual(c.compare_revision(old,{**current,"sha256":"a"}),"whole_file_unchanged")
        self.assertEqual(c.compare_revision(old,{"state":"unverified"}),"unverified")
        self.assertEqual(c.compare_revision({**old,"window_fingerprint_v1":"y"},
                         {**current,"sha256":"a"}),"window_changed")

    def test_coverage_threshold(self):
        cov={"a":{"earlier":{"fraction":.90},"later":{"fraction":.90}},
             "b":{"earlier":{"fraction":.99},"later":{"fraction":.89}}}
        self.assertEqual(c.select_common(cov),["a"])


if __name__=="__main__":
    unittest.main()
