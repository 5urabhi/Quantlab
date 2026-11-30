from datetime import datetime,timezone
import csv
import io
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from zipfile import ZipFile
from workstation_api import banknifty_aux_reference as a,banknifty_calendar_reference as c,service

DAY="2026-11-27"
NAME="BhavCopy_NSE_FO_0_0_0_20261127_F_0000.csv"
NOW=datetime(2026,11,30,tzinfo=timezone.utc)
def fo(**changes):
    row={"TradDt":DAY,"Sgmt":"FO","Src":"NSE","FinInstrmTp":"IDO","FinInstrmId":"123",
         "TckrSymb":"BANKNIFTY","XpryDt":"2026-12-29","FininstrmActlXpryDt":"2026-12-29",
         "StrkPric":"55000","OptnTp":"CE","OpnPric":"100","HghPric":"120","LwPric":"90",
         "ClsPric":"110","SttlmPric":"111","OpnIntrst":"3000","ChngInOpnIntrst":"-30",
         "TtlTradgVol":"900","NewBrdLotQty":"30"}
    row.update(changes)
    out=io.StringIO();writer=csv.DictWriter(out,fieldnames=list(row));writer.writeheader();writer.writerow(row)
    return out.getvalue().encode()

class AuxiliaryReferenceTests(TestCase):
    def setUp(self):
        self.tmp=TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        p=patch.object(service,"DATA",self.root/"data");p.start();self.addCleanup(p.stop)
    def test_fo_exact_fields_and_actual_expiry(self):
        r=a.parse_fo(fo(FininstrmActlXpryDt="2026-12-28"),NAME)
        v=next(iter(r["rows"].values()))
        self.assertEqual(v["reported_expiry"],"2026-12-28")
        self.assertEqual(v["reported_change_oi"],-30)
        self.assertEqual(v["reported_lot_quantity"],30)
        self.assertEqual(v["settlement"],111)
        for changes in ({"TradDt":"2026-11-26"},{"Sgmt":"CM"},{"OptnTp":"X"},{"OpnIntrst":"-1"}):
            with self.assertRaises(ValueError):a.parse_fo(fo(**changes),NAME)
    def test_original_zip_idempotency_and_versions(self):
        path=self.root/(NAME+".zip")
        for settle in (111,112):
            with ZipFile(path,"w") as z:z.writestr(NAME,fo(SttlmPric=str(settle)))
            v=a.import_file(path,"fo",confirmed=True,now=NOW)
            self.assertEqual(v,a.import_file(path,"fo",confirmed=True,now=NOW))
        r=a.inventory(now=NOW)
        self.assertEqual(r["fo_sessions"],1);self.assertEqual(r["fo_versions"],2)
        self.assertEqual(r["fo_sessions_with_version_differences"],[DAY])
        self.assertFalse(r["rejected"])
    def test_actions_preserve_unknown_terms_and_unresolved_dates(self):
        path=self.root/"actions.csv"
        path.write_text(" SYMBOL ,SERIES,PURPOSE,EX-DATE\nHDFCBANK,EQ,Dividend Rs 5,01-Nov-2026\nHDFCBANK,EQ,Bonus,-\nRELIANCE,EQ,Dividend,01-Nov-2026\n")
        r=a.import_file(path,"actions",confirmed=True,now=NOW)
        v=r["normalized"]
        self.assertEqual(len(v["rows"]),1)
        self.assertEqual(v["rows"][0]["candidate_event_types"],["dividend"])
        self.assertIsNone(v["rows"][0]["announcement_time"])
        self.assertFalse(v["price_adjustment_authorized"])
        self.assertEqual(len(v["unresolved_rows"]),1)
        self.assertEqual(a.inventory(now=NOW)["distinct_bank_action_rows"],1)
    def test_daily_index_positive_activity_not_full_grid(self):
        path=self.root/"bank.csv"
        path.write_text("Index Name,Date,Open,High,Low,Close\nNIFTY BANK,27-Nov-2026,100,105,98,101\n")
        v=a.import_file(path,"index_daily",confirmed=True,now=NOW)
        self.assertFalse(v["normalized"]["calendar_certified"])
        self.assertEqual(a.inventory(now=NOW)["daily_index_observed_dates"],[DAY])
        path.write_text(path.read_text().replace(",101\n",",102\n"))
        a.import_file(path,"index_daily",confirmed=True,now=NOW)
        r=a.inventory(now=NOW)
        self.assertEqual(r["daily_index_conflicting_dates"],[DAY])
        self.assertFalse(r["daily_index_observed_dates"])
        with self.assertRaises(ValueError):a.parse_index_daily(path.read_bytes().replace(b"NIFTY BANK",b"NIFTY 50"))

    def test_calendar_schedules_not_realized_certification(self):
        r=c.review_saved_calendar({"from_inclusive":"2026-01-01","to_exclusive":"2026-12-01",
             "calendar":{"regular_expected_dates":["2026-01-15"],"unclassified_weekdays":["2026-01-26","2026-01-27"],
             "observed_nonregular_or_special_dates":["2026-02-01","2026-11-08"],"partial_target_dates_without_regular_evidence":[]}})
        states={v["date"]:v["classification"] for v in r["rows"]}
        self.assertEqual(states["2026-01-15"],"scheduled_closure_conflicts_with_observations")
        self.assertEqual(states["2026-01-26"],"scheduled_closure_candidate")
        self.assertEqual(states["2026-02-01"],"documented_full_weekend_session_observed")
        self.assertEqual(states["2026-11-08"],"documented_special_session")
        self.assertEqual(r["remaining_unclassified_weekdays"],["2026-01-27"])
        self.assertFalse(r["calendar_certified"])
