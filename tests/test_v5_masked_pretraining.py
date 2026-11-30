from importlib.util import find_spec
from unittest import TestCase,skipUnless

import numpy as np
import test_banknifty_custom_v5_diagnostics as fixtures

from scripts import v5_masked_pretraining as ssl
from scripts import benchmark_v5_global_ablation as ab
from scripts import diagnose_banknifty_custom_v5 as diag


class MaskedPretrainingTests(TestCase):
    def test_hidden_banks_only_from_observed_and_keep_context(self):
        eligible=np.array([[True,True,True],[True,False,False],[False,False,False],
                           [True,True,False]])
        hidden=ssl.choose_hidden(eligible,np.random.default_rng(42))
        self.assertFalse((hidden&~eligible).any())
        np.testing.assert_array_equal(hidden.sum(1),[1,0,0,1])
        self.assertTrue(((eligible&~hidden).sum(1)[[0,3]]>=1).all())

    def test_pretraining_rows_exclude_all_nonfit_dates_and_ignore_future_labels(self):
        data=fixtures.LearningDiagnosticDataTests.example_data()
        dates=np.unique(data["days"]).tolist()
        prep=ab.domestic_inputs(diag.custom.prepare_inputs(data,np.arange(240)))
        rows=ssl.eligible_rows(data,prep,dates[:80])
        self.assertGreater(len(rows),0)
        self.assertTrue(np.isin(data["days"][rows],dates[:80]).all())
        data["observed_by_horizon"][:]=False
        np.testing.assert_array_equal(rows,ssl.eligible_rows(data,prep,dates[:80]))

    @skipUnless(find_spec("torch") is not None,"Optional PyTorch unavailable")
    def test_hidden_bank_history_and_aggregate_values_and_masks_are_removed(self):
        import torch
        data=fixtures.LearningDiagnosticDataTests.example_data()
        prep=ab.domestic_inputs(diag.custom.prepare_inputs(data,np.arange(240)))
        rows=np.arange(30)
        args=diag.tensor_inputs(torch,prep,rows,torch.device("cpu"))
        offset=len(data["names"]["B"])+1
        masked,target,loss_mask=ssl.mask_batch(torch,args,np.random.default_rng(42),offset)
        self.assertTrue(loss_mask.any())
        hidden=loss_mask.any(-1)
        self.assertTrue((masked[2].masked_select(hidden[:,None,:,None].expand_as(masked[2]))==0).all())
        self.assertFalse((masked[3]&hidden[:,None,:]).any())
        self.assertTrue(torch.equal(masked[3],args[3]&~hidden[:,None,:]))
        n=masked[1].shape[-1]//2
        self.assertTrue((masked[1][:,:,offset:n]==0).all())
        self.assertTrue((masked[1][:,:,n+offset:]==0).all())
        self.assertTrue(torch.equal(masked[1][:,:,:offset],args[1][:,:,:offset]))
        self.assertTrue(torch.equal(masked[1][:,:,n:n+offset],args[1][:,:,n:n+offset]))
        self.assertTrue(torch.equal(target,args[2][:,-1].index_select(-1,torch.tensor([1,5]))))
        self.assertTrue(torch.equal(masked[0],args[0]))
        self.assertTrue(torch.equal(masked[4],args[4]))
        self.assertTrue((masked[5]==0).all())

    @skipUnless(find_spec("torch") is not None,"Optional PyTorch unavailable")
    def test_pretraining_preserves_heads_and_runs_joint_finetuning(self):
        import torch
        from workstation_api.market_dynamics_v5 import MarketDynamicsV5
        torch.set_num_threads(1)
        device=torch.device("cpu")
        data=fixtures.LearningDiagnosticDataTests.example_data()
        dates=np.unique(data["days"]).tolist()
        split=diag.diagnostic_split((dates,[],[]))
        tr=diag.custom.rows_for(data,split["fit"])
        prep=ab.domestic_inputs(diag.custom.prepare_inputs(data,tr))
        cfg=diag.config_from(prep,(15,),16)
        diag.reset_seed(torch,42,device)
        scratch=MarketDynamicsV5(**cfg).state_dict()
        state,report=ssl.pretrain(torch,data,prep,cfg,split,device,64,1,42,lambda _:None)
        self.assertFalse(report["supervised_targets_used"])
        self.assertEqual(report["fit_sessions"],60)
        self.assertEqual(report["fit_check_sessions"],20)
        self.assertGreater(report["trace"][0]["fit_reconstruction"]["masked_targets"],0)
        self.assertTrue(np.isfinite(report["trace"][0]["fit_check_reconstruction"]["huber"]))
        prefixes=("horizon.","router.","experts.","movement.","sign.","magnitude.","passage.","timing.")
        self.assertTrue(all(torch.equal(scratch[k],state[k]) for k in scratch if k.startswith(prefixes)))
        self.assertTrue(any(not torch.equal(scratch[k],state[k]) for k in scratch if not k.startswith(prefixes)))
        trained,pred=diag.candidate(torch,data,prep,cfg,split,device,64,1,"joint",42,
                                    lambda _:None,initial_state=state)
        self.assertEqual(trained["historical_score"]["15"]["calibrated"]["rows"],80)
        self.assertTrue(np.isfinite(pred["15"][1]).all())
