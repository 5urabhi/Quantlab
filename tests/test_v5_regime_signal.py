from datetime import date,timedelta
from unittest import TestCase

import numpy as np
from threadpoolctl import threadpool_limits

from scripts import benchmark_v5_regime_signal as screen
from scripts import benchmark_market_dynamics as d
import test_banknifty_custom_v5_diagnostics as fixtures


class RegimeSignalTests(TestCase):
    def test_earlier_walk_forward_score_windows_are_disjoint(self):
        training=[str(date(2022,1,1)+timedelta(days=i)) for i in range(900)]
        folds=screen.folds(training)
        self.assertEqual(len(folds),3)
        all_scores=[]
        for fold in folds:
            self.assertEqual(len(fold["calibration"]),20)
            self.assertEqual(len(fold["score"]),40)
            self.assertLess(max(fold["fit"]),min(fold["calibration"]))
            self.assertLess(max(fold["calibration"]),min(fold["score"]))
            all_scores.extend(fold["score"])
        self.assertEqual(len(set(all_scores)),120)
        self.assertFalse(set(all_scores)&set(training[-80:]))

    def test_causal_volatility_floor_and_completed_bar_units(self):
        data=fixtures.LearningDiagnosticDataTests.example_data()
        raw=np.zeros_like(data["blocks"]["A"])
        raw[1,4*14+3]=.10  # last completed close is ten bps higher
        data["blocks"]["A"]=raw
        vol=screen.causal_volatility(data)
        self.assertEqual(vol[0],1.)
        self.assertAlmostEqual(vol[1],10000*np.log1p(.001)/np.sqrt(14),places=6)
        data["targets"][:]=1000.
        np.testing.assert_array_equal(vol,screen.causal_volatility(data))

    def test_fit_only_normalization_and_regime_thresholds(self):
        rng=np.random.default_rng(42)
        x=rng.normal(size=(100,4)).astype(np.float32)
        x[:80,3]=np.nan
        vol=rng.uniform(1,5,100)
        rows=np.arange(80)
        a,b,regime,fit=screen.fit_features(x,vol,rows)
        self.assertEqual(fit["columns_kept"],[0,1,2])
        x[80:]+=200.
        vol[80:]=200.
        aa,bb,rr,fit2=screen.fit_features(x,vol,rows)
        self.assertEqual(fit,fit2)
        np.testing.assert_array_equal(a[:80],aa[:80])
        np.testing.assert_array_equal(b[:80],bb[:80])
        np.testing.assert_array_equal(regime[:80],rr[:80])
        self.assertTrue((rr[80:]==2).all())

    @staticmethod
    def example_data():
        data=fixtures.LearningDiagnosticDataTests.example_data()
        rng=np.random.default_rng(42)
        n=len(data["days"])
        data["names"]["B"]=list(screen.B_NAMES)
        data["blocks"]["B"]=rng.normal(0,.1,(n,len(screen.B_NAMES))).astype(np.float32)
        data["names"]["E"]=["INDEX:NIFTY50_return_5m_pct","INDEX:NIFTY50_observed"]
        return data

    def test_design_uses_real_schema_and_masks_inactive_bank(self):
        self.assertTrue(set(screen.B_NAMES)<=set(d.ASSET_FIELDS))
        data=self.example_data()
        # Fixture's first bank is x. Only its first row is inactive.
        data["blocks"]["C"][0,8]=0.
        x,names=screen.design(data)
        self.assertTrue(np.isnan(x[0,names.index("x:return_5m")]))
        self.assertTrue(np.isfinite(x[1,names.index("x:return_5m")]))
        self.assertNotIn("INDEX:NIFTY50_observed",names)
        self.assertEqual(x.shape[1],len(set(names)))
        archive=screen.NoGlobalArchive()
        a,b,c,e=archive.features("2024-01-02",np.arange(5))
        self.assertEqual(a.shape,(d.MINUTES,0))
        self.assertFalse(b.any())
        self.assertFalse(e)
        self.assertEqual(len(c),0)

    def test_all_candidates_score_identical_rows_and_ignore_score_labels(self):
        data=self.example_data()
        dates=np.unique(data["days"]).tolist()
        split={"fit":dates[:100],"calibration":dates[100:120],"score":dates[120:]}
        x,_=screen.design(data)
        vol=screen.causal_volatility(data)
        with threadpool_limits(limits=1):
            report,(rows,p,prior)=screen.score_one(data,0,x,vol,split)
            self.assertEqual(set(report["models"]),set(screen.ARMS))
            self.assertEqual(len(rows),80)
            self.assertTrue(np.isin(data["days"][rows],split["score"]).all())
            self.assertTrue(all(r["sign"]["rows"]==80 for r in report["models"].values()))
            self.assertTrue(all(np.isfinite(v).all() for v in p.values()))
            self.assertEqual(report["paired"]["scaled_minus_raw"]["days"],40)
            for name in ("raw_return","scaled_return","recent_scaled_return"):
                self.assertEqual(report["models"][name]["all_observed_returns"]["rows"],120)
            # Invert held-out material labels, leaving material eligibility
            # unchanged. No fitted coefficients or probabilities may change.
            data["classes_by_horizon"][rows,0]=2-data["classes_by_horizon"][rows,0]
            data["targets"][rows,0,0]*=-1
            _,(r2,p2,prior2)=screen.score_one(data,0,x,vol,split)
        np.testing.assert_array_equal(rows,r2)
        np.testing.assert_array_equal(prior,prior2)
        for name in p:np.testing.assert_array_equal(p[name],p2[name])
