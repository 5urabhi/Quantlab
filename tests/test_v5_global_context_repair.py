from datetime import date,datetime,timedelta,timezone
from unittest import TestCase
from unittest.mock import patch

from scripts import repair_v5_global_context as r
from workstation_api import cpr_context_archive as fred


class GlobalContextRepairTests(TestCase):
    def test_windows_partition_dates_and_respect_bound(self):
        dates=[str(date(2024,1,1)+timedelta(days=i)) for i in range(301) if i%7<5]
        windows=r.windows(dates)
        self.assertEqual([str(d) for a,b,days in windows for d in days],dates)
        self.assertTrue(all(0<(b-a).days<=fred.MAX_DAYS for a,b,_ in windows))
        self.assertEqual(windows[-1][1],date.fromisoformat(dates[-1])+timedelta(days=1))
        with self.assertRaises(ValueError):
            r.windows([dates[0],dates[0]])

    def test_actual_availability_not_receipt_presence(self):
        days=[date(2024,1,1),date(2024,1,2),date(2024,1,3)]
        answers=[(None,{"NASDAQ_CLOSE":{"state":state}},None) for state in
                 ("available","stale_or_missing_anchor","unavailable")]
        with patch.object(r.mc,"factor_at",side_effect=answers) as at:
            result=r.coverage(days,{},("NASDAQ_CLOSE",))
        self.assertAlmostEqual(result["NASDAQ_CLOSE"]["fraction"],1/3)
        self.assertEqual(result["NASDAQ_CLOSE"]["stale_or_missing_anchor"],1)
        self.assertEqual(result["NASDAQ_CLOSE"]["unavailable"],1)
        self.assertEqual(at.call_args_list[0].args[1].isoformat(),"2024-01-01T12:00:00+05:30")

    def test_plan_skips_complete_ambiguous_and_nonselected_factors(self):
        report={"timeline_metadata":{"ambiguous_factors":["BRENT_CLOSE"]},"windows":[
            {"from":"2024-01-01","to_exclusive":"2024-05-01","factors":{
                k:{"fraction":f} for k,f in (("NASDAQ_CLOSE",.2),("US10Y",.96),
                    ("BRENT_CLOSE",0.),("SP500_CLOSE",0.))}}]}
        result=r.repair_plan(report,("NASDAQ_CLOSE","US10Y","BRENT_CLOSE"))
        self.assertEqual(result,[{"from":"2024-01-01","to_exclusive":"2024-05-01",
                                  "factor":"NASDAQ_CLOSE","before":.2}])
        self.assertNotIn("SP500_CLOSE",r.DEFAULT_FACTORS)

    def test_provider_hard_failure_classification(self):
        self.assertEqual(r.hard_failure({"attempts":[{"reason":"Provider HTTP 400 [key_rejected]"}]}),"key_rejected")
        self.assertEqual(r.hard_failure({"attempts":[{"reason":"Provider HTTP 400 [historical_vintages_unavailable]"}]}),
                         "unsupported_or_conflicting_series")
        self.assertIsNone(r.hard_failure({"reason":"Provider HTTP 429"}))

    def test_existing_adapter_fetches_only_selected_factor(self):
        now=datetime(2026,11,30,18,0,tzinfo=timezone.utc)
        with patch.object(fred.m,"_now",return_value=now), \
             patch.object(fred.alpha_retraining,"safe_window",return_value=True), \
             patch.dict("os.environ",{"FRED_API_KEY":"fixture-not-a-real-key"}), \
             patch.object(fred,"_fetch_vintages",return_value=(None,None,[])) as fetch:
            out=fred.backfill(date(2024,1,1),date(2024,2,1),confirmed=True,factors=("US10Y",))
            self.assertEqual(set(out["factors"]),{"US10Y"})
            self.assertEqual(fetch.call_count,1)
            self.assertEqual(fetch.call_args.args[1],"DGS10")
            with self.assertRaises(ValueError):
                fred.backfill(date(2024,1,1),date(2024,2,1),confirmed=True,factors=("unknown",))
            self.assertEqual(fetch.call_count,1)
