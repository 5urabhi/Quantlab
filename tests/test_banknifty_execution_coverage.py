from datetime import datetime,timedelta,timezone
from unittest import TestCase
from unittest.mock import patch
import sqlite3
from workstation_api import banknifty_execution_coverage as c, banknifty_execution_matrix as m

NOW=datetime.fromisoformat("2026-11-24T10:30:00+05:30")
DAY="2026-11-24"
ID="NSE_FNO:1001"
TERMS=["2026-11-24",63000.,"CE",30]

class CoverageTests(TestCase):
    def test_later_book_is_diagnostic_only_and_deadline_bound(self):
        stamp=NOW+timedelta(seconds=12)
        row={"stamp":stamp,"received_utc":stamp.isoformat(),"digest":"fixture",
             "expiry":TERMS[0],"strike":TERMS[1],"option_type":TERMS[2],"lot_size":TERMS[3]}
        with patch.object(m.r,"_first_on_db",return_value=(row,None)) as first:
            out=c.diagnose_window(None,ID,TERMS,NOW,NOW+timedelta(seconds=5),
                NOW+timedelta(seconds=20),{},NOW+timedelta(minutes=1))
        self.assertEqual(out["state"],"later_book_outside_original_window")
        self.assertFalse(out["wider_window_support"]["5"])
        self.assertTrue(out["wider_window_support"]["15"])
        self.assertLess(first.call_args.args[3],NOW+timedelta(seconds=20))

    def test_no_observations_no_recovery(self):
        with patch.object(m.r,"_first_on_db",return_value=(None,"no_book_in_fixed_window")):
            out=c.diagnose_window(None,ID,TERMS,NOW,NOW+timedelta(seconds=5),
                NOW+timedelta(minutes=2),{},NOW+timedelta(minutes=2))
        self.assertFalse(any(out["wider_window_support"].values()))
        self.assertIsNone(out["first_original_book_delay_seconds"])

    def test_latest_selection_uses_only_earlier_intentions(self):
        with sqlite3.connect(":memory:") as db:
            db.execute("CREATE TABLE auto_banknifty_depth_selections(session_id TEXT,changed_utc TEXT,identity TEXT)")
            for when,identity in ((NOW-timedelta(seconds=2),ID),(NOW+timedelta(seconds=2),"NSE_FNO:1002")):
                db.execute("INSERT INTO auto_banknifty_depth_selections VALUES(?,?,?)",
                    ("auto20_20261124_a",when.isoformat(),identity))
            data=c.load_selections(db,[DAY])
        self.assertEqual(c.selected_at(data,ID,NOW),"listed_in_latest_selection")
        self.assertEqual(c.selected_at(data,ID,NOW+timedelta(seconds=3)),"not_listed_in_latest_selection")
        self.assertEqual(c.selected_at(data,ID,NOW-timedelta(seconds=3)),"selection_evidence_unavailable")

    def test_regime_prefix_and_prior_dates_only(self):
        bars={i:(100.,102.,99.,101.,0.) for i in range(375)}
        prior="2026-11-23";future="2026-11-25"
        index={DAY:bars,prior:bars,future:bars}
        desc={"regime":"range","vol_state":"normal","pattern":"other","regime_features":[1.]}
        with patch.object(c.regime,"describe",return_value=desc) as describe:
            out=c.describe_at(index,DAY,"10:30",[prior,future])
        passed,day,minute,days=describe.call_args.args
        self.assertEqual(minute,74)
        self.assertEqual(max(passed[DAY]),74)
        self.assertNotIn(future,passed)
        self.assertEqual(days,[prior])
        self.assertFalse(out["index_receipt_time_certified"])
        self.assertEqual(c.describe_at(index,DAY,"09:30",[])["state"],"warmup")

    def test_empty_matrix_no_fake_action_rewards(self):
        with sqlite3.connect(":memory:") as db:
            report=m.run(db,[DAY],now=NOW+timedelta(days=1))
            out=c.run(db,report,{},[DAY],now=NOW+timedelta(days=1))
        self.assertEqual(out["source_complete_scenarios"],0)
        self.assertFalse(out["rl_training_ready"])
        self.assertEqual(out["regime_action_cohort"]["later_outcomes"],[])
        self.assertEqual(len(out["regime_action_cohort"]["observations"]),len(m.CLOCKS))

    def test_frozen_matrix_rejects_missing_scenario(self):
        candidate={"kind":"long_ce","strategy":"LONG_OPTION","decision_utc":NOW.isoformat(),
                   "chain_known_utc":(NOW-timedelta(seconds=1)).isoformat(),
                   "legs":[{"identity":ID,"known_utc":(NOW-timedelta(seconds=1)).isoformat(),"terms":TERMS}]}
        with sqlite3.connect(":memory:") as db,patch.object(m,"select_at",return_value=([candidate],"selected")),\
             patch.object(m,"scenario",return_value={"state":"entry_unobservable","net_pnl_inr":None}):
            # Only build valid candidate times via select_at, one decision.
            def pick(db,decision,*args):
                return ([candidate],"selected") if decision==NOW else ([],"unavailable")
            with patch.object(m,"select_at",side_effect=pick):
                report=m.run(db,[DAY],now=NOW+timedelta(days=1))
        c.validate(report)
        report["cases"].pop()
        report["scenario_count"]-=1
        with self.assertRaises(ValueError):c.validate(report)
