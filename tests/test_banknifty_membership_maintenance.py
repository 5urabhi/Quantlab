from datetime import date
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
