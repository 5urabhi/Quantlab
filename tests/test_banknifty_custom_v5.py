from datetime import date,timedelta
from importlib.util import find_spec
from unittest import TestCase,skipUnless
import numpy as np

from scripts import train_banknifty_custom_v5 as v


class CustomV5DataTests(TestCase):
    def test_exact_causal_history_gaps_and_day_boundary(self):
        days=np.array(["a","a","a","b","b"])
        minutes=np.array([14,19,29,14,19])
        ix,valid=v.history_indices(days,minutes,steps=4)
        self.assertEqual(valid[2].tolist(),[True,True,False,True])
        self.assertEqual(ix[2][valid[2]].tolist(),[0,1,2])
        self.assertEqual(valid[3].tolist(),[False,False,False,True])
        for row in range(len(days)):
            self.assertTrue((days[ix[row][valid[row]]]==days[row]).all())
            self.assertTrue((minutes[ix[row][valid[row]]]<=minutes[row]).all())
        with self.assertRaises(ValueError):
            v.history_indices(np.array(["a","a"]),np.array([14,14]))

    def test_first_passage_ambiguity_gap_and_exit_open(self):
        a=np.full((375,5),100.)
        ms=np.array([14,39,64,89,114])
        entry=ms+1+v.d.DELAY
        a[entry[0]+1,1]=100.2
        a[entry[1]+1,1]=100.2
        a[entry[1]+1,2]=99.8
        # Open resolves the order even if the same bar crosses both barriers.
        a[entry[2]+1,:4]=[99.8,100.2,99.7,100.]
        # Exit bar high/low cannot enter a label.
        a[entry[3]+5,1]=100.4
        a[entry[3]+5,2]=99.6
        a[entry[4]+5,0]=100.2
        y,m,t=v.passage_labels(a,ms,(5,),np.ones((5,1),bool))
        self.assertEqual(y[:,0].tolist(),[2,1,0,1,2])
        self.assertEqual(m[:,0].tolist(),[True,False,True,True,True])
        np.testing.assert_allclose(t[:,0],[.4,0,.4,0,1])
        obs=np.ones((5,1),bool);obs[0]=False
        _,m,_=v.passage_labels(a,ms,(5,),obs)
        self.assertFalse(m[0,0])

    def test_train_only_normalization(self):
        x=np.column_stack((np.arange(40,dtype=float),np.r_[np.full(30,np.nan),np.ones(10)]))
        train=np.arange(30)
        f=v.fit_normalizer(x,train)
        self.assertEqual(f["known"].tolist(),[True,False])
        z=v.packed(x,f)
        self.assertTrue(np.isfinite(z).all())
        self.assertTrue((z[:,1]==0).all())
        self.assertTrue((z[:,3]==0).all())
        x[30:]+=10000
        f2=v.fit_normalizer(x,train)
        for k in f:
            np.testing.assert_array_equal(f[k],f2[k])

    def test_partitions_disjoint_and_excluded(self):
        dates=[str(date(2024,1,1)+timedelta(days=i)) for i in range(240)]
        p=v.partitions((dates[:200],dates[200:220],dates[220:]))
        self.assertEqual(list(p),["fit","early","calibration","retrospective","excluded"])
        sets=list(p.values())
        self.assertEqual([len(s) for s in sets],[160,20,20,20,20])
        for a,b in zip(sets,sets[1:]):
            self.assertLess(max(a),min(b))

    def test_calibration_does_not_use_score_labels(self):
        y=np.tile([0,1],20)
        logits=np.linspace(-2,2,40)
        days=np.repeat([f"d{i:02}" for i in range(20)],2)
        score=np.array([-1.,0.,1.])
        a,params=v.calibrate(logits,y,days,score)
        b,params2=v.calibrate(logits,y,days,score+10.)
        self.assertEqual(params,params2)
        self.assertTrue(((a>0)&(a<1)).all())
        self.assertTrue(np.isfinite(b).all())


