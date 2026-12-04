from datetime import date,datetime,timedelta,timezone
from unittest import TestCase
from workstation_api import banknifty_membership_maintenance as m

class DatedRecoveryTests(TestCase):
    def test_only_observed_regular_sessions_with_exact_membership(self):
        index={"2026-10-13":[0]*375,"2026-10-14":[0]*375,
               "2026-10-15":[0]*374,"2026-10-16":[0]*375,
               "2026-11-08":[0]*375}
        membership={"2026-10-13":{"A":"NSE_EQ:1023"},
                    "2026-10-14":{"B":"NSE_EQ:1333"},
                    "2026-10-15":{"B":"NSE_EQ:1333"},
                    "2026-11-08":{"B":"NSE_EQ:1333"}}
        minute,daily,unknown=m.session_plan(index,membership,date(2026,10,13),date(2026,11,9),
                                            date(2026,10,14),date(2026,10,13))
        self.assertEqual(minute,{"NSE_EQ:1333":["2026-10-14"]})
        self.assertEqual(daily,{"NSE_EQ:1023":["2026-10-13"],"NSE_EQ:1333":["2026-10-14"]})
        self.assertEqual(unknown,["2026-10-16"])

    def test_no_daily_when_deferred(self):
        day="2026-11-26"
        minute,daily,unknown=m.session_plan({day:[0]*375},{day:{"A":"NSE_EQ:1023"}},
                   date(2026,11,26),date(2026,11,27),date(2026,11,26),date(2026,11,27))
        self.assertEqual(minute,{"NSE_EQ:1023":[day]})
        self.assertEqual(daily,{})
        self.assertEqual(unknown,[])


    def test_daily_publication_and_old_same_day_retry_marker(self):
        day="2026-12-02";identity="NSE_EQ:1333"
        before=datetime(2026,12,2,11,tzinfo=timezone.utc) # 16:30 IST
        just_before=datetime(2026,12,2,20,29,tzinfo=timezone.utc) # 01:59 IST
        due=just_before+timedelta(minutes=1)
        key="daily:"+identity+"|"+day
        state={"repairs":{key:before.isoformat()}}
        self.assertFalse(m.daily_publication_due(day,before))
        self.assertFalse(m.daily_attempt_allowed({},identity,day,just_before))
        self.assertTrue(m.daily_attempt_allowed(state,identity,day,due))
        state["repairs"][key]=due.isoformat()
        self.assertFalse(m.daily_attempt_allowed(state,identity,day,due+timedelta(minutes=1)))
        self.assertTrue(m.daily_attempt_allowed(state,identity,day,due+timedelta(days=8)))
