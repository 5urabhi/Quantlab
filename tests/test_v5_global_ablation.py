from datetime import date,timedelta
from importlib.util import find_spec
from unittest import TestCase,skipUnless

import numpy as np
from scripts import benchmark_v5_global_ablation as ab
from scripts import v5_input_fingerprint as fp
import test_banknifty_custom_v5_diagnostics as fixtures


class GlobalAblationTests(TestCase):
    def test_walk_forward_score_windows_disjoint_and_causal(self):
        dates=[str(date(2023,1,1)+timedelta(days=i)) for i in range(250)]
        a,b=ab.folds(dates,2)
        for split in (a,b):
            self.assertEqual([len(split[k]) for k in ("early","calibration","score")],[20,20,40])
            self.assertEqual(sum((split[k] for k in ("fit","early","calibration","score")),[]),
                             dates[:dates.index(split["score"][-1])+1])
        self.assertEqual(a["score"],dates[-80:-40])
        self.assertEqual(b["score"],dates[-40:])
        self.assertFalse(set(a["score"])&set(b["score"]))

    def test_content_fingerprint_changes_only_when_slice_changes(self):
        data=fixtures.LearningDiagnosticDataTests.example_data()
        days=np.unique(data["days"]).tolist()
        split={"fit":days[:80]}
        first=fp.fingerprint(data,split)
        data["blocks"]["F"][-1,0]+=1
        self.assertEqual(first,fp.fingerprint(data,split))
        data["blocks"]["F"][0,0]+=1
        self.assertNotEqual(first["sha256"],fp.fingerprint(data,split)["sha256"])
        x=np.array([0.,np.nan,1.],dtype="<f4")
        self.assertEqual(fp.array_digest(x),fp.array_digest(x.astype(">f4")))
        self.assertNotEqual(fp.array_digest(x),fp.array_digest(np.nan_to_num(x)))

    def test_domestic_ablation_removes_values_and_masks_only(self):
        data=fixtures.LearningDiagnosticDataTests.example_data()
        prepared=ab.custom.prepare_inputs(data,np.arange(240))
        domestic=ab.domestic_inputs(prepared)
        self.assertGreater(np.abs(prepared[0]["global_features"]).sum(),0)
        self.assertEqual(np.abs(domestic[0]["global_features"]).sum(),0)
        for key in ("banks","technical","peers","candle"):
            self.assertIs(prepared[0][key],domestic[0][key])
        for a,b in zip(prepared[1:],domestic[1:]):
            self.assertIs(a,b)
        dates=np.unique(data["days"]).tolist()
        split={"fit":dates[:80]}
        fullfp=fp.fingerprint(data,split,prepared)
        nonefp=fp.fingerprint(data,split,domestic)
        a=fullfp["partitions"]["fit"]["arrays"]
        b=nonefp["partitions"]["fit"]["arrays"]
        self.assertEqual([k for k in a if a[k]!=b[k]],["packed/global_features"])

    def test_paired_scores_are_order_matched_and_disjoint(self):
        data=fixtures.LearningDiagnosticDataTests.example_data()
        a=np.flatnonzero(data["classes_by_horizon"][:,0]!=1)[:80]
        b=np.flatnonzero(data["classes_by_horizon"][:,0]!=1)[80:160]
        def pair(rows):
            y=(data["classes_by_horizon"][rows,0]==2)
            return {"15":(rows,np.full(len(rows),.5))},{"15":(rows,np.where(y,.8,.2))}
        out=ab.combine_pairs(data,[pair(a),pair(b)])
        self.assertEqual(out["15"]["days"],80)
        self.assertAlmostEqual(out["15"]["mean_difference"],-.21)
        with self.assertRaises(ValueError):
            ab.combine_pairs(data,[pair(a),pair(a)])
        with self.assertRaises(ValueError):
            ab.combine_pairs(data,[(pair(a)[0],pair(b)[1])])

    @skipUnless(find_spec("torch") is not None,"Optional PyTorch unavailable")
    def test_actual_joint_training_with_and_without_global(self):
        import torch
        torch.set_num_threads(1)
        data=fixtures.LearningDiagnosticDataTests.example_data()
        dates=np.unique(data["days"]).tolist()
        split=ab.diag.diagnostic_split((dates,[],[]))
        tr=ab.custom.rows_for(data,split["fit"])
        full=ab.custom.prepare_inputs(data,tr)
        domestic=ab.domestic_inputs(full)
        cfg=ab.diag.config_from(full,(15,),16)
        results=[]
        for arm in (domestic,full):
            report,p=ab.diag.candidate(torch,data,arm,cfg,split,torch.device("cpu"),
                                       64,1,"joint",42,lambda _:None)
            self.assertEqual(report["historical_score"]["15"]["calibrated"]["rows"],80)
            results.append(p)
        out=ab.combine_pairs(data,[tuple(results)])
        self.assertEqual(out["15"]["days"],40)
        self.assertTrue(np.isfinite(out["15"]["mean_difference"]))
