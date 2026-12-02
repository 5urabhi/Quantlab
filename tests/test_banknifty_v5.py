from datetime import date, timedelta
from unittest import TestCase
from unittest.mock import patch

import numpy as np

from scripts import benchmark_banknifty_v5 as v


class V5Tests(TestCase):
    def test_probabilities_and_abstention(self):
        movement=np.array([.8,.8,.2,.9])
        sign=np.array([.7,.2,.9,.51])
        p=v.compose(movement,sign)
        np.testing.assert_allclose(p.sum(1),1.)
        np.testing.assert_allclose(p[0],[.24,.2,.56])
        y=np.array([2,1,0,2])
        days=np.array(["a","a","b","b"])
        r=v.gate_metrics(movement,sign,y,days)
        self.assertEqual(r["calls"],2)
        self.assertEqual(r["flat_calls"],1)
        self.assertEqual(r["all_call_directional_hit_rate"],.5)
        self.assertEqual(r["conditional_material_sign_accuracy"],1.)
        self.assertEqual(r["coverage"],.5)
        with self.assertRaises(ValueError):
            v.compose(np.array([1.2]),np.array([.5]))

    def test_scope_and_previously_evaluated_dates(self):
        dates=[str(date(2024,1,1)+timedelta(days=i)) for i in range(240)]
        parts=[dates[:200],dates[200:220],dates[220:]]
        self.assertEqual(v.development_scope({"dates":parts}),tuple(parts))
        with self.assertRaises(ValueError):
            v.development_scope({"dates":[parts[0],parts[2],parts[1]]})
        with self.assertRaisesRegex(ValueError,"Previously exposed"):
            v.evaluate_horizon({"days":np.array([dates[-1]])},{},parts,0,("histgb",),1)

    def test_pattern_features_prefix_and_missing_bank(self):
        window=np.zeros((2,v.fg.RAW_LOOKBACK,4),np.float32)
        window[:,:,0]=np.arange(v.fg.RAW_LOOKBACK)*.01
        window[:,:,1]=window[:,:,0]+.02
        window[:,:,2]=window[:,:,0]-.01
        window[:,:,3]=window[:,:,0]+.01
        data={"blocks":{"A":np.column_stack((window.reshape(2,-1),[.1,.2])),
                        "B":np.array([[.05],[.05]]),"C":np.array([[.08],[np.nan]])},
              "names":{"B":["return_5m_pct"],"C":["equal_weight_move_5m"]}}
        p=v.pattern_features(data)
        self.assertEqual(p.shape,(2,len(v.PATTERN_NAMES)))
        self.assertTrue(np.isfinite(p[0]).all())
        self.assertAlmostEqual(float(p[0,-1]),.03,places=6)
        self.assertTrue(np.isnan(p[1,-1]))
        np.testing.assert_allclose(p[0,:-1],p[1,:-1])

    def test_actual_nonlinear_heads_and_no_score_leakage(self):
        rng=np.random.default_rng(42)
        days=np.repeat([f"d{i:03}" for i in range(70)],30)
        x=rng.normal(size=(len(days),4)).astype(np.float32)
        # Deliberately nonlinear synthetic target, not market performance.
        movement=(np.abs(x[:,0])>.6)
        sign=(x[:,1]*x[:,2]>0)
        y=np.where(movement,np.where(sign,2,0),1)
        x[:,3]=np.nan
        data={"days":days,"minutes":np.tile(np.arange(30)*5+14,70)}
        train=np.arange(50*30);cal=np.arange(50*30,60*30);score=np.arange(60*30,70*30)
        for name in ("linear","histgb"):
            move,up,p=v.two_heads(name,x,data,y,train,cal,score,1)
            self.assertTrue(np.isfinite(p).all())
            np.testing.assert_allclose(p.sum(1),1.)
            self.assertEqual(p.shape,(len(score),3))
            altered=y.copy()
            altered[score]=2-altered[score]
            _,_,p2=v.two_heads(name,x,data,altered,train,cal,score,1)
            np.testing.assert_allclose(p,p2,rtol=0,atol=1e-12)

    def test_missing_outcomes_excluded_per_horizon(self):
        data={"days":np.array(["a","a","b"]),
              "observed_by_horizon":np.array([[True,False],[False,True],[True,True]])}
        self.assertEqual(v.observed_rows(data,["a"],0).tolist(),[0])
        self.assertEqual(v.observed_rows(data,["a"],1).tolist(),[1])

    def test_optional_algorithms_report_missing(self):
        with patch.object(v,"find_spec",return_value=None):
            available,blocked=v.available_algorithms(("linear","histgb","lightgbm","catboost"))
        self.assertEqual(available,["linear","histgb"])
        self.assertEqual(set(blocked),{"lightgbm","catboost"})

    def test_multi_horizon_labels_are_delayed_and_missing_not_flat(self):
        a=np.full((375,5),100.)
        a[:,0]=100.+np.arange(375)*.01
        a[:,1]=a[:,0]+.1
        a[:,2]=a[:,0]-.1
        a[:,3]=a[:,0]
        ms,t,c,mask,scheduled=v.d.labels_for_session(a,all_minutes=True,horizons=(1,5,120))
        i=int(np.flatnonzero(ms==14)[0])
        entry=14+1+v.d.DELAY
        self.assertAlmostEqual(float(t[i,1,0]),10000*(a[entry+5,0]/a[entry,0]-1),places=4)
        a[entry+2,:4]=np.nan
        ms,t,c,mask,scheduled=v.d.labels_for_session(a,all_minutes=True,horizons=(1,5,120))
        i=int(np.flatnonzero(ms==14)[0])
        self.assertEqual(mask[i].tolist(),[True,False,False])
        self.assertEqual(scheduled[i].tolist(),[True,True,True])

    def test_reused_validation_does_not_change_development_ranking(self):
        dates=[str(date(2024,1,1)+timedelta(days=i)) for i in range(110)]
        training,validation,excluded=dates[:70],dates[70:90],dates[90:]
        days=np.repeat(training+validation,3)
        y=np.tile(np.arange(3),90)
        data={"days":days,"minutes":np.tile([14,19,24],90),"horizons":(5,),
              "classes_by_horizon":y[:,None],
              "observed_by_horizon":np.ones((len(days),1),bool),
              "scheduled_by_horizon":np.ones((len(days),1),bool)}
        matrices={"index":np.ones((len(days),1)),"context":np.ones((len(days),1)),
                  "patterns":np.ones((len(days),len(v.PATTERN_NAMES)))}
        def fake(name,x,data,y,tr,cal,score,threads):
            self.assertFalse(set(data["days"][tr])&set(validation+excluded))
            self.assertFalse(set(data["days"][cal])&set(validation+excluded))
            move=np.full(len(score),.6)
            sign=np.full(len(score),.5)
            return move,sign,v.compose(move,sign)
        with patch.object(v.v4,"folds",return_value=[(training[:40],training[40:50],training[50:])]),patch.object(v,"two_heads",side_effect=fake),patch.object(v,"magnitude",return_value={}):
            result=v.evaluate_horizon(data,matrices,(training,validation,excluded),0,("linear",),1,lambda _:None)
            data["classes_by_horizon"][-60:]=2
            changed=v.evaluate_horizon(data,matrices,(training,validation,excluded),0,("linear",),1,lambda _:None)
        self.assertEqual(result["development_ranking"],changed["development_ranking"])
        self.assertEqual(result["selected"],changed["selected"])
        self.assertEqual(result["candidates"],changed["candidates"])
        self.assertNotEqual(result["retrospective_selected"],changed["retrospective_selected"])
