"""Underlying coverage/feature audit and guarded repair tests, no network."""
from datetime import date,datetime,timedelta,timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
import os

import numpy as np

from scripts import audit_banknifty_underlying as a
from workstation_api import underlying_session_repair as r


def bars(price=100.):
    c=price+np.arange(375)*.002
    return np.column_stack((c,c+.1,c-.1,c,np.full(375,100.)))


class UnderlyingAuditTests(TestCase):
    def test_reviewed_calendar_strict_and_unknown_weekday_not_missing(self):
        start=date(2026,8,3);stop=start+timedelta(days=4)
        p=bars();p[100:]=np.nan
        indices={a.TARGET:{"2026-08-03":bars(),"2026-08-04":p},
                 "INDEX:NIFTY50":{"2026-08-04":bars()}}
        regular,meta=a.session_evidence(indices,start,stop,{})
        self.assertEqual(regular,["2026-08-03","2026-08-04"])
        self.assertEqual(meta["unclassified_weekdays"],["2026-08-05","2026-08-06"])
        with TemporaryDirectory() as tmp:
            path=Path(tmp)/"calendar.csv"
            path.write_text("session_date,state\n2026-08-03,REGULAR\n")
            with self.assertRaises(ValueError):a.reviewed_calendar(path,start,stop,"reviewed calendar")
            path.write_text("session_date,state\n2026-08-03,REGULAR\n2026-08-04,REGULAR\n2026-08-05,CLOSED\n2026-08-06,SPECIAL\n")
            states,meta=a.reviewed_calendar(path,start,stop,"reviewed calendar")
            self.assertEqual(states["2026-08-05"],"CLOSED")
            self.assertEqual(len(meta["sha256"]),64)

    def test_cash_cas_gap_ranges_and_unknown_source_not_counted(self):
        b=bars();b[120:123]=np.nan;b[360:]=np.nan
        day="2026-08-03";identity="NSE_EQ:1333";parts={"training":[day]}
        stat,rows=a.summarize_rows(identity,{day:b},[day],parts,{"state":"verified"})
        self.assertEqual(rows[0]["scheduled_slots"],360)
        self.assertEqual(rows[0]["observed_slots"],357)
        self.assertEqual(rows[0]["missing_ranges_slots_end_exclusive"],[[120,123]])
        self.assertEqual(rows[0]["missing_ranges_ist_end_exclusive"],[["11:15","11:18"]])
        self.assertAlmostEqual(stat["partitions"]["training"]["coverage_fraction"],357/360)
        stat,rows=a.summarize_rows(identity,{},[day],parts,{"state":"unverified"})
        self.assertIsNone(stat["partitions"]["training"]["coverage_fraction"])
        self.assertIsNone(rows[0]["observed_slots"])
        self.assertEqual(rows[0]["state"],"not_verified")

    def test_nonmember_inventory_does_not_assume_listing_or_membership(self):
        day="2026-08-03";parts={"training":[day]}
        stats,rows=a.summarize_rows("NSE_EQ:999",{day:bars()},[],parts,{"state":"verified"})
        self.assertFalse(rows[0]["expected"])
        self.assertEqual(rows[0]["state"],"observed_outside_expected")
        self.assertIsNone(stats["partitions"]["training"]["coverage_fraction"])

    def test_synchronized_members_and_weight_availability(self):
        day="2026-08-03";dates=[day]
        membership={day:{"HDFC":"NSE_EQ:1333","OTHER":"NSE_EQ:999","THIRD":"NSE_EQ:123"}}
        b=bars();b[360:]=np.nan
        stocks={"NSE_EQ:1333":{day:b},"NSE_EQ:999":{day:bars()},"NSE_EQ:123":{day:bars()}}
        weights={day:{"NSE_EQ:1333":.5,"NSE_EQ:999":.3,"NSE_EQ:123":.2}}
        x=a.member_alignment(membership,weights,dates,{day:bars()},stocks,{"evaluation":dates})
        row=x["by_session"][day]
        self.assertEqual(row["scheduled_member_slots"],360+375*2)
        self.assertEqual(row["all_members_synchronized_target_slots"],375)
        self.assertEqual(row["weighted_all_member_target_slots"],360)
        self.assertTrue(row["weights_supported"])
        y=a.member_alignment({}, {},dates,{day:bars()},stocks,{"evaluation":dates})
        self.assertEqual(y["by_session"][day]["all_members_synchronized_target_slots"],0)

    def test_actual_feature_prefix_and_gap_and_corporate_action_flag(self):
        first="2026-07-30";second="2026-07-31";b=bars(75.)
        b[100:102]=np.nan
        data={first:bars(100.),second:b}
        result=a.feature_sample("NSE_EQ:1333",data,{"training":[first,second]})["training"]
        self.assertEqual(result["state"],"sample_pass",result["failures"])
        self.assertEqual(result["prefix_checks"],6)
        self.assertGreater(result["finite_feature_counts"]["ema21_distance_pct"],0)
        self.assertGreater(result["finite_feature_counts"]["cpr_pivot_distance_pct"],0)
        flags=a.anomaly_flags("NSE_EQ:1333",data)
        self.assertEqual(flags["flag_count"],1)
        self.assertFalse(flags["adjustment_certified"])

    def test_repair_plan_requires_verified_sources_and_regular_evidence(self):
        day="2026-08-03";parts={"training":[day]}
        partial=bars();partial[20:30]=np.nan
        _,index_rows=a.summarize_rows(a.TARGET,{day:partial},[day],parts,{"state":"verified"})
        _,eq_rows=a.summarize_rows("NSE_EQ:1333",{},[day],parts,{"state":"absent"})
        idx={a.TARGET:{day:partial},"INDEX:NIFTY50":{day:bars()}}
        plan=a.repair_plan(index_rows+eq_rows,{day},idx[a.TARGET],idx)
        self.assertEqual(len(plan),1);self.assertEqual(plan[0]["evidence_identity"],"INDEX:NIFTY50")
        bad=a.repair_plan(index_rows,{day},idx[a.TARGET],idx,source_meta={a.TARGET:{"rejected_receipts":{"x":"bad"}}})
        self.assertIsNone(bad[0]["evidence_identity"])

    def test_underlying_orchestration_never_reads_options(self):
        day="2026-08-03";start=date.fromisoformat(day);stop=start+timedelta(days=1)
        idx={day:bars()};stocks={"NSE_EQ:1333":{day:bars()}}
        membership={day:{"HDFCBANK":"NSE_EQ:1333"}}
        with patch.object(a,"read_index",return_value=(idx,{"state":"verified"})), \
             patch.object(a.f,"load_membership",return_value=(stocks,membership,{},{"source_hashes":{}})), \
             patch.object(a,"equity_ids",return_value=list(stocks)), \
             patch.object(a,"read_equity",return_value=(stocks["NSE_EQ:1333"],{"state":"verified"})), \
             patch.object(a.hist,"load_options",side_effect=AssertionError("Options must not be read")), \
             patch.object(a.d.m,"load_sources",side_effect=AssertionError("Mixed loader must not be used")):
            report,rows=a.run_audit(start,stop,{},{"state":"test"},lambda _:None,include_global=False)
        self.assertEqual(report["options"],"excluded_no_option_read_or_download")
        self.assertFalse(report["training_ready"])
        self.assertEqual(report["feature_sample_failures"],0)
        self.assertEqual(report["missing_weights_member_dates"],[day])
        self.assertTrue(rows)


