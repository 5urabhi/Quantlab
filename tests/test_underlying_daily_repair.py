"""Offline daily repair regression checks."""
import os
from datetime import date, datetime, timedelta, timezone
from unittest import TestCase, main
from unittest.mock import patch
from workstation_api import underlying_session_repair as r, shared_market_data as shared

class DailyRepairTests(TestCase):
    def test_reject_nonbank_and_index(self):
        now=datetime(2026,11,29,21,tzinfo=timezone.utc)
        for identity in (r.TARGET,"NSE_EQ:999999"):
            with self.assertRaises(ValueError):
                r.validate_daily(identity,"2026-11-26",r.TARGET,True,now=now)

    def test_missing_daily_forced_refresh_separate_cooldown(self):
        day="2026-11-26";start=date.fromisoformat(day);stop=start+timedelta(days=1)
        row={"id":"NSE_EQ:1023"}
        def download(batch,**kw):
            self.assertEqual(kw["repair_dates_by_identity"],{row["id"]:[day]})
            kw["on_request"](row["id"],start,stop)
            return {"status":"completed","counts":{"complete":1}}
        with patch.object(r,"validate_daily",return_value=(start,stop)), \
             patch.dict(os.environ,{"DHAN_ACCESS_TOKEN":"test"}), \
             patch.object(r,"index_count",return_value=375), \
             patch.object(r,"catalog_identity",return_value=row), \
             patch.object(r,"daily_count",side_effect=[0,1]), \
             patch.object(r,"provider_guard",return_value={}), \
             patch.object(r.dw,"create_batch",return_value={"id":"batch_test"}) as create, \
             patch.object(r.dw,"run_batch",side_effect=download), \
             patch.object(r,"mark_request") as mark, \
             patch.object(shared,"ingest_cached",return_value={"rows_appended":1}):
            out=r.run_daily(row["id"],day,r.TARGET,True)
        self.assertEqual(out["status"],"complete")
        self.assertIsNone(create.call_args.args[5])
        mark.assert_called_once_with("daily:"+row["id"]+"|"+day)

    def test_existing_daily_skips_provider(self):
        day="2026-11-26";start=date.fromisoformat(day)
        with patch.object(r,"validate_daily",return_value=(start,start+timedelta(days=1))), \
             patch.dict(os.environ,{"DHAN_ACCESS_TOKEN":"test"}), \
             patch.object(r,"index_count",return_value=375), \
             patch.object(r,"catalog_identity",return_value={}), \
             patch.object(r,"daily_count",return_value=1), \
             patch.object(r.dw,"create_batch") as create:
            out=r.run_daily("NSE_EQ:1023",day,r.TARGET,True)
        self.assertEqual(out["status"],"skipped_already_complete")
        create.assert_not_called()

if __name__=="__main__":main()
