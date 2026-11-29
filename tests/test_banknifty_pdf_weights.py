from datetime import date,datetime,timedelta,timezone
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from zipfile import ZipFile
from workstation_api import banknifty_pdf_weights as p,banknifty_research_weights as w

NOW=datetime(2026,11,29,23,tzinfo=timezone.utc)
URL="https://www.niftyindices.com/reports/monthly-reports"
MEMBERS={"AUBANK":4.14,"AXISBANK":9.97,"BANKBARODA":3.71,"CANBK":3.31,
         "FEDERALBNK":7.02,"HDFCBANK":18.18,"ICICIBANK":14.99,"IDFCFIRSTB":4.01,
         "INDUSINDBK":4.62,"KOTAKBANK":11.28,"PNB":3.55,"SBIN":9.94,
         "UNIONBANK":3.11,"YESBANK":2.17}
TEXT=("Constituents of NIFTY Bank\nOctober 30, 2026\n"
      "Symbol   Security Name   Index Mcap   Weightage\n"
      "Industry   Close Price\n(Rs. Crores)   (%)\n"+
      "\n".join(f"{s}    Example Bank Ltd.    Financial Services    100.00    100000    {v:.2f}" for s,v in MEMBERS.items())+
      "\nDisclaimer: Reference only.\n")

class PDFWeightTests(TestCase):
    def setUp(self):
        self.tmp=TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        root=Path(self.tmp.name)
        mock=patch.object(w,"folder",return_value=root/"weights");mock.start();self.addCleanup(mock.stop)
        extract=patch.object(p,"extract_text",return_value=TEXT);extract.start();self.addCleanup(extract.stop)
        p._parse.cache_clear();self.addCleanup(p._parse.cache_clear)
        self.path=root/"indices_dataOct2026.zip"
        with ZipFile(self.path,"w") as z:
            z.writestr("NIFTY_Bank_Oct2026.pdf",b"%PDF-1.4 example original fixture")
            z.writestr("NIFTY_50_Oct2026.pdf",b"%PDF-1.4 other")
    def test_layout_all_fourteen_and_total(self):
        day,rows=p.parse_text(TEXT,2026,10)
        self.assertEqual(day,date(2026,10,30))
        self.assertEqual({s:r["weight_pct"] for s,r in rows.items()},MEMBERS)
        self.assertAlmostEqual(sum(r["weight_pct"] for r in rows.values()),100)
        for bad in (TEXT.replace("2.17","1.17"),TEXT.replace("October 30","September 30"),TEXT.replace("Disclaimer:","Other:"),
                    TEXT.replace("Weightage","Something else"),TEXT.replace("YESBANK","AUBANK")):
            with self.assertRaises(ValueError):p.parse_text(bad,2026,10)
    def test_observation_only_no_historical_leak_and_idempotency(self):
        before=self.path.read_bytes()
        row=p.import_file(self.path,URL,confirmed=True,now=NOW)
        self.assertEqual(row["weights_pct"],MEMBERS)
        self.assertIsNone(row["published_at"])
        self.assertEqual(row["availability_basis"],"local_reviewed_observation")
        self.assertEqual(row,p.import_file(self.path,URL,confirmed=True,now=NOW+timedelta(hours=1)))
        records,audit=w.load(now=NOW)
        self.assertEqual(audit["local_observation_only_receipts"],1)
        self.assertIsNone(w.select(records,date(2026,11,2),datetime(2026,11,2,9,15,tzinfo=w.IST),MEMBERS))
        self.assertIsNotNone(w.select(records,date(2026,11,30),datetime(2026,11,30,9,15,tzinfo=w.IST),MEMBERS))
        self.assertIsNone(w.select(records,date(2026,12,10),datetime(2026,12,10,9,15,tzinfo=w.IST),MEMBERS))
        self.assertIsNone(w.select(records,date(2026,11,30),datetime(2026,11,30,9,15,tzinfo=w.IST),["HDFCBANK"]))
        self.assertEqual(self.path.read_bytes(),before)
    def test_reviewed_publication_can_be_added_without_replacing_original(self):
        local=p.import_file(self.path,URL,confirmed=True,now=NOW)
        reviewed=p.import_file(self.path,URL,confirmed=True,now=NOW,published_at="2026-11-02",publication_evidence_url=URL)
        records,audit=w.load(now=NOW)
        self.assertNotEqual(local["receipt_sha256"],reviewed["receipt_sha256"])
        self.assertEqual(audit["valid_receipts"],2)
        self.assertIsNone(w.select(records,date(2026,11,2),datetime(2026,11,2,9,15,tzinfo=w.IST),MEMBERS))
        self.assertEqual(w.select(records,date(2026,11,3),datetime(2026,11,3,9,15,tzinfo=w.IST),MEMBERS)["receipt_sha256"],reviewed["receipt_sha256"])
    def test_reject_missing_review_and_mismatched_publication(self):
        for kwargs in ({},{"confirmed":True,"published_at":"2026-10-29","publication_evidence_url":URL},
                       {"confirmed":True,"published_at":"2026-11-02"}):
            with self.assertRaises(ValueError):p.import_file(self.path,URL,now=NOW,**kwargs)
    def test_tamper_and_bad_zip(self):
        p.import_file(self.path,URL,confirmed=True,now=NOW)
        f=next(p._folder().glob("*.json"));v=json.loads(f.read_text())
        v["weights_pct"]["HDFCBANK"]=99;f.write_text(json.dumps(v))
        records,audit=w.load(now=NOW)
        self.assertFalse(records);self.assertEqual(len(audit["rejected"]),1)
        with ZipFile(self.path,"w") as z:z.writestr("../NIFTY_Bank_Oct2026.pdf",b"%PDF-1.4 unsafe")
        with self.assertRaises(ValueError):p.import_file(self.path,URL,confirmed=True,now=NOW)
