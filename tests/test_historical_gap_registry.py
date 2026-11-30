import unittest
from workstation_api import historical_gap_registry as g


class HistoricalGapRegistryTests(unittest.TestCase):
    def test_exact_reviewed_signatures_only(self):
        self.assertEqual(len(g.REVIEWED),55)
        for (identity,day),ranges in g.REVIEWED.items():
            self.assertTrue(g.suppress_ranges(identity,day,ranges))
            self.assertFalse(g.suppress_slots(identity,day,set(g._slots(ranges))|{0}))
            self.assertFalse(g.suppress_slots(identity,day,[]))
        self.assertFalse(g.suppress_ranges("INDEX:NIFTY50","2022-03-07",[["10:22","10:25"]]))
        self.assertFalse(g.suppress_ranges("INDEX:BANKNIFTY","2022-03-07",[["09:15","15:30"]]))

    def test_isolated_probe_exact_scope(self):
        self.assertEqual(len(g.PROBE_REVIEWED),37)
        self.assertEqual(sum(len(g._slots(r)) for r in g.PROBE_REVIEWED.values()),226)
        for (identity,day),ranges in g.PROBE_REVIEWED.items():
            self.assertTrue(g.suppress_ranges(identity,day,ranges))
            self.assertFalse(g.suppress_ranges("INDEX:NIFTY50",day,ranges))
            self.assertFalse(g.suppress_slots(identity,day,set(g._slots(ranges))|{0}))
        row={"identity":"INDEX:BANKNIFTY","session":"2022-04-26",
             "missing_ranges_ist_end_exclusive":g.PROBE_REVIEWED[("INDEX:BANKNIFTY","2022-04-26")]}
        g.classify_worklist([row])
        self.assertEqual(row["gap_review"]["classification"],"reviewed_persistent_dhan_gap")
        self.assertEqual(row["gap_review"]["repair_receipt"],g.PROBE_REPAIR_RECEIPT)
        self.assertTrue(row["gap_review"]["missing_slots_remain_missing"])

    def test_incident_not_whole_day_or_unattempted_peer(self):
        rows=[{"identity":i,"session":"2022-03-07","missing_ranges_ist_end_exclusive":g.INCIDENT_RANGES}
              for i in sorted(g.INCIDENT_INDICES)]
        rows.append({"identity":"INDEX:NIFTY500","session":"2022-03-07",
                     "missing_ranges_ist_end_exclusive":[["09:15","15:30"]]})
        g.classify_worklist(rows)
        self.assertEqual(rows[-1]["gap_review"]["classification"],"whole_session_missing_review")
        self.assertFalse(rows[-1]["gap_review"]["automatic_dhan_retry_suppressed"])
        self.assertEqual(sum(r["gap_review"]["automatic_dhan_retry_suppressed"] for r in rows),1)
        self.assertEqual(rows[0]["gap_review"]["max_shared_instruments"],8)

    def test_common_close_is_suspected_not_confirmed(self):
        rows=[{"identity":i,"session":"2023-01-03","missing_ranges_ist_end_exclusive":[["15:29","15:30"]]}
              for i in ("INDEX:BANKNIFTY","INDEX:NIFTYIT")]
        g.classify_worklist(rows)
        self.assertEqual(rows[0]["gap_review"]["classification"],"suspected_shared_closing_minute_gap")
        self.assertTrue(rows[0]["gap_review"]["automatic_dhan_retry_suppressed"])
        self.assertFalse(rows[1]["gap_review"]["automatic_dhan_retry_suppressed"])


if __name__=="__main__":
    unittest.main()
