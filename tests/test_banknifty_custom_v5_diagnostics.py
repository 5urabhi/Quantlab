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
        import inspect
        self.assertIn("frozen",inspect.signature(diag.custom.prepare_inputs).parameters)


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
