from datetime import date,datetime,timedelta,timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from workstation_api import banknifty_research_weights as w

RAW=b"Index,Symbol,Weightage (%)\nNifty Bank,A,20\nNifty Bank,B,20\nNifty Bank,C,20\nNifty Bank,D,20\nNifty Bank,E,20\nNifty 50,Z,100\n"
META={"snapshot_date":"2026-10-31","effective_date":"2026-11-01","published_at":"2026-11-03",
      "source_url":"https://www.niftyindices.com/reports/monthly-reports",
      "publication_evidence_url":"https://www.niftyindices.com/reports/historical-data",
      "symbol_column":"Symbol","weight_column":"Weightage (%)","index_column":"Index"}

class ResearchWeightTests(TestCase):
    def test_publication_not_retrieval_controls_retrospective_availability(self):
        now=datetime(2026,11,29,tzinfo=timezone.utc)
        with TemporaryDirectory() as tmp,patch.object(w,"folder",return_value=Path(tmp)):
            saved=w.save(META,RAW,confirmed=True,now=now)
            records,audit=w.load(now=now)
            self.assertEqual(audit["valid_receipts"],1)
            d=date(2026,11,3)
            self.assertIsNone(w.select(records,d,datetime(2026,11,3,9,15,tzinfo=w.IST),list("ABCDE")))
            d=date(2026,11,4)
            selected=w.select(records,d,datetime(2026,11,4,9,15,tzinfo=w.IST),list("ABCDE"))
            self.assertEqual(selected["receipt_sha256"],saved["receipt_sha256"])
            self.assertIsNone(w.select(records,d,datetime(2026,11,4,9,15,tzinfo=w.IST),list("ABCDF")))
            p=Path(tmp)/(saved["receipt_sha256"]+".json")
            p.write_text(p.read_text().replace("20\\n","21\\n",1))
            # Alter the canonical payload deterministically if escaping differs.
            import json
            value=json.loads(p.read_text());value["weights_pct"]["A"]=21;p.write_text(json.dumps(value))
            self.assertEqual(w.load(now=now)[0],[])
    def test_incomplete_wrong_units_and_unreviewed_input_fail(self):
        self.assertRaises(ValueError,w.parse_csv,RAW.replace(b"E,20",b"E,1"),"Symbol","Weightage (%)","Index")
        self.assertRaises(ValueError,w.save,META,RAW)
        self.assertRaises(ValueError,w.official_url,"https://example.com/data.csv")
    def test_conflicting_same_date_is_not_used(self):
        now=datetime(2026,11,29,tzinfo=timezone.utc)
        with TemporaryDirectory() as tmp,patch.object(w,"folder",return_value=Path(tmp)):
            w.save(META,RAW,confirmed=True,now=now)
            w.save(META,RAW.replace(b"A,20",b"A,21").replace(b"B,20",b"B,19"),confirmed=True,now=now)
            records,_=w.load(now=now)
            self.assertIsNone(w.select(records,date(2026,11,4),datetime(2026,11,4,9,15,tzinfo=w.IST),list("ABCDE")))