class RepairDiagnosisTests(TestCase):
    def test_classifies_no_evidence_retention_cooldown_and_eligible(self):
        now=datetime(2026,11,28,12,tzinfo=timezone.utc)
        def item(day,identity=a.TARGET,evidence="INDEX:NIFTY50"):
            return {"identity":identity,"session":day,"evidence_identity":evidence,"missing_slots":3}
        report={"sources":{"INDEX:FINNIFTY":{"rejected_receipts":{"x":"bad"}}},
                "repair_plan":[item("2021-11-26"),item("2026-11-23",evidence=None),
                  item("2026-11-24","INDEX:FINNIFTY",None),item("2026-11-25"),item("2026-11-26")]}
        eligible,diag=a.repair_eligibility(report,{a.TARGET+"|2026-11-25":now.isoformat()},now)
        self.assertEqual([x["session"] for x in eligible],["2026-11-26"])
        self.assertEqual(diag["counts"],{"outside_current_retention":1,"missing_regular_session_evidence":1,
            "rejected_source_receipts_review":1,"shared_repair_cooldown":1,"eligible":1})
        self.assertEqual(diag["examples"]["shared_repair_cooldown"][0]["next_eligible_utc"],(now+timedelta(days=7)).isoformat())

    def test_saved_plan_scope_and_old_backend_block_before_credentials(self):
        from scripts import prepare_banknifty_data as prep
        from workstation_api import data_maintenance as dm
        report={"sources":{},"repair_plan":[
            {"identity":a.TARGET,"session":"2026-11-26","missing_slots":1,"evidence_identity":"INDEX:NIFTY50"},
            {"identity":"INDEX:NIFTY50","session":"2026-11-26","missing_slots":1,"evidence_identity":a.TARGET}]}
        health={"ok":True,"mode":"local","read_only_market_data":True,"broker_orders_enabled":False}
        now=datetime(2026,11,29,6,tzinfo=timezone.utc)
        class FixedDateTime(datetime):
            @classmethod
            def now(cls,tz=None):return now.astimezone(tz) if tz else now.replace(tzinfo=None)
        with patch.object(a,"datetime",FixedDateTime),patch.object(dm,"_state",return_value={}), \
             patch.object(prep,"require_offhours"),patch.object(prep,"api",side_effect=[health,{"paths":{}}]) as api, \
             patch.object(prep,"job") as job:
            with self.assertRaisesRegex(prep.Pause,"Restart the updated workstation"):
                a.repair(report,27,Path("."),lambda:None,scope="banks")
        self.assertEqual(report["repair_plan_eligible_now"],2)
        self.assertEqual(report["repair_scope_eligible_now"],1)
        self.assertEqual([x.args[0] for x in api.call_args_list],["/api/health","/api/openapi.json"])
        job.assert_not_called()

    def test_saved_plan_only_calls_bank_jobs_and_displays_failure(self):
        from scripts import prepare_banknifty_data as prep
        from workstation_api import data_maintenance as dm
        report={"sources":{},"repair_plan":[
            {"identity":a.TARGET,"session":"2026-11-26","missing_slots":1,"evidence_identity":"INDEX:NIFTY50"},
            {"identity":"NSE_EQ:1333","session":"2026-11-26","missing_slots":1,"evidence_identity":a.TARGET},
            {"identity":"INDEX:NIFTY50","session":"2026-11-26","missing_slots":1,"evidence_identity":a.TARGET}]}
        now=datetime(2026,11,29,6,tzinfo=timezone.utc)
        class FixedDateTime(datetime):
            @classmethod
            def now(cls,tz=None):return now.astimezone(tz) if tz else now.replace(tzinfo=None)
        health={"ok":True,"mode":"local","read_only_market_data":True,"broker_orders_enabled":False}
        routes={"paths":{"/api/dhan/underlying-session-repair":{"post":{}}}}
        with patch.object(a,"datetime",FixedDateTime),patch.object(dm,"_state",return_value={}), \
             patch.object(prep,"require_offhours"),patch.object(prep,"api",side_effect=[health,routes,{"ok":True}]), \
             patch.object(prep,"job",side_effect=prep.Failed("Local workstation HTTP 404 at /api/dhan/underlying-session-repair")) as job:
            attempts=a.repair(report,27,Path("."),lambda:None,scope="banks")
        self.assertEqual(report["repair_scope_eligible_now"],2)
        self.assertEqual(len(attempts),1)
        self.assertIn("HTTP 404",attempts[0]["reason"])
        self.assertEqual(job.call_args.args[1]["identity"],a.TARGET)

    def test_no_eligible_repairs_never_calls_local_api(self):
        from scripts import prepare_banknifty_data as prep
        from workstation_api import data_maintenance as dm
        report={"repair_plan":[],"sources":{}}
        with patch.object(dm,"_state",return_value={}),patch.object(prep,"api",side_effect=AssertionError("No API needed")):
            attempts=a.repair(report,12,Path("."),lambda:None)
        self.assertEqual(attempts,[])
        self.assertEqual(report["repair_plan_eligible_now"],0)


