from datetime import date,timedelta
from importlib.util import find_spec
from unittest import TestCase,skipUnless

import numpy as np

from scripts import diagnose_banknifty_custom_v5 as diag


class LearningDiagnosticDataTests(TestCase):
    def test_diagnostic_split_never_uses_old_validation_or_test(self):
        dates=[str(date(2024,1,1)+timedelta(days=i)) for i in range(240)]
        parts=(dates[:200],dates[200:220],dates[220:])
        p=diag.diagnostic_split(parts)
        self.assertEqual([len(v) for v in p.values()],[120,20,20,40])
        self.assertEqual([d for block in p.values() for d in block],parts[0])
        self.assertLess(max(p["calibration"]),min(p["score"]))

    def test_direction_metrics_detect_constant_and_ranked_predictions(self):
        y=np.tile([0,1],10)
        days=np.repeat([f"d{i:02}" for i in range(10)],2)
        constant=diag.direction_metrics(np.full(20,.5),y,days)
        ranked=diag.direction_metrics(np.where(y,.8,.2),y,days)
        self.assertEqual(constant["auc"],.5)
        self.assertEqual(constant["probability_std"],0.)
        self.assertEqual(constant["accuracy"],.5)
        self.assertAlmostEqual(constant["brier"],.25)
        self.assertEqual(ranked["auc"],1.)
        self.assertLess(ranked["brier"],constant["brier"])
        self.assertEqual(diag.direction_metrics([],[],days[:0])["state"],"no_material_rows")

    def test_material_sampling_balanced_and_only_from_fit(self):
        y=np.tile([0,1,2],60)
        data={"classes_by_horizon":y[:,None],"observed_by_horizon":np.ones((len(y),1),bool)}
        fit=np.arange(120)
        data["observed_by_horizon"][0]=False
        rows=diag.balanced_sample(data,fit,0,64,np.random.default_rng(42))
        self.assertEqual(len(rows),64)
        self.assertEqual(len(set(rows)),64)
        self.assertTrue(set(rows)<=set(fit))
        self.assertTrue(data["observed_by_horizon"][rows].all())
        self.assertEqual(np.sum(y[rows]==0),32)
        self.assertEqual(np.sum(y[rows]==2),32)

    def test_frozen_normalization_does_not_refit(self):
        from unittest.mock import patch
        data=self.example_data()
        rows=np.arange(120)
        original=diag.custom.prepare_inputs(data,rows)
        frozen={"normalizers":{k:{n:v.tolist() for n,v in f.items()} for k,f in original[4].items()},
                "bank_known":original[5].tolist()}
        with patch.object(diag.custom,"fit_normalizer",side_effect=AssertionError("Must not refit")):
            rebuilt=diag.custom.prepare_inputs(data,np.arange(120,180),frozen=frozen)
        for key in original[0]:
            np.testing.assert_array_equal(original[0][key],rebuilt[0][key])
        np.testing.assert_array_equal(original[1],rebuilt[1])

    @staticmethod
    def example_data():
        rng=np.random.default_rng(42)
        dates=[str(date(2024,1,1)+timedelta(days=i)) for i in range(160)]
        n=len(dates)*3
        y=np.tile([0,1,2],160).reshape(n,1)
        ret=np.where(y==2,10,np.where(y==0,-10,0)).astype(np.float32)
        bank=rng.normal(0,.1,(n,2,11)).astype(np.float32)
        bank[:,:,8:]=1.
        return {"days":np.repeat(dates,3),"minutes":np.tile([14,19,24],160),"horizons":(15,),
                "classes_by_horizon":y,"targets":np.stack((ret,np.maximum(ret,0)+2,np.maximum(-ret,0)+2),axis=-1),
                "observed_by_horizon":np.ones((n,1),bool),"passage":y.copy(),
                "passage_valid":np.ones((n,1),bool),"timing":np.full((n,1),.5,np.float32),
                "bank_identities_frozen_before_first_fold":["x","y"],
                "blocks":{"A":np.column_stack((rng.normal(0,.01,(n,60)),np.full(n,.1))).astype(np.float32),
                          "B":rng.normal(0,.1,(n,2)).astype(np.float32),
                          "C":np.column_stack((bank.reshape(n,22),rng.normal(0,.1,(n,6)))).astype(np.float32),
                          "E":rng.normal(0,.1,(n,2)).astype(np.float32),
                          "F":rng.normal(0,.1,(n,2)).astype(np.float32)},
                "names":{"B":["return_5m_pct","vol_15m_pct"],
                         "C":[f"bank_{i}" for i in range(22)]+["active_members","scheduled_members","observed_fraction","equal_weight_move_5m","dispersion","up_fraction"]},
                "support":{g:np.ones(n,bool) for g in ("C","E","F")}}


