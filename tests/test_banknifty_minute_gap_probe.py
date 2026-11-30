from datetime import date,datetime,timezone
from tempfile import TemporaryDirectory
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch
from index_research.dhan_data import Instrument
from workstation_api import banknifty_minute_gap_probe as p,service

class ProbeTests(TestCase):
    def test_windows(self):
        self.assertEqual(p.windows(["2022-01-27","2022-04-11","2022-04-12","2022-04-18"]),
             [(date(2022,1,27),date(2022,1,28)),(date(2022,4,11),date(2022,4,13)),(date(2022,4,18),date(2022,4,19))])
    def test_overlap_conflicts_block_candidate(self):
        a=(100.,102.,99.,101.,0.)
        b=(100.,103.,99.,101.,0.)
        v=p.compare({0:a},{0:b,1:a})
        self.assertEqual(v["recovered_slots"],[1])
        self.assertEqual(v["overlap_conflict_slots"],[0])
        self.assertFalse(v["safe_nonconflicting_candidate"])
        self.assertFalse(v["promoted"])
        self.assertTrue(p.compare({0:a},{0:a,1:a})["safe_nonconflicting_candidate"])
    def test_isolated_receipt_reuse(self):
        with TemporaryDirectory() as temp,patch.object(service,"DATA",Path(temp)/"data"):
            inst=Instrument("BANKNIFTY_INDEX","25","IDX_I","INDEX")
            first=date(2022,4,11);last=date(2022,4,12);now=datetime(2026,11,30,tzinfo=timezone.utc)
            response={"timestamp":[datetime.fromisoformat("2022-04-11T09:15:00+05:30").timestamp()],
                      "open":[100],"high":[102],"low":[99],"close":[101],"volume":[0]}
            path=p.root()/"test.json";path.parent.mkdir(parents=True)
            p.save_receipt(path,inst,"fixture",first,last,response,now)
            rows,digest=p.read_receipt(path,inst,first,last,now)
            self.assertEqual(rows["2022-04-11"][0],(100.,102.,99.,101.,0.))
            self.assertFalse((service.DATA/"dhan"/"raw").exists())
            with self.assertRaises(ValueError):p.read_receipt(path,inst,first,last+__import__("datetime").timedelta(days=1),now)

    def test_negative_volume_quarantined_and_valid_reply_reused(self):
        with TemporaryDirectory() as temp,patch.object(service,"DATA",Path(temp)/"data"):
            inst=Instrument("BANKNIFTY_INDEX","25","IDX_I","INDEX")
            first=date(2022,4,11);last=date(2022,4,12);now=datetime(2026,11,30,tzinfo=timezone.utc)
            response={"timestamp":[datetime.fromisoformat("2022-04-11T"+time+":00+05:30").timestamp()
                                  for time in ("09:15","09:16","09:17","17:00")],
                      "open":[100]*4,"high":[102]*4,"low":[99]*4,"close":[101]*4,"volume":[0,-1,0,-2]}
            path=p.root()/"test.json";path.parent.mkdir(parents=True)
            p.save_receipt(path,inst,"fixture",first,last,response,now)
            quality={}
            rows,digest=p.read_receipt(path,inst,first,last,now,quality=quality)
            self.assertEqual(set(rows["2022-04-11"]),{0,2})
            self.assertEqual(quality["total_provider_bars"],4)
            self.assertEqual(quality["rejected_provider_bars"],2)
            self.assertEqual(quality["rejected_reason_counts"],{"negative_volume":2})
            self.assertEqual(quality["rejected_normal_grid_slots_by_date"],{"2022-04-11":[1]})
            self.assertEqual(quality["rejected_outside_scope_or_grid_rows"],1)
            self.assertEqual(quality["rejected_bars_used_as_prices"],0)
            self.assertEqual(p.compare({0:rows["2022-04-11"][0]},rows["2022-04-11"])["recovered_slots"],[2])
            import json
            self.assertEqual(json.loads(path.read_text())["response"],response)
            q2={}
            self.assertEqual(p.read_receipt(path,inst,first,last,now,quality=q2),(rows,digest))
            self.assertEqual(q2,quality)

    def test_conflicting_duplicate_remains_blocked_and_archived(self):
        with TemporaryDirectory() as temp,patch.object(service,"DATA",Path(temp)/"data"):
            inst=Instrument("BANKNIFTY_INDEX","25","IDX_I","INDEX")
            first=date(2022,4,11);last=date(2022,4,12);now=datetime(2026,11,30,tzinfo=timezone.utc)
            stamp=datetime.fromisoformat("2022-04-11T09:15:00+05:30").timestamp()
            response={"timestamp":[stamp,stamp],"open":[100,100],"high":[102,103],
                      "low":[99,99],"close":[101,101],"volume":[0,0]}
            path=p.root()/"blocked.json";path.parent.mkdir(parents=True)
            p.save_receipt(path,inst,"fixture",first,last,response,now)
            with self.assertRaisesRegex(ValueError,"conflicting OHLCV"):
                p.read_receipt(path,inst,first,last,now)
            self.assertTrue(path.is_file())

    def test_mixed_quality_window_does_not_stop_later_window(self):
        inst=Instrument("BANKNIFTY_INDEX","25","IDX_I","INDEX")
        days=["2022-04-11","2022-05-02"]
        now=datetime(2026,11,30,tzinfo=timezone.utc)
        original={day:{0:(100.,102.,99.,101.,0.)} for day in days}
        audit={"from_inclusive":"2022-04-11","to_exclusive":"2022-05-03"}
        def fetcher(endpoint,body):
            day=body["fromDate"][:10]
            return {"timestamp":[datetime.fromisoformat(day+"T09:"+minute+":00+05:30").timestamp()
                                 for minute in ("15","16","17")],
                    "open":[100]*3,"high":[102]*3,"low":[99]*3,"close":[101]*3,"volume":[0,-1,0]}
        with TemporaryDirectory() as temp,patch.object(service,"DATA",Path(temp)/"data"),\
             patch.object(p.daily,"sync",return_value={"state":"complete_requested_windows","rows":dict.fromkeys(days,{})}),\
             patch.object(p.cal,"review_saved_calendar",return_value={"remaining_unclassified_weekdays":days}),\
             patch.object(p.hist,"shared_index_sources",return_value=(original,{"fixture":"hash"},{})),\
             patch.object(p.index_spot,"resolve_with_evidence",return_value=(inst,"fixture")):
            r=p.run(audit,download=True,fetcher=fetcher,now=now,progress=lambda _:None)
            self.assertEqual(r["state"],"all_eligible_dates_compared")
            self.assertEqual(r["provider_requests"],2)
            self.assertEqual(r["summary"]["rejected_provider_bars"],2)
            self.assertEqual(r["summary"]["nonconflicting_candidate_recovered_minutes"],2)
            self.assertEqual(r["summary"]["rejected_normal_grid_rows_on_compared_dates"],2)
            again=p.run(audit,download=False,now=now)
            self.assertEqual(again["provider_requests"],0)
            self.assertEqual(again["summary"],r["summary"])
            self.assertFalse(again["promoted"])
