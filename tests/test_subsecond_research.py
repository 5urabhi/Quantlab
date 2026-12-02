from datetime import datetime,timedelta,timezone
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
import json
import time

from workstation_api import subsecond_research as cap
from scripts import benchmark_subsecond_spreads as replay


def book(t,bid=300.,ask=303.,qty=150):
    stamp=t.isoformat()
    return {"identity":"NSE_FNO:123","received_utc":stamp,
            "bid_received_utc":stamp,"ask_received_utc":stamp,"pair_skew_ms":0.,
            "bid_packet_sha256":"a"*64,"ask_packet_sha256":"b"*64,
            "bid":[{"price":bid,"quantity":qty,"orders":1}],
            "ask":[{"price":ask,"quantity":qty,"orders":1}]}


class SubsecondTests(TestCase):
    def test_fixed_cohort_is_bounded_and_does_not_add_ids(self):
        rows=[{"identity":f"NSE_FNO:{i+100}","side":side,"expiry":"2026-12-31",
               "strike":64000+i*100,"lot_size":30,"bid":290+i,"ask":295+i,"volume":500}
              for i,side in enumerate(["CE"]*10+["PE"]*10)]
        result=cap.choose(rows)
        self.assertEqual(len(result),12)
        self.assertEqual(sum(r["side"]=="CE" for r in result),6)
        self.assertLessEqual({r["identity"] for r in result},{r["identity"] for r in rows})

    def test_capture_saves_original_pair_and_measured_compute(self):
        now=datetime.now(timezone.utc)
        term={"identity":"NSE_FNO:123","side":"CE","expiry":"2026-12-31",
              "strike":64000,"lot_size":30}
        with TemporaryDirectory() as tmp,patch.object(cap.recorder_storage,"allow",return_value=True):
            capture=cap.Capture(30,Path(tmp))
            epoch=capture.begin_connection([{**term,"bid":300.,"ask":303.,"volume":1000}])
            self.assertIsNotNone(epoch)
            for i in range(3):
                capture.offer(epoch,book(now+timedelta(milliseconds=i*100)),term,time.perf_counter_ns())
            capture.close()
            manifest,paths,rejected=replay.read_capture(capture.run_dir)
            self.assertEqual(manifest["stats"]["saved"],3)
            self.assertEqual(manifest["stats"]["unaccounted"],0)
            self.assertEqual(rejected,0)
            self.assertEqual(len(paths[(term["identity"],epoch)]),3)
            self.assertGreater(paths[(term["identity"],epoch)][0][2]["decision_ns"],0)

    def test_candidate_reduces_inside_bound_and_uses_qty(self):
        b=book(datetime.now(timezone.utc),qty=90)
        a=cap.candidate(b,30)
        inside=cap.candidate(b,30,.05)
        self.assertEqual(a["qty"],90)
        self.assertLess(inside["fixed_bound"],a["fixed_bound"])
        self.assertLess(inside["broker_bound"],a["broker_bound"])

    def test_crossing_requires_future_quotes_and_timeout_reports_gap(self):
        t=datetime(2026,12,1,tzinfo=timezone.utc)
        order={"buy":300.,"sell":303.,"qty":30}
        # Pre-arrival crossing cannot be used as an entry.
        def paths(items):
            rows=[(t.timestamp()+s,book(t+timedelta(seconds=s),bid,ask),{}) for s,bid,ask in items]
            return rows,[r[0] for r in rows]
        p,ts=paths([(0.005,299.,300.),(.1,301.,303.)])
        self.assertEqual(replay.quote_cross(p,ts,t.timestamp(),order,.01),("entry_data_gap",None))
        p,ts=paths([(.05,299.,300.),(.15,303.,304.)])
        self.assertEqual(replay.quote_cross(p,ts,t.timestamp(),order,.01),("target_crossing",303.))
        p,ts=paths([(.05,299.,300.),(30.1,298.,299.)])
        state,price=replay.quote_cross(p,ts,t.timestamp(),order,.01)
        self.assertEqual(state,"timeout_liquidation_with_exit_gaps")
        self.assertEqual(price,298.)
        p,ts=paths([(.05,299.,300.)])
        self.assertEqual(replay.quote_cross(p,ts,t.timestamp(),order,.01),("unresolved_exit",None))
