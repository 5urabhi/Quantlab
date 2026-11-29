import csv
from datetime import datetime,timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from workstation_api import banknifty_identity_reference as r,service

NOW=datetime(2026,11,29,22,tzinfo=timezone.utc)
KEY="NSE_EQ:1023"
ISIN="INE123A01012"

class IdentityReferenceTests(TestCase):
    def setUp(self):
        self.tmp=TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        p=patch.object(service,"DATA",self.root/"data");p.start();self.addCleanup(p.stop)
        self.source=self.root/"master.csv"
        self.write([["NSE","E","1023","EQUITY","EQ",ISIN],["BSE","E","1023","EQUITY","EQ","INE999A01012"]])
    def write(self,rows):
        with self.source.open("w",newline="") as f:
            w=csv.writer(f);w.writerow(["EXCH_ID","SEGMENT","SECURITY_ID","INSTRUMENT","SERIES","ISIN"]);w.writerows(rows)
    def test_join_exact_nse_identity_preserves_original(self):
        before=self.source.read_bytes()
        v=r.import_file(self.source,confirmed=True,now=NOW)
        self.assertEqual(r.load(now=NOW),v)
        self.assertEqual(v["rows"],{KEY:{"isin":ISIN,"series":"EQ"}})
        self.assertEqual(self.source.read_bytes(),before)
        self.assertEqual((r._root()/(v["source_sha256"]+".csv")).read_bytes(),before)
        compact={"id":KEY,"symbol":"FEDERALBNK","trading_symbol_verified":True,"exchange_segment":"NSE_EQ","regular_eq":True,"series":"EQ","isin":""}
        out=r.enrich([compact],v)
        self.assertEqual(out[0]["isin"],ISIN)
        self.assertEqual(out[0]["identity_reference_sha256"],v["source_sha256"])
        self.assertFalse(r.enrich([{**compact,"isin":"INE999A01012"}],v))
        self.assertFalse(r.enrich([{**compact,"symbol":"WRONG"}],v))
    def test_duplicate_exact_equity_id_is_not_guessed(self):
        self.write([["NSE","E","1023","EQUITY","EQ",ISIN],["NSE","E","1023","EQUITY","EQ","INE999A01012"]])
        with self.assertRaises(ValueError):r.import_file(self.source,confirmed=True,now=NOW)
    def test_tampered_original_blocks(self):
        v=r.import_file(self.source,confirmed=True,now=NOW)
        (r._root()/(v["source_sha256"]+".csv")).write_text("changed")
        with self.assertRaises(ValueError):r.load(now=NOW)
    def test_confirmation_required(self):
        with self.assertRaises(ValueError):r.import_file(self.source,now=NOW)
