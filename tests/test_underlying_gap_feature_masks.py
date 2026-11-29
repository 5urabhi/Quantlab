import unittest
import numpy as np
from scripts import audit_banknifty_underlying as a

class GapFeatureTests(unittest.TestCase):
    def test_real_outage_pattern_and_close(self):
        for identity,day,ranges in ((a.TARGET,"2022-03-07",[(39,43),(55,101)]),
                                    ("NSE_EQ:1333","2026-11-26",[(63,64),(360,375)]),
                                    (a.TARGET,"2023-01-03",[(374,375)])):
            c=100+np.arange(375)*.01
            bars=np.column_stack((c,c+.1,c-.1,c,np.ones(375)))
            for left,right in ranges:bars[left:right]=np.nan
            rows=[{"session":day,"state":"partial"}]
            result=a.verify_gap_masks(identity,{day:bars},rows)
            self.assertEqual(result["state"],"pass",result["failures"])
            self.assertEqual(result["checked_partial_sessions"],1)
            self.assertGreater(result["label_mask_checks"],0)

    def test_complete_and_missing_sessions_not_mislabeled_partial(self):
        result=a.verify_gap_masks(a.TARGET,{},[{"session":"2022-03-07","state":"missing"}])
        self.assertEqual(result["checked_partial_sessions"],0)
