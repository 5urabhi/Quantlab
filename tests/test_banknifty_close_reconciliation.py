import json
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
import pandas as pd
from scripts import audit_banknifty_closes as a

class CloseReconciliationTests(unittest.TestCase):
    def test_distinct_convention_is_not_certified_correction(self):
        row=a.classify("NSE_EQ:1023","2026-10-15",{"close":335.},{"close":331.3},{"close":335.},{"close":331.3})
        self.assertEqual(row["classification"],"different_close_conventions_possible")
        self.assertFalse(row["official_exchange_close_verified"])
        self.assertAlmostEqual(row["daily_minus_continuous"],3.7)
    def test_stored_conflicts_still_reported(self):
        self.assertEqual(a.classify("NSE_EQ:1023","2026-10-15",{"close":335.},{"close":331.3},{"close":334.}, {})["classification"],"canonical_daily_conflict_review")
        self.assertEqual(a.classify("NSE_EQ:1023","2026-10-15",{},{"close":331.3},{},{"close":332.})["classification"],"stored_intraday_conflict_review")
    def test_missing_or_preauction_difference(self):
        self.assertEqual(a.classify("NSE_EQ:1023","2026-10-15",{"close":335.},{},{},{})["classification"],"missing_daily_or_complete_minute_evidence")
        self.assertEqual(a.classify("NSE_EQ:1023","2026-07-15",{"close":335.},{"close":331.3},{},{})["classification"],"daily_vs_last_minute_difference_review")
    def test_muhurat_not_regular_grid_gap(self):
        row=a.classify("NSE_EQ:1023","2026-11-08",{"close":335.},{},{},{})
        self.assertEqual(row["classification"],"known_special_session_excluded_from_regular_grid")
        self.assertEqual(row["special_session"]["expected_cash_cas_continuous_minutes"],55)
        self.assertFalse(row["official_exchange_close_verified"])
        conflict=a.classify("NSE_EQ:1023","2026-11-08",{"close":335.},{},{"close":334.},{})
        self.assertEqual(conflict["classification"],"canonical_daily_conflict_review")
    def test_verified_complete_cas_grid_and_tamper_detection(self):
        with TemporaryDirectory() as tmp:
            root=Path(tmp);p=root/"dhan"/"history"/"NSE_EQ"/"1023"/"1m.csv";p.parent.mkdir(parents=True)
            stamps=pd.date_range("2026-10-15 09:15",periods=360,freq="min",tz="Asia/Kolkata")
            raw=pd.DataFrame({"datetime":stamps,"close":331.3,"volume":100})
            raw.to_csv(p,index=False)
            meta={"instrument_id":"NSE_EQ:1023","interval_minutes":1,"sha256":a.checkpoint.digest(p),"coverage":[],"rows":360}
            p.with_suffix(".json").write_text(json.dumps(meta))
            args=(root,"NSE_EQ:1023",1,date(2026,10,15),date(2026,10,16))
            rows,evidence=a.read_source(*args)
            self.assertEqual(evidence["state"],"verified")
            self.assertTrue(rows["2026-10-15"]["complete_normal_grid"])
            self.assertEqual(rows["2026-10-15"]["close"],331.3)
            raw.iloc[:-1].to_csv(p,index=False)
            with self.assertRaisesRegex(ValueError,"checksum"):
                a.read_source(*args)
            meta.update(sha256=a.checkpoint.digest(p),rows=359)
            p.with_suffix(".json").write_text(json.dumps(meta))
            rows,_=a.read_source(*args)
            self.assertIsNone(rows["2026-10-15"]["close"])

if __name__=="__main__":unittest.main()
