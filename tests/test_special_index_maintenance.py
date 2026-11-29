from datetime import date,datetime,timezone
from unittest import TestCase
from unittest.mock import patch
from workstation_api import data_maintenance as m

class SpecialIndexMaintenanceTests(TestCase):
    def test_excludes_special_session_but_keeps_normal_missing_day(self):
        start=date(2026,11,7);stop=date(2026,11,11)
        special={i:None for i in range(305,375)}
        regular={i:None for i in range(374)}
        source={"coverage":[(start,stop)],"days":{"2026-11-08":special,"2026-11-09":regular}}
        now=datetime(2026,11,29,12,tzinfo=timezone.utc)
        plan,missing=m._index_plan(source,{"complete":{}},start,stop,"INDEX:BANKNIFTY",{},now)
        self.assertEqual(missing,["2026-11-09"])
        self.assertEqual(plan,[(date(2026,11,9),date(2026,11,10),"INDEX:BANKNIFTY|2026-11-09")])

    def test_reports_special_without_regular_partial_or_retry(self):
        now=datetime(2026,11,29,12,tzinfo=timezone.utc)
        stop=date(2026,11,28)
        start=m._local(now).date()-m.timedelta(days=365)
        source={"days":{"2026-11-08":{i:None for i in range(305,375)}},
                "complete":{},"coverage":[(start,stop)],"rejected_receipts":0,"omitted_receipts":0}
        with patch.object(m.mp,"_history",return_value=source),patch.object(m.cockpit_sources,"download_spot") as fetch:
            out=m._index_pass({"index_days":365},{},now,stop,None,lambda:False)
        fetch.assert_not_called()
        self.assertTrue(all(x["state"]=="checked" for x in out.values()))
        self.assertTrue(all(x["partial_observed_sessions"]==0 for x in out.values()))
        self.assertTrue(all(x["special_sessions"][0]["reviewed_observed_grid_match"] for x in out.values()))
        source["days"]["2026-11-08"].pop(305)
        with patch.object(m.mp,"_history",return_value=source),patch.object(m.cockpit_sources,"download_spot") as fetch:
            out=m._index_pass({"index_days":365},{},now,stop,None,lambda:False)
        fetch.assert_not_called()
        self.assertTrue(all(x["state"]=="partial" and x["special_session_review_required"] for x in out.values()))
