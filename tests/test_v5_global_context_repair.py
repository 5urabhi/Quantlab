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


    def test_first_rate_limit_stops_remaining_requests_and_persists_report(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        import json
        dates=["2024-01-02","2024-01-03"]
        plans=[{"factor":"NASDAQ_CLOSE","from":"2024-01-02","to_exclusive":"2024-01-04","before":0.},
               {"factor":"US10Y","from":"2024-01-02","to_exclusive":"2024-01-04","before":0.}]
        scan={"total":{k:{"fraction":0.} for k in r.feeds.FRED_SERIES}}
        limited={"state":"provider_rate_limited","factors":{"NASDAQ_CLOSE":{"state":"unavailable",
                 "reason":"Provider HTTP 429"}}}
        with TemporaryDirectory() as tmp:
            root=Path(tmp);(root/"data").mkdir()
            with patch.object(r.service,"DATA",root/"data"), \
                 patch.object(r,"load_dotenv"), \
                 patch.dict("os.environ",{"FRED_API_KEY":"fixture-key"}), \
                 patch.object(r.fg,"read_json",return_value=({}, "fixture-hash")), \
                 patch.object(r.v5,"development_scope",return_value=(dates,[],["2024-01-04"])), \
                 patch.object(r,"scan",return_value=scan), \
                 patch.object(r,"repair_plan",return_value=plans), \
                 patch.object(fred.alpha_retraining,"safe_window",return_value=True), \
                 patch.object(fred,"backfill",return_value=limited) as backfill:
                with self.assertRaises(ValueError):
                    r.run(root,root/"manifest.json",repair=True,confirmed=False,max_windows=18,
                          include_sp500=False,progress=lambda _:None)
                backfill.assert_not_called()
                result=r.run(root,root/"manifest.json",repair=True,confirmed=True,max_windows=18,
                             include_sp500=False,progress=lambda _:None)
                self.assertEqual(backfill.call_count,1)
                self.assertEqual(result["state"],"paused_provider_rate_limit")
                stored=json.loads(next((root/"results").glob("*.json")).read_text())
                self.assertEqual(stored["state"],"paused_provider_rate_limit")
                self.assertEqual(len(stored["attempts"]),1)


    def test_late_first_stored_vintage_is_audited_not_backdated(self):
        import sqlite3
        event=datetime(2024,1,2,tzinfo=timezone.utc)
        end=event+timedelta(days=10)
        with sqlite3.connect(":memory:") as db:
            r.mc._setup(db)
            for receipt,lag in (("original",8),("revision",20)):
                stamp=r.mc._iso(event+timedelta(days=lag))
                db.execute("INSERT INTO market_context_imports VALUES(?,?,?,?,?,?)",
                           (receipt,"FRED:DEXINUS","archive",stamp,"fixture",1))
                db.execute("INSERT INTO market_context_observations VALUES(?,?,?,?,?)",
                           ("USDINR_CLOSE",r.mc._iso(event),stamp,83.,receipt))
            audit=r.release_lag_audit(db,event,end)["USDINR_CLOSE"]
            self.assertEqual(audit["distinct_events"],1)
            self.assertEqual(audit["median_first_stored_availability_lag_days"],8.)
            self.assertEqual(audit["events_first_stored_available_after_7_days"],1)
            timelines,_=r.mc.load_timelines(db,event,end,"archive")
            result=r.missing_reasons([date(2024,1,5),date(2024,1,11)],timelines)
            self.assertEqual(result["USDINR_CLOSE"],{"no_asof_observation":1,
                             "latest_event_older_than_7_days_or_future":1})

    def test_verified_prior_window_skips_only_existing_receipt(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        import sqlite3
        import json
        with TemporaryDirectory() as tmp:
            root=Path(tmp);(root/"results").mkdir();path=root/"context.sqlite"
            a={"factor":"USDINR_CLOSE","from":"2024-01-01","to_exclusive":"2024-05-01"}
            b={**a,"from":"2024-05-01","to_exclusive":"2024-08-01"}
            def record(item,digest):
                return {**item,"result":{"factors":{"USDINR_CLOSE":{
                    "state":"saved","receipt_sha256":digest}}}}
            (root/"results"/"banknifty_v5_daily_context_repair_fixture.json").write_text(
                json.dumps({"version":"v5_daily_context_repair_v1","manifest_sha256":"manifest",
                            "attempts":[record(a,"exists"),record(b,"missing")]}))
            with sqlite3.connect(path) as db:
                r.mc._setup(db)
                db.execute("INSERT INTO market_context_imports VALUES(?,?,?,?,?,?)",
                           ("exists","FRED:DEXINUS","archive","2024-02-01T00:00:00+00:00","fixture",1))
                db.execute("INSERT INTO market_context_raw_reports VALUES(?,?,?)",("exists","sha","fixture"))
                db.execute("INSERT INTO market_context_observations VALUES(?,?,?,?,?)",
                           ("USDINR_CLOSE","2024-01-02T00:00:00+00:00","2024-01-08T00:00:00+00:00",83.,"exists"))
            with patch.object(r.shared_market_data,"database_path",return_value=path):
                self.assertEqual(r.verified_prior_windows(root,"manifest"),{r.window_key(a):"exists"})
                self.assertEqual(r.verified_prior_windows(root,"different-manifest"),{})

    def test_round_robin_does_not_starve_other_factors(self):
        a,b,c=[{"factor":k,"from":start,"to_exclusive":"2024-05-01"}
               for k,start in (("USDINR_CLOSE","2024-03-01"),("USDINR_CLOSE","2024-01-01"),
                               ("NASDAQ_CLOSE","2024-01-01"))]
        self.assertEqual(r.fair_plan([a,b,c],("USDINR_CLOSE","NASDAQ_CLOSE")),[a,c,b])
