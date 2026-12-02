from unittest import TestCase
import numpy as np

from scripts import benchmark_v5_path_signal as path
from scripts import train_banknifty_custom_v5 as custom
import test_banknifty_custom_v5_diagnostics as fixtures


class PathSignalTests(TestCase):
    def test_ambiguous_intrabar_order_is_hit_not_direction(self):
        a=np.full((375,5),100.,np.float64)
        a[16,1]=100.2
        a[16,2]=99.8
        observed=np.array([[True],[True],[False]])
        labels,valid,timing=custom.passage_labels(a,np.array([14,50,80]),(5,),observed)
        data={"observed_by_horizon":observed,"passage_valid":valid,"passage":labels}
        obs,res,ambiguous,hit,side,known=path.path_outcomes(data,0)
        np.testing.assert_array_equal(ambiguous,[True,False,False])
        np.testing.assert_array_equal(hit,[1,0,0])
        self.assertFalse(known.any())
        self.assertEqual(res.tolist(),[False,True,False])

    def test_alignment_known_and_unknown(self):
        data={"blocks":{"B":np.array([[1,1],[-1,-1],[1,-1],[1,1],[1,1]],float),
                        "C":np.array([[.7,.9],[.3,.9],[.7,.9],[.7,.7],[np.nan,1.]])},
              "names":{"B":["return_5m_pct","return_15m_pct"],
                       "C":["up_fraction","observed_fraction"]}}
        np.testing.assert_array_equal(path.alignment(data),[2,0,1,3,3])

    def test_empty_child_uses_parent_and_excludes_score_labels(self):
        keys=(np.zeros(6,int),np.array([0,0,1,1,2,2]))
        days=np.array(["a","a","b","b","c","c"])
        rows=np.arange(4)
        y=np.array([1,1,0,0,1,1])
        a=path.hierarchical_prob(keys,(1,3),rows,y,days)
        self.assertAlmostEqual(a[1][-1],a[0][-1])
        self.assertGreater(a[1][0],a[0][0])
        self.assertLess(a[1][2],a[0][2])
        y[4:]=0
        b=path.hierarchical_prob(keys,(1,3),rows,y,days)
        for p,q in zip(a,b):np.testing.assert_array_equal(p,q)

    def test_fit_only_volatility_boundaries(self):
        data=fixtures.LearningDiagnosticDataTests.example_data()
        data["names"]["B"][1]="return_15m_pct"
        vol=np.linspace(1,3,len(data["days"]))
        fit=np.arange(300)
        keys,sizes,bounds,state=path.grouping(data,vol,fit)
        vol[300:]=500
        keys2,sizes2,bounds2,state2=path.grouping(data,vol,fit)
        np.testing.assert_array_equal(bounds,bounds2)
        for k,k2 in zip(keys,keys2):np.testing.assert_array_equal(k[:300],k2[:300])
        self.assertEqual(sizes,sizes2)

    def test_actual_fold_scores_hits_and_side_on_correct_rows(self):
        data=fixtures.LearningDiagnosticDataTests.example_data()
        data["names"]["B"][1]="return_15m_pct"
        dates=np.unique(data["days"]).tolist()
        split={"fit":dates[:100],"calibration":dates[100:120],"score":dates[120:]}
        vol=np.linspace(1,3,len(data["days"]))
        rows,p,state,bounds=path.predict_fold(data,0,vol,split)
        self.assertEqual(len(rows),120)
        self.assertTrue(np.isin(data["days"][rows],split["score"]).all())
        self.assertTrue(all(np.isfinite(q).all() and (q>0).all() and (q<1).all() for q in p.values()))
        # Convert one resolved score hit to ambiguous, preserving known hit status.
        data["passage_valid"][rows[0],0]=False
        data["passage"][rows[0],0]=1
        result=path.assess(data,0,rows,p,state)
        self.assertEqual(result["ambiguous_order_rows"],1)
        self.assertEqual(result["resolved_hits"],79)
        self.assertEqual(result["no_hits"],40)
        for model in result["models"].values():
            self.assertEqual(model["hit_all_observed"]["rows"],120)
            self.assertEqual(model["side_given_resolved_hit"]["rows"],79)
            self.assertTrue(np.isfinite(model["resolved_three_class_brier"]))
        rows2,p2,_,_=path.predict_fold(data,0,vol,split)
        np.testing.assert_array_equal(rows,rows2)
        for n in p:np.testing.assert_array_equal(p[n],p2[n])
