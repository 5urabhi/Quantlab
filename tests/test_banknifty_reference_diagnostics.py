from unittest import TestCase
from workstation_api import banknifty_reference_diagnostics as d

class DiagnosticsTests(TestCase):
    def test_missing_common_not_union(self):
        all_slots=set(range(375))
        row=d.summarize_gaps({"INDEX:BANKNIFTY":all_slots-{0,1,10},"INDEX:NIFTY50":all_slots-{0,1,20},"INDEX:NIFTYIT":[]},["INDEX:NIFTY500"])
        self.assertEqual(row["target_slots"],372)
        self.assertEqual(row["common_missing_ist_end_exclusive"],[["09:15","09:17"]])
        self.assertEqual(row["common_missing_count"],2)
        self.assertFalse(row["exact_identical_missing_sets"])
        self.assertEqual(row["active_index_count"],2)
        self.assertFalse(row["repair_authorized"])
    def test_no_fabricated_peer_evidence(self):
        row=d.summarize_gaps({"INDEX:BANKNIFTY":[0]},["INDEX:NIFTY50"])
        self.assertEqual(row["common_missing_ist_end_exclusive"],[])
        self.assertIsNone(row["common_missing_count"])
    def test_structural_terms(self):
        self.assertEqual(d.multiplier("Bonus 1:1"),2)
        self.assertEqual(d.multiplier("Face Value Split (Sub-Division) - From Rs 10/- Per Share To Rs 2/- Per Share"),5)
        self.assertEqual(d.multiplier("Face Value Split (Sub-Division) - From Rs 5/- Per Share To Re 1/- Per Share"),5)
        self.assertIsNone(d.multiplier("Bonus 1:0"))
        self.assertIsNone(d.multiplier("Annual General Meeting"))
    def test_diagnostic_boundaries(self):
        self.assertEqual(d.boundary(100,51,2)["state"],"raw_like_discontinuity")
        self.assertEqual(d.boundary(100,102,2)["state"],"continuous_like_boundary")
        self.assertEqual(d.boundary(100,75,2)["state"],"ambiguous_review")
        self.assertEqual(d.boundary(None,50,2)["state"],"insufficient_evidence")
