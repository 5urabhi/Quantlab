import unittest
from scripts.audit_issue84 import audit


def fixture(observed=303):
    summary={"broker_requests":0,"broker_orders":0,"market_source_file_edits":0,
        "datasets":[{"dataset_id":"dhan_shared","total_observed_models":1,
                     "verified_calculations":1,"missing_original_inputs":0,
                     "software_failures":0,"source_changed":False}],
        "mathematical_models":1,"math_pass":1,"math_fail":0,
        "registered_models":2,"software_fail":0,"source_changed_count":0,
        "checked_utc":"2026-12-01T12:00:00+00:00"}
    rows=[{"dataset_id":"dhan_shared","model_id":"heston_proxy",
           "status":"observed_input_pass","selected_ticker":"FEDERALBNK",
           "minimum_returns":"252","preferred_returns":"303",
           "observed_returns":str(observed),"missing_minimum":str(max(0,252-observed)),
           "missing_to_target":str(max(0,303-observed))}]
    depth={"read_only":True,"external_api_requests":0,
           "saved_books":{"sample_checked":3,"valid_sample_books":2,
                          "partial_sample_books":0,"invalid_sample_books":1,
                          "invalid_reason_counts":{"receipt_mismatch":1},
                          "valid_ce_books":1,"valid_pe_books":1},
           "checks":[{"code":"banknifty_history","status":"pass"},
                     {"code":"contract_master","status":"pass"}]}
    return summary,rows,depth


class Issue84Tests(unittest.TestCase):
    def test_buffer_pass_does_not_close_issue(self):
        r=audit(*fixture())
        self.assertTrue(r["gates"]["heston_preferred_buffer"])
        self.assertTrue(r["gates"]["all_registered_models_executed"])
        self.assertFalse(r["close_ready"])
        self.assertFalse(r["gates"]["fresh_live_depth_evidence"])

    def test_minimum_only_is_distinguished(self):
        r=audit(*fixture(260))
        self.assertTrue(r["gates"]["heston_minimum"])
        self.assertFalse(r["gates"]["heston_preferred_buffer"])
        self.assertEqual(r["heston"]["missing_to_target"],43)

    def test_bad_depth_counts_rejected(self):
        s,rows,d=fixture()
        d["saved_books"]["invalid_reason_counts"]={}
        with self.assertRaises(ValueError):
            audit(s,rows,d)

    def test_duplicate_model_rows_rejected(self):
        s,rows,d=fixture()
        with self.assertRaises(ValueError):
            audit(s,rows+rows,d)

    def test_source_change_blocks_model_gate(self):
        s,rows,d=fixture()
        s["datasets"][0]["source_changed"]=True
        self.assertFalse(audit(s,rows,d)["gates"]["all_registered_models_executed"])

    def test_non_readonly_report_rejected(self):
        s,rows,d=fixture()
        d["external_api_requests"]=1
        with self.assertRaises(ValueError):
            audit(s,rows,d)


if __name__=="__main__":
    unittest.main()
