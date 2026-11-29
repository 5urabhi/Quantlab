from datetime import date,datetime,timezone,timedelta
import csv
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from zipfile import ZipFile
from workstation_api import banknifty_eod_reference as e,service

DAY="2026-11-27"
NOW=datetime(2026,11,29,12,tzinfo=timezone.utc)
URL="https://www.nseindia.com/all-reports"
def body(close=100,day=DAY):
    row={"TradDt":day,"Sgmt":"CM","Src":"NSE","ISIN":"INE123A01012","TckrSymb":"FEDERALBNK",
         "SctySrs":"EQ","TtlTradgVol":"1000","LastPric":"100","OpnPric":"100",
         "HghPric":"105","LwPric":"95","ClsPric":str(close)}
    s=io.StringIO();w=csv.DictWriter(s,fieldnames=list(row));w.writeheader();w.writerow(row)
    return s.getvalue().encode()

class EODReferenceTests(TestCase):
    def setUp(self):
        self.tmp=TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        p=patch.object(service,"DATA",self.root/"data");p.start();self.addCleanup(p.stop)
        self.file=self.root/e._filename(date.fromisoformat(DAY))

    def test_preserves_two_versions_and_idempotent_first_observation(self):
        self.file.write_bytes(body())
        a=e.import_file(self.file,DAY,URL,confirmed=True,now=NOW)
        self.assertEqual(e.import_file(self.file,DAY,URL,confirmed=True,now=NOW+timedelta(hours=1)),a)
        self.file.write_bytes(body(101))
        b=e.import_file(self.file,DAY,URL,confirmed=True,now=NOW+timedelta(hours=2))
        self.assertNotEqual(a["receipt_id"],b["receipt_id"])
        r,bad=e.load(date(2026,11,27),date(2026,11,28),now=NOW+timedelta(hours=3))
        self.assertEqual(len(r),2);self.assertFalse(bad)
        g=e.versions(r)[DAY]
        self.assertEqual(g["observed_version_differences"][0]["changed_symbols"],["FEDERALBNK"])
        self.assertFalse(g["observed_version_differences"][0]["verified_exchange_correction"])

    def test_reject_wrong_date_unreviewed_and_nonofficial_source(self):
        self.file.write_bytes(body())
        with self.assertRaises(ValueError):e.import_file(self.file,DAY,URL,now=NOW)
        with self.assertRaises(ValueError):e.import_file(self.file,DAY,"https://example.com",confirmed=True,now=NOW)
        self.file.write_bytes(body(day="2026-11-26"))
        with self.assertRaises(ValueError):e.import_file(self.file,DAY,URL,confirmed=True,now=NOW)
        self.assertFalse(e._folder().exists())

    def test_same_day_only_after_operational_cutoff(self):
        self.file.write_bytes(body())
        before=datetime(2026,11,27,10,59,tzinfo=timezone.utc)
        after=datetime(2026,11,27,11,0,tzinfo=timezone.utc)
        with self.assertRaises(ValueError):e.import_file(self.file,DAY,URL,confirmed=True,now=before)
        r=e.import_file(self.file,DAY,URL,confirmed=True,now=after)
        self.assertEqual(r["first_observed_utc"],after.isoformat())
        self.assertFalse(r["historical_publication_time_verified"])

    def test_zip_and_tamper(self):
        name=self.file.name
        data=io.BytesIO()
        with ZipFile(data,"w") as z:z.writestr(name,body())
        self.assertEqual(e.parse_report(data.getvalue(),name+".zip",DAY)["FEDERALBNK"]["close"],100)
        self.file.write_bytes(body())
        r=e.import_file(self.file,DAY,URL,confirmed=True,now=NOW)
        path=next(e._folder().glob("*.json"))
        v=json.loads(path.read_text());v["rows"]["FEDERALBNK"]["close"]=101;path.write_text(json.dumps(v))
        good,bad=e.load(date(2026,11,27),date(2026,11,28),now=NOW)
        self.assertFalse(good);self.assertEqual(len(bad),1)

    def test_distinguish_daily_and_continuous_prices(self):
        ref=e.parse_report(body(),self.file.name,DAY)["FEDERALBNK"]
        daily={k:ref[k] for k in (*e.PRICE_FIELDS,"volume")}
        r=e.compare_row(ref,daily,100,99)
        self.assertEqual(r["state"],"daily_ohlcv_matches_reviewed_report")
        self.assertEqual(r["exchange_close_minus_continuous"],1)
        self.assertFalse(r["price_promotion_authorized"])
        daily["volume"]=999
        self.assertEqual(e.compare_row(ref,daily,99,99)["ohlcv_differences"],{"volume":{"exchange":1000,"dhan":999}})

    def test_no_sources_never_load_catalog_or_db(self):
        with patch.object(e.dw,"catalog") as cat,patch.object(e,"_library") as db:
            r=e.reconcile(date(2026,11,27),date(2026,11,28))
        self.assertEqual(r["state"],"not_available")
        cat.assert_not_called();db.assert_not_called()

    def test_exact_isin_required_for_comparison(self):
        self.file.write_bytes(body());e.import_file(self.file,DAY,URL,confirmed=True,now=NOW)
        wrong={"id":"NSE_EQ:1023","symbol":"FEDERALBNK","isin":"INE999A01012","series":"EQ","trading_symbol_verified":True}
        with patch.object(e.dw,"catalog",return_value=[wrong]),patch.object(e,"_library",return_value=({},{})),patch.object(e.dw,"_batch_daily_ohlcv") as prices:
            r=e.reconcile(date(2026,11,27),date(2026,11,28),now=NOW)
        self.assertEqual(r["rows"][0]["state"],"unresolved_exact_symbol_isin_eq_mapping")
        prices.assert_not_called()
