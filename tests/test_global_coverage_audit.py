from datetime import date, datetime, time, timedelta
import sqlite3
from unittest import TestCase
from unittest.mock import patch

from workstation_api import global_coverage_audit as a
from workstation_api import market_context as m, alpaca_overnight as boats, global_market_archive as g


class GlobalCoverageAuditTests(TestCase):
    def setUp(self):
        self.day="2025-11-24"
        self.d=date.fromisoformat(self.day)
        self.scope={"from_inclusive":"2025-11-24","to_exclusive":"2025-11-25",
                    "partitions":{"training":[self.day],"validation":[],"evaluation":[]}}
        cutoff=datetime.combine(self.d,time(9,10),g.IST)
        self.rows=[(cutoff-timedelta(days=2),cutoff-timedelta(days=2,hours=1),100.,"fixture","prior"),
                   (cutoff-timedelta(hours=1),cutoff-timedelta(hours=2),101.,"fixture","current")]
        self.db=sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)

    def test_archive_not_receipt_and_no_fake_boats(self):
        def load(db,start,stop,mode):
            return ({"NASDAQ_CLOSE":m.Timeline(self.rows)} if mode=="archive" else {},
                    {"rows":2 if mode=="archive" else 0,"ambiguous_factors":[]})
        with patch.object(m,"load_timelines",side_effect=load):
            result=a.run(self.db,self.scope)
        self.assertEqual(result["information_time_violations"],0)
        self.assertEqual(result["modes"]["archive"]["partitions"]["training"]["factor_coverage"]["NASDAQ_CLOSE"]["09:10"]["available"],1)
        self.assertEqual(result["modes"]["receipt"]["partitions"]["training"]["factor_coverage"]["NASDAQ_CLOSE"]["09:10"]["available"],0)
        self.assertEqual(result["modes"]["archive"]["factor_receipt_hashes"],["current","prior"])
        self.assertEqual(a.compact(result)["archive"]["overnight_session_returns_at_0910"]["SPY"],0)
        self.assertFalse(result["model_mutated"])

    def test_empty_partition_keeps_zero_group_counts_and_undefined_coverage(self):
        result=a.run(self.db,self.scope)
        for mode in a.MODES:
            part=result["modes"][mode]["partitions"]["validation"]
            self.assertEqual(part["sessions"],0)
            for clock in a.CLOCKS:
                self.assertEqual(part["economic_group_coverage"][clock],
                                 {key:0 for key in (*m.GLOBAL_GROUPS,"all_three")})
                self.assertIsNone(part["factor_coverage"]["NASDAQ_CLOSE"][clock]["coverage_fraction"])
            self.assertEqual(a.compact(result)[mode]["all_three_groups_by_clock"],
                             {clock:0 for clock in a.CLOCKS})

    def test_future_information_is_flagged(self):
        cutoff=datetime.combine(self.d,time(9,10),g.IST)
        detail={"state":"available","event_utc":m._iso(cutoff),
                "known_utc":m._iso(cutoff+timedelta(days=1)),
                "prior_event_utc":m._iso(cutoff-timedelta(days=1)),
                "prior_known_utc":m._iso(cutoff-timedelta(hours=1))}
        with patch.object(m,"factor_at",return_value=([],{"NASDAQ_CLOSE":detail},False)):
            result=a.run(self.db,self.scope)
        self.assertGreater(result["information_time_violations"],0)
        self.assertEqual(result["state"],"information_time_failure")

    def test_overlapping_partitions_rejected(self):
        self.scope["partitions"]["evaluation"]=[self.day]
        with self.assertRaises(ValueError):
            a.scope(self.scope)
