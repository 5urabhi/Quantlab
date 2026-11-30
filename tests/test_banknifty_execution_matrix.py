from datetime import datetime,timedelta,timezone
from unittest import TestCase
from unittest.mock import patch
import sqlite3

from workstation_api import banknifty_execution_matrix as a


class ExecutionMatrixTests(TestCase):
    def test_fixed_exit_clock_caps_every_delay_at_same_deadline(self):
        d=datetime.fromisoformat("2026-11-24T15:00:00+05:30")
        due,deadline=a.exit_clock(d,60)
        self.assertEqual(deadline.astimezone(a.p.IST).strftime("%H:%M"),"15:20")
        for delay in a.DELAYS:
            self.assertLess(due+timedelta(milliseconds=delay,seconds=a.WINDOW_SECONDS),deadline)
        self.assertEqual(a.exit_clock(d,5)[0],d+timedelta(minutes=5))

    def test_costs_reconcile_and_unresolved_not_zero(self):
        def leg(action,bid,ask,observed,paid):
            return {"action":action,"original_best_bid":bid,"original_best_ask":ask,
                    "requested_units":30,"displayed_fill_units":30,
                    "observed_depth_turnover":observed,"turnover":paid,"fees":30.}
        result={"entries":[leg("BUY",99,100,3000.,3003.)],
                "exits":[leg("SELL",110,111,3300.,3297.)],
                "exit_complete":True,"net_pnl_inr":234.}
        parts=a.breakdown(result)
        self.assertEqual(parts["spread_cost_inr"],30.)
        self.assertEqual(parts["residual_slippage_inr"],6.)
        self.assertEqual(parts["fees_inr"],60.)
        self.assertEqual(parts["net_inr"],234.)
        self.assertIsNone(a.breakdown({"net_pnl_inr":None,"exit_complete":False}))

    def test_paired_cohort_excludes_unobserved_delays(self):
        rows=[]
        for case in ("A","B"):
            for delay in a.DELAYS:
                complete=not (case=="B" and delay==5000)
                rows.append({"case_id":case,"kind":"long_ce","hold_minutes":1,"delay_ms":delay,
                             "result":{"net_pnl_inr":float(delay/10) if complete else None,
                                       "state":"complete" if complete else "exit_unobservable",
                                       "entry_complete":True,"exit_complete":complete}})
        out=a.summarize(rows)["long_ce:1m"]
        self.assertEqual(out["matched_all_delays_cases"],1)
        self.assertEqual(out["delays_ms"]["5000"]["complete"],1)
        self.assertEqual(out["delays_ms"]["5000"]["unresolved_after_entry"],1)
        self.assertEqual(out["delays_ms"]["500"]["matched_all_delays_mean_net_inr"],50.)

    def test_no_original_tables_no_fake_trades(self):
        with sqlite3.connect(":memory:") as db:
            result=a.run(db,["2026-11-24"],now=datetime(2026,11,25,tzinfo=timezone.utc))
        self.assertEqual(result["scenario_count"],0)
        self.assertEqual(result["state"],"insufficient_observed_quote_windows")
        self.assertEqual(result["decision_states"],{"source_tables_unavailable":len(a.CLOCKS)})
        self.assertFalse(result["broker_orders_enabled"])

    def test_contract_terms_frozen_before_future_lookup(self):
        d=datetime.fromisoformat("2026-11-24T10:00:00+05:30")
        candidate={"strategy":"LONG_OPTION","lots":1,
                   "legs":[{"identity":"NSE_FNO:1001","terms":["2026-11-24",63000.,"CE",30]}]}
        later={"expiry":"2026-11-24","strike":63001.,"option_type":"CE","lot_size":30}
        def replay(**kw):
            row,error=kw["first_book"]("NSE_FNO:1001",d,d+timedelta(seconds=5),d+timedelta(minutes=3))
            self.assertIsNone(row);self.assertEqual(error,"first_book_contract_terms_changed")
            self.assertEqual(kw["fixed_fee_per_side"],30.)
            return {"state":"entry_unobservable","net_pnl_inr":None}
        with patch.object(a.r,"_first_on_db",return_value=(later,None)),patch.object(a.r,"replay",side_effect=replay):
            result=a.scenario(None,candidate,d,5,2000,100000.,5.,d+timedelta(minutes=10))
        self.assertIsNone(result["net_pnl_inr"])