class UnderlyingRepairTests(TestCase):
    def test_reject_options_future_wrong_evidence_and_live_window(self):
        now=datetime(2026,11,28,12,tzinfo=timezone.utc)
        self.assertEqual(r.validate(r.TARGET,"2026-11-26","INDEX:NIFTY50",True,now=now)[0],date(2026,11,26))
        for identity,day,evidence,confirm in [
            ("NSE_FNO:123","2026-11-26",r.TARGET,True),
            (r.TARGET,"2026-11-29",r.TARGET,True),
            ("NSE_EQ:1333","2026-11-26","INDEX:NIFTY50",True),
            (r.TARGET,"2026-11-26",r.TARGET,False)]:
            with self.assertRaises(ValueError):r.validate(identity,day,evidence,confirm,now=now)
        with self.assertRaises(ValueError):
            r.validate(r.TARGET,"2026-11-26",r.TARGET,True,
                       now=datetime(2026,11,27,5,tzinfo=timezone.utc))

    def test_complete_session_skips_provider_and_cooldown(self):
        day="2026-11-26";start=date.fromisoformat(day)
        with patch.object(r,"validate",return_value=(start,start+timedelta(days=1))), \
             patch.dict(os.environ,{"DHAN_ACCESS_TOKEN":"synthetic-test"}), \
             patch.object(r,"provider_guard",return_value={}), \
             patch.object(r,"index_count",return_value=375), \
             patch.object(r,"mark_request") as mark,patch.object(r.cs,"download_spot") as download:
            result=r.run(r.TARGET,day,"INDEX:NIFTY50",True)
        self.assertEqual(result["status"],"skipped_already_complete")
        mark.assert_not_called();download.assert_not_called()

    def test_equity_repair_forces_checked_partial_window_and_reverifies(self):
        day="2026-11-26";start=date.fromisoformat(day)
        def download(batch,**kwargs):
            self.assertEqual(kwargs["repair_dates_by_identity"],{"NSE_EQ:1333":[day]})
            kwargs["on_request"]("NSE_EQ:1333",start,start+timedelta(days=1))
            return {"status":"completed","counts":{"complete":1}}
        with patch.object(r,"validate",return_value=(start,start+timedelta(days=1))), \
             patch.dict(os.environ,{"DHAN_ACCESS_TOKEN":"synthetic-test"}), \
             patch.object(r,"provider_guard",return_value={}), \
             patch.object(r,"index_count",return_value=375), \
             patch.object(r,"equity_count",side_effect=[355,360]), \
             patch.object(r,"catalog_identity",return_value={}), \
             patch.object(r.dw,"create_batch",return_value={"id":"batch_test"}) as create, \
             patch.object(r.dw,"run_batch",side_effect=download),patch.object(r,"mark_request") as mark:
            result=r.run("NSE_EQ:1333",day,r.TARGET,True)
        self.assertEqual(result["status"],"complete")
        self.assertEqual(result["observed_slots_before"],355)
        self.assertEqual(result["observed_slots_after"],360)
        self.assertEqual(create.call_args.args[0],"selected")
        mark.assert_called_once_with("NSE_EQ:1333|"+day)
