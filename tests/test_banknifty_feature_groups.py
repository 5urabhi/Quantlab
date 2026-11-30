from unittest import TestCase
from unittest.mock import patch
import numpy as np
from scripts import benchmark_banknifty_feature_groups as a


class FeatureGroupsTests(TestCase):
    def test_raw_completed_prefix_and_gap(self):
        raw=np.full((375,5),100.)
        ms=np.array([14,19,24])
        x,ok=a.raw_features(raw,ms)
        self.assertTrue(ok.all())
        raw[20:,:4]=200.
        z,_=a.raw_features(raw,ms)
        np.testing.assert_array_equal(x[:2],z[:2])
        raw[18,:4]=np.nan
        _,ok=a.raw_features(raw,ms)
        self.assertEqual(ok.tolist(),[True,False,False])

    def test_weighted_features_no_partial_renormalization(self):
        bank=np.ones((2,2,len(a.BANK_FIELDS)),float)
        bank[1,1,1]=np.nan
        out,ok=a.weight_block(bank,["x","y"],{"x","y"},{"x":60,"y":40},np.zeros((2,3)))
        self.assertEqual(ok.tolist(),[True,False])
        self.assertAlmostEqual(out[0,6+2],1.)
        self.assertTrue(np.isnan(out[1,6+2]))
        missing,ok=a.weight_block(bank,["x","y"],{"x","y"},{"x":60},np.zeros((2,3)))
        self.assertTrue(np.isnan(missing).all())
        self.assertFalse(ok.any())

    def test_scope_exact_frozen_dates(self):
        d=["2025-01-01","2025-01-02","2025-01-03"]
        m={"dates":[[d[0]],[d[1]],[d[2]]]}
        self.assertEqual(a.split_scope(m,d),m["dates"])
        with self.assertRaises(ValueError):a.split_scope(m,d[:-1])

    def test_common_rows_weight_fallback_and_no_eval_ranking(self):
        from datetime import date,timedelta
        dates=[str(date(2025,1,1)+timedelta(days=i)) for i in range(80)]
        days=np.repeat(dates,3);y=np.tile(np.arange(3),80)
        blocks={g:np.ones((len(y),1),np.float32) for g in a.GROUPS}
        support={g:np.ones(len(y),bool) for g in a.GROUPS}
        support["D_verified"][:]=False
        data={"days":days,"y":y,"observed":np.ones(len(y),bool),"blocks":blocks,"support":support}
        def fake(data,groups,tr,va,te):
            self.assertEqual(len(tr),120)
            return np.full((len(va),3),1/3),np.full((len(te),3),1/3),len(groups)
        with patch.object(a,"fit_predict",side_effect=fake):
            r=a.evaluate(data,[dates[:40],dates[40:60],dates[60:]],lambda _:None)
        self.assertIn("D_verified",r["blocked"])
        self.assertIn("G",r["blocked"])
        self.assertEqual(r["weight_parent_for_E"],"D_estimated")
        self.assertEqual(r["models"]["E"]["groups"],["A","B","C","D_estimated","E"])
        self.assertTrue(all(x["scores"]["evaluation"]["all_common_observed"]["rows"]==60 for x in r["models"].values()))

    def test_real_estimator_is_deterministic_and_train_scaled(self):
        rng=np.random.default_rng(42)
        dates=np.repeat([f"d{i:03}" for i in range(20)],9)
        y=np.tile(np.arange(3),60)
        X=rng.normal(size=(len(y),3)).astype(np.float32);X[:,0]+=y
        data={"days":dates,"y":y,"blocks":{"A":X}}
        tr=np.arange(108);va=np.arange(108,144);te=np.arange(144,180)
        pv,pt,n=a.fit_predict(data,("A",),tr,va,te)
        self.assertEqual(n,3)
        self.assertTrue(np.isfinite(pt).all())
        self.assertEqual(pt.dtype,np.float64)
        self.assertTrue((pt>=0).all())
        np.testing.assert_allclose(pt.sum(axis=1),1.,rtol=0.,atol=1e-12)
        # Changing only evaluation features cannot change validation predictions.
        X[te]+=999
        pv2,_,_=a.fit_predict(data,("A",),tr,va,te)
        np.testing.assert_allclose(pv,pv2)