@skipUnless(find_spec("torch") is not None,"Optional PyTorch unavailable")
class CustomV5NetworkTests(TestCase):
    def setUp(self):
        import torch
        from workstation_api.market_dynamics_v5 import MarketDynamicsV5
        torch.manual_seed(42)
        torch.set_num_threads(1)
        self.t=torch
        self.model=MarketDynamicsV5(3,16,12,10,8,[5,15],width=32,experts=4)
        self.inputs=[torch.randn(4,15,8),torch.randn(4,6,12),torch.randn(4,6,3,16),
                     torch.ones(4,6,3,dtype=torch.bool),torch.randn(4,6,10),
                     torch.randn(4,6,8),torch.ones(4,6,dtype=torch.bool)]

    def test_output_shapes_and_masked_bank_no_influence(self):
        t=self.t
        self.model.eval()
        args=self.inputs
        args[3][:,:,1]=False
        args[3][0]=False
        with t.no_grad():
            a=self.model(*args)
            args[2][:,:,1]+=10000
            args[2][0]+=10000
            b=self.model(*args)
        self.assertEqual(tuple(a["movement"].shape),(4,2))
        self.assertEqual(tuple(a["magnitude"].shape),(4,2,4))
        self.assertEqual(tuple(a["passage"].shape),(4,2,3))
        self.assertTrue(t.all(a["magnitude"][:,:,1:]>=0))
        self.assertTrue(t.all(a["bank_attention"][0]==0))
        self.assertTrue(t.all(a["bank_attention"][:,:,1]==0))
        self.assertTrue(t.all(a["bank_attention"][:,:,4]==0))
        for name in a:
            self.assertTrue(t.isfinite(a[name]).all())
            t.testing.assert_close(a[name],b[name],rtol=0,atol=1e-6)
        t.testing.assert_close(a["gate"].sum(-1),t.ones(4,2))

    def test_joint_objective_gradients_and_missing_labels(self):
        from workstation_api.market_dynamics_v5 import joint_loss
        t=self.t
        self.model.train()
        o=self.model(*self.inputs)
        y=t.tensor([[0,1],[2,0],[1,2],[0,2]])
        obs=t.tensor([[True,False],[True,True],[False,True],[True,True]])
        target=t.rand(4,2,4)
        passage=t.tensor([[2,1],[1,0],[1,2],[0,2]])
        valid=obs.clone()
        timing=t.rand(4,2)
        w=t.ones(4)
        a,components=joint_loss(o,y,target,obs,passage,valid,timing,w)
        # Cross-entropy saves its integer target for backward. Perturb
        # independent copies rather than mutating the original saved tensors.
        target2,y2,passage2,timing2=(x.clone() for x in (target,y,passage,timing))
        target2[~obs]+=10000
        y2[~obs]=2
        passage2[~valid]=2
        timing2[~valid]+=10000
        b,components2=joint_loss(o,y2,target2,obs,passage2,valid,timing2,w)
        t.testing.assert_close(a,b)
        self.assertEqual(set(components),{"movement","sign","magnitude","passage","timing"})
        for key in components:
            t.testing.assert_close(components[key],components2[key])
        # Compare the gradients as well as scalar loss: masked labels
        # must have no influence on the optimizer update.
        a.backward(retain_graph=True)
        original={name:p.grad.detach().clone() for name,p in self.model.named_parameters() if p.grad is not None}
        self.model.zero_grad(set_to_none=True)
        b.backward()
        self.assertEqual(set(original),{name for name,p in self.model.named_parameters() if p.grad is not None})
        for name,p in self.model.named_parameters():
            if name in original:
                t.testing.assert_close(p.grad,original[name],rtol=1e-5,atol=1e-7)
        for name in ("bank","temporal","candle","router","movement","sign","magnitude","passage","timing"):
            gradients=[p.grad for p in getattr(self.model,name).parameters()]
            self.assertTrue(all(g is not None and t.isfinite(g).all() for g in gradients),name)

    def test_small_end_to_end_train_and_assess(self):
        from unittest.mock import patch
        rng=np.random.default_rng(42)
        dates=[str(date(2024,1,1)+timedelta(days=i)) for i in range(140)]
        splits=v.partitions((dates[:100],dates[100:120],dates[120:]))
        days=np.repeat(dates[:120],3)
        n=len(days)
        y=np.tile([0,1,2],120).reshape(n,1)
        raw=rng.normal(0,.01,(n,15,4)).astype(np.float32)
        bank=rng.normal(0,.1,(n,2,11)).astype(np.float32)
        bank[:,:,8:]=1
        agg=rng.normal(0,.1,(n,6)).astype(np.float32)
        ret=np.where(y==2,10,np.where(y==0,-10,0)).astype(np.float32)
        targets=np.stack((ret,np.maximum(ret,0)+2,np.maximum(-ret,0)+2),axis=-1)
        data={"days":days,"minutes":np.tile([14,19,24],120),"horizons":(5,),
              "classes_by_horizon":y,"targets":targets,
              "observed_by_horizon":np.ones((n,1),bool),
              "passage":y.copy(),"passage_valid":np.ones((n,1),bool),
              "timing":np.full((n,1),.5,np.float32),
              "bank_identities_frozen_before_first_fold":["x","y"],
              "blocks":{"A":np.column_stack((raw.reshape(n,60),np.full(n,.1))).astype(np.float32),
                        "B":rng.normal(0,.1,(n,2)).astype(np.float32),
                        "C":np.column_stack((bank.reshape(n,22),agg)),
                        "E":rng.normal(0,.1,(n,2)).astype(np.float32),
                        "F":rng.normal(0,.1,(n,2)).astype(np.float32)},
              "names":{"B":["return_5m_pct","other"],
                       "C":[f"bank_{i}" for i in range(22)]+["active_members","scheduled_members","observed_fraction","equal_weight_move_5m","dispersion","up_fraction"]},
              "support":{g:np.ones(n,bool) for g in ("C","E","F")}}
        ck,log,best,tr,cal,score,cp,sp,device=v.train_network(
            data,splits,epochs=1,batch=64,width=64,threads=1,device_name="cpu",progress=lambda _:None)
        self.assertEqual(best,1)
        self.assertEqual(device,"cpu")
        self.assertEqual(len(log),1)
        self.assertTrue(ck["model"])
        self.assertEqual(sp["movement"].shape,(60,1))
        with patch.object(v,"find_spec",return_value=None):
            results,params=v.assess(data,tr,cal,score,cp,sp,1,lambda _:None)
        self.assertEqual(results["5"]["rows"],60)
        self.assertEqual(results["5"]["passage"]["rows"],60)
        self.assertEqual(set(params["5"]),{"movement","sign"})
        self.assertEqual(results["5"]["lightgbm_reference"]["state"],"optional_dependency_unavailable")
