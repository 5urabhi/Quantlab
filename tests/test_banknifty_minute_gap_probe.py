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
