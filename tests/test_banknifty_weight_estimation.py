from unittest import TestCase
import numpy as np
from workstation_api import banknifty_weight_estimation as e

class ExposureEstimationTests(TestCase):
    def test_complete_blocks_no_gaps_or_post_close(self):
        bars={i:(100,102,99,101,10) for i in range(15)}
        del bars[3]
        x=e.block_returns(bars,limit=10)
        self.assertTrue(np.isnan(x[0]))
        self.assertAlmostEqual(x[1],100)
        self.assertTrue(np.isnan(x[2:]).all())
    def test_recovers_known_long_only_unit_sum(self):
        rng=np.random.default_rng(42);x=rng.normal(0,5,(500,5))
        true=np.array([.4,.25,.2,.1,.05]);y=x@true
        fitted,diag=e.fit(x,y)
        np.testing.assert_allclose(fitted,true,atol=.002)
        self.assertGreaterEqual(min(fitted),0)
        self.assertAlmostEqual(sum(fitted),1)
        self.assertLess(diag["prior_fit_rmse_bps"],diag["prior_equal_weight_rmse_bps"])
    def test_no_same_day_or_future_leakage_and_membership_reset(self):
        rng=np.random.default_rng(24)
        days=[f"2026-01-{i:02d}" for i in range(1,15)]
        members={s:s for s in "ABCDE"}
        membership={d:members.copy() for d in days}
        assets={s:rng.normal(0,5,(len(days),75)) for s in members}
        index=sum(assets.values())/5
        before,_=e.estimate(days,membership,index,assets,min_days=3)
        changed=index.copy();changed[7:]*=-20
        after,_=e.estimate(days,membership,changed,assets,min_days=3)
        self.assertEqual(before[days[7]],after[days[7]])
        self.assertLess(before[days[7]]["fit_through"],days[7])
        membership[days[7]]={**members,"A":"F"}
        reset,_=e.estimate(days,membership,index,assets,min_days=3)
        self.assertNotIn(days[7],reset);self.assertNotIn(days[8],reset)
    def test_official_comparison_never_fits(self):
        estimates={"2026-10-30":{"fit_through":"2026-10-29","weights_pct":dict.fromkeys("ABCDE",20.)}}
        r=e.compare_month_ends(estimates,[{"snapshot_date":"2026-10-30","weights_pct":dict.fromkeys("ABCDE",20.)}])
        self.assertEqual(r["matched_month_ends"],1)
        self.assertEqual(r["mean_month_end_mae_pp"],0)
        self.assertFalse(r["official_weights_used_for_fitting"])