@skipUnless(find_spec("torch") is not None,"Optional PyTorch unavailable")
class LearningDiagnosticNetworkTests(TestCase):
    def test_synthetic_signal_and_small_train_smoke(self):
        import torch
        torch.set_num_threads(1)
        device=torch.device("cpu")
        cfg={"banks":2,"bank_features":16,"technical":12,"peers":8,
             "global_features":6,"horizons":[15],"width":16,"experts":2}
        template=(torch.zeros(1,15,8),torch.zeros(1,3,12),torch.zeros(1,3,2,16),
                  torch.zeros(1,3,2,dtype=torch.bool),torch.zeros(1,3,8),
                  torch.zeros(1,3,6),torch.ones(1,3,dtype=torch.bool))
        rng=np.random.default_rng(42)
        a,y=diag.synthetic_inputs(torch,template,64,device,rng)
        b,ty=diag.synthetic_inputs(torch,template,64,device,rng)
        self.assertEqual(y.sum(),32)
        self.assertEqual(ty.sum(),32)
        signal=a[1][:,-1,:2].numpy()>0
        np.testing.assert_array_equal(signal[:,0]!=signal[:,1],y.astype(bool))
        r=diag.small_train(torch,cfg,a,y,0,device,50,lambda _:None,"synthetic",
                           test=(b,torch.as_tensor(ty,dtype=torch.bool)))
        self.assertEqual(r["epochs_run"],50)
        self.assertTrue(0<=r["final_training_accuracy"]<=1)
        self.assertTrue(0<=r["synthetic_unseen_accuracy"]<=1)
        self.assertTrue(all(np.isfinite(x["gradient_norm"]) for x in r["trace"]))

    def test_actual_paired_training_and_gradient_diagnostics(self):
        import torch
        torch.set_num_threads(1)
        device=torch.device("cpu")
        data=LearningDiagnosticDataTests.example_data()
        dates=np.unique(data["days"]).tolist()
        split=diag.diagnostic_split((dates,[],[]))
        tr=diag.custom.rows_for(data,split["fit"])
        prepared=diag.custom.prepare_inputs(data,tr)
        cfg=diag.config_from(prepared,(15,),16)
        joint,p=diag.candidate(torch,data,prepared,cfg,split,device,64,1,"joint",42,lambda _:None)
        sign,q=diag.candidate(torch,data,prepared,cfg,split,device,64,1,"direction_only",42,lambda _:None)
        self.assertEqual(joint["historical_score"]["15"]["calibrated"]["rows"],80)
        self.assertEqual(sign["historical_score"]["15"]["calibrated"]["rows"],80)
        self.assertGreater(sign["gradient_conflict_at_initialization"]["shared_gradient_norms"]["sign"],0)
        result=diag.paired_objectives(data,p,q)
        self.assertEqual(result["15"]["days"],40)
        self.assertTrue(np.isfinite(result["15"]["mean_difference"]))
        with self.assertRaises(ValueError):
            diag.paired_objectives(data,p,{"15":(q["15"][0][::-1],q["15"][1])})


    def _check_gradient_probe(self,device):
        import torch
        from workstation_api.market_dynamics_v5 import MarketDynamicsV5
        torch.set_num_threads(1)
        data=LearningDiagnosticDataTests.example_data()
        rows=np.arange(64)
        prepared=diag.custom.prepare_inputs(data,rows)
        cfg=diag.config_from(prepared,(15,),16)
        model=MarketDynamicsV5(**cfg).to(device)
        model.train()
        model.temporal.eval()  # Mixed caller modes must be preserved.
        modes=[module.training for module in model.modules()]
        backend=torch.backends.cudnn.enabled
        with torch.no_grad():
            result=diag.gradient_conflict(torch,model,prepared,data,rows,device)
        self.assertEqual([module.training for module in model.modules()],modes)
        self.assertEqual(torch.backends.cudnn.enabled,backend)
        self.assertGreater(result["shared_gradient_norms"]["sign"],0.)
        self.assertTrue(all(np.isfinite(x) for x in result["shared_gradient_norms"].values()))
        self.assertTrue(all(x is None or np.isfinite(x) for x in result["cosine_with_direction"].values()))
        self.assertTrue(all(p.grad is None for p in model.parameters()))
        # Actual training must still support the original backend afterwards.
        model.train()
        out=model(*diag.tensor_inputs(torch,prepared,rows,device))
        out["sign"].square().mean().backward()
        self.assertTrue(any(p.grad is not None for p in model.temporal.parameters()))

    def test_gradient_probe_restores_cpu_modes_and_backend(self):
        import torch
        self._check_gradient_probe(torch.device("cpu"))

    def test_gradient_probe_cuda_cudnn_then_normal_training(self):
        import torch
        if not torch.cuda.is_available() or not torch.backends.cudnn.is_available():
            self.skipTest("Requires CUDA and cuDNN")
        with torch.backends.cudnn.flags(enabled=True):
            self._check_gradient_probe(torch.device("cuda"))
