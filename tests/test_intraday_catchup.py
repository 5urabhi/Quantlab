"""Offline regressions for bounded mid-session startup repairs."""
from datetime import datetime,timedelta,timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
import json

import pandas as pd

from index_research import dhan_data
from workstation_api import (intraday_catchup as c,data_maintenance as dm,
    dhan_workspace as dw,index_spot,cockpit_sources as cs,service)


class IntradayCatchupTests(TestCase):
    def setUp(self):
        tmp=TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p=patch.object(service,"DATA",Path(tmp.name)/"data")
        p.start();self.addCleanup(p.stop)
        self.now=datetime(2026,11,26,4,0,tzinfo=timezone.utc) # 09:30 IST
        self.day="2026-11-26"
        self.end="2026-11-27"
        self.cfg={**dm.DEFAULT,"enabled":True,"constituents":False,"options":False}
        for p in (patch.object(dm,"_now",return_value=self.now),
                  patch.object(dm,"config",return_value=self.cfg),
                  patch.object(dm,"live_pressure",return_value=None),
                  patch.object(c.recorder_storage,"allow",return_value=True),
                  patch.object(dm.history_budget,"BUDGET",dm.history_budget.HistoryBudget())):
            p.start();self.addCleanup(p.stop)
        stopped=dm.STOP.is_set();dm.STOP.clear()
        self.addCleanup(dm.STOP.set if stopped else dm.STOP.clear)

    @staticmethod
    def frame(inst,day,periods):
        return pd.DataFrame({"datetime":pd.date_range(day+" 09:15",periods=periods,freq="min",tz="Asia/Kolkata"),
            "open":100.,"high":102.,"low":99.,"close":101.,"volume":100,
            "security_id":inst.security_id,"exchange_segment":inst.exchange_segment})

    def test_launch_target_counts_only_completed_regular_minutes(self):
        target=c.target(self.now)
        self.assertEqual(target["session_ist"],self.day)
        self.assertEqual(target["index_expected"],14)
        self.assertEqual(target["cutoff_utc"],"2026-11-26T03:59:00+00:00")
        self.assertIsNone(c.target(self.now-timedelta(minutes=16)))
        self.assertIsNone(c.target(self.now+timedelta(days=2)))
        self.assertIsNone(c.target(self.now+timedelta(hours=7)))

    def test_opt_in_and_persistent_cooldown(self):
        self.assertFalse(c.begin({**self.cfg,"enabled":False},self.now))
        self.assertTrue(c.begin(self.cfg,self.now))
        self.assertTrue(c.due(self.cfg,self.now))
        self.assertFalse(c.due({**self.cfg,"constituents":True},self.now))
        report=c.status()
        report.update(reason="provider_rate_limit",state="partial",
                      next_due_utc=(self.now+timedelta(minutes=15)).isoformat())
        c._save(report)
        self.assertTrue(c.begin(self.cfg,self.now+timedelta(minutes=1)))
        self.assertFalse(c.due(self.cfg,self.now+timedelta(minutes=1)))

    def test_index_receipt_only_missing_and_completed_minutes(self):
        self.assertTrue(c.begin(self.cfg,self.now))
        with patch.object(c.dhan_auth,"check_profile",return_value={"ok":True}), \
             patch.object(c,"_index_slots",side_effect=[14,0,14]), \
             patch.object(cs,"download_spot",return_value={"status":"complete"}) as download:
            result=c.run(now=self.now)
        self.assertEqual(result["state"],"checked")
        self.assertEqual(download.call_count,1)
        self.assertEqual(download.call_args.args,("INDEX:NIFTY50",self.day,self.end))
        self.assertEqual(download.call_args.kwargs["completed_before_utc"],"2026-11-26T03:59:00+00:00")
        self.assertFalse(c.due(self.cfg,self.now))
        self.assertEqual(c.status()["sources"]["INDEX:BANKNIFTY"]["missing"],0)

    def test_rate_limit_stops_before_next_index(self):
        c.begin(self.cfg,self.now)
        with patch.object(c.dhan_auth,"check_profile",return_value={"ok":True}), \
             patch.object(c,"_index_slots",return_value=0), \
             patch.object(cs,"download_spot",side_effect=ValueError("HTTP 429")) as download:
            result=c.run(now=self.now)
        self.assertEqual(download.call_count,1)
        self.assertEqual(result["reason"],"provider_rate_limit")
        self.assertFalse(c.due(self.cfg,self.now+timedelta(minutes=1)))

    def test_cash_catchup_does_not_claim_closed_day_coverage(self):
        row={"id":"NSE_EQ:1333","security_id":"1333","exchange_segment":"NSE_EQ","symbol":"HDFCBANK"}
        cutoff=c.target(self.now)["cutoff_utc"]
        def fetch(inst,*args,**kwargs):return self.frame(inst,self.day,17)
        with patch.object(dw,"download_candles",side_effect=fetch) as call:
            result=dw._fetch_history(row,self.day,self.end,1,catchup_cutoff=cutoff)
            self.assertEqual(result["current_session"],{"observed":14,"expected":14,"requested":True})
            again=dw._fetch_history(row,self.day,self.end,1,catchup_cutoff=cutoff)
            self.assertEqual(again["status"],"cached")
            self.assertEqual(call.call_count,1)
        file=dw._history_file(row,1)
        receipt=json.loads(file.with_suffix(".json").read_text())
        self.assertEqual(receipt["coverage"],[])
        self.assertEqual(len(pd.read_csv(file)),14)
        self.assertEqual(receipt["current_session_completed_before_utc"],cutoff)
        with patch.object(dw,"download_candles",side_effect=fetch) as closing:
            dw._fetch_history(row,self.day,self.end,1)
        self.assertEqual(closing.call_count,1)
        self.assertEqual(json.loads(file.with_suffix(".json").read_text())["coverage"],[[self.day,self.end]])

    def test_current_index_snapshot_preserves_earlier_chart_history(self):
        instrument=dhan_data.Instrument("BANKNIFTY_INDEX","25","IDX_I","INDEX")
        root=service.DATA/"dhan"/"index_spot"
        dhan_data.save_download(self.frame(instrument,"2026-11-25",375),instrument,
                                root/"batch_0000000000000001","2026-11-25",self.day,1)
        cutoff=c.target(self.now)["cutoff_utc"]
        with patch.object(index_spot,"resolve_with_evidence",return_value=(instrument,"fixture")), \
             patch.object(index_spot,"download_candles",return_value=self.frame(instrument,self.day,17)):
            result=index_spot.download({"id":"batch_0000000000000002","selection":"banknifty_pit",
                "from_date":self.day,"to_date":self.end,"interval":1,"completed_before_utc":cutoff})
        self.assertEqual(result["rows"],14)
        receipt=json.loads((service.DATA/result["manifest"]).read_text())
        self.assertEqual(receipt["completed_before_utc"],cutoff)
        merged=cs.series("INDEX:BANKNIFTY",limit=500)
        self.assertEqual(len(merged["rows"]),389)
        self.assertEqual(merged["rows"][0]["session_ist"],"2026-11-25")
        self.assertEqual(merged["rows"][-1]["session_ist"],self.day)
        self.assertEqual(len(merged["source_file_sha256s"]),2)
