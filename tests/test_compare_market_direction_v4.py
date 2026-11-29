import unittest
from scripts.compare_market_direction_v4 import pair

class PairedComparisonTests(unittest.TestCase):
    def test_equal_day_weight_and_common_support(self):
        a=("2026-11-23","a","b","c","5")
        b=("2026-11-24","a","b","c","5")
        c=("2026-11-24","d","e","f","5")
        d=("2026-11-25","a","b","c","5")
        old={x:(True,True,1,10.,.5,.5) for x in (a,b,c)}
        new={x:(True,True,1,10.,p,p) for x,p in ((a,1.),(b,.5),(c,.5),(d,.5))}
        result=pair(old,new)
        self.assertEqual(result["new_only"],1)
        self.assertAlmostEqual(result["macro_baseline_brier"],.25)
        self.assertAlmostEqual(result["macro_new_brier"],.125)
    def test_changed_outcome_blocks(self):
        key=("2026-11-23","a","b","c","5")
        with self.assertRaisesRegex(ValueError,"Changed observed outcomes"):
            pair({key:(True,True,1,10.,.5,.5)},{key:(True,True,-1,-10.,.5,.5)})
