from datetime import datetime,timedelta
from unittest import TestCase
from unittest.mock import patch
import sqlite3

from workstation_api import banknifty_sequential_research as s

DAY="2026-11-24"
NOW=datetime.fromisoformat("2026-11-25T10:00:00+05:30")
ID="NSE_FNO:1001"


def candidate(db,decision,capital,lots,slip,*,risk_budget):
    if risk_budget<1000:return [],"no_affordable_fresh_depth_candidate"
    budget={"accepted":True,"gross_buy_funding_with_exit_fee_reserve_inr":9060.,
            "modeled_loss_proxy_inr":1000.,"immediate_roundtrip_net_inr":-90.}
    return [{"kind":"long_ce","strategy":"LONG_OPTION","lots":1,
             "decision_utc":s.p._iso(decision),"chain_known_utc":s.p._iso(decision),
             "legs":[{"identity":ID,"terms":[DAY,63000.,"CE",30],"known_utc":s.p._iso(decision),
                      "book_sha256":"fixture","bid":299.,"ask":300.}],
             "sizing":{"selected_lots":1,"capital_inr":capital,"max_modeled_loss_inr":risk_budget,
                       "selected_budget":budget}}],"selected"


def settled(db,c,decision,hold,delay,capital,slip,now,*,net=-660.):
    due,deadline=s.matrix.exit_clock(decision,hold)
    start=decision+timedelta(milliseconds=delay)
    end=due+timedelta(milliseconds=delay)
    def order(action,stamp,turnover):
        return {"identity":ID,"expiry":DAY,"strike":63000.,"option_type":"CE","lot_size":30,
                "action":action,"requested_units":30,"displayed_fill_units":30,"fees":30.,
                "received_utc":s.p._iso(stamp),"turnover":turnover,
                "cashflow":(1 if action=="SELL" else -1)*turnover-30.}
    return {"state":"complete_conditional_quote_replay","entry_complete":True,"exit_complete":True,
            "net_pnl_inr":net,"fixed_fee_per_side":30.,
            "entry_received_utc":s.p._iso(start),"exit_received_utc":s.p._iso(end),
            "exit_decision_utc":s.p._iso(due),"exit_ready_utc":s.p._iso(end),
            "exit_window_end_utc":s.p._iso(end+timedelta(seconds=5)),
            "entries":[order("BUY",start,9000.)],"exits":[order("SELL",end,9000.+60.+net)],
            "delayed_entry_budget_check":{"accepted":True,"gross_buy_funding_with_exit_fee_reserve_inr":9060.,
                                         "modeled_loss_proxy_inr":1000.}}


class SequentialTests(TestCase):
    def env(self,**kw):
        db=sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        args=dict(capital=100000.,session_loss_budget=1500.,per_position_loss=1500.,
                  max_lots=3,delay_ms=2000,slippage_bps=5.,now=NOW)
        args.update(kw)
        return s.Session(db,{},DAY,[DAY],**args)

    def test_no_future_action_mask_and_unknown_reward_censors(self):
        with patch.object(s.matrix,"select_at",side_effect=candidate),\
             patch.object(s.matrix,"scenario",return_value={"state":"exit_unobservable","entry_complete":True,"net_pnl_inr":None}) as future:
            e=self.env();obs=e.observe()
            self.assertIn("long_ce:5",obs["actions"])
            future.assert_not_called()
            obs["actions"].clear()
            step=e.step("long_ce:5")
            self.assertIsNone(step["reward_inr"])
            self.assertTrue(step["truncated"])
            self.assertFalse(step["terminated"])
            self.assertIsNone(step["next_observation"])
            self.assertIsNone(e.result()["session_net_inr"])
            self.assertIsNone(e.result()["ending_cash_inr"])
            with self.assertRaises(ValueError):e.step(s.NO_TRADE)
            future.assert_called_once()

    def test_nonoverlap_and_budget_exhaustion(self):
        with patch.object(s.matrix,"select_at",side_effect=candidate) as select,\
             patch.object(s.matrix,"scenario",side_effect=settled):
            e=self.env()
            step=e.step("long_ce:60")
            self.assertEqual(step["reward_inr"],-660.)
            self.assertEqual(step["next_observation"]["clock_ist"],"11:30")
            self.assertEqual(step["next_observation"]["cash_inr"],99340.)
            self.assertEqual(step["next_observation"]["remaining_session_loss_allowance_inr"],840.)
            self.assertEqual(step["next_observation"]["actions"],[s.NO_TRADE])
            self.assertEqual(select.call_args.kwargs["risk_budget"],840.)
            while e.status=="active":e.step(s.NO_TRADE)
            self.assertEqual(e.result()["session_net_inr"],-660.)
            self.assertEqual(e.result()["completed_trades"],1)

    def test_wins_do_not_restore_loss_allowance_or_increase_funding_cap(self):
        results=iter((-100.,200.))
        def replay(*a,**kw):return settled(*a,**kw,net=next(results))
        with patch.object(s.matrix,"select_at",side_effect=candidate),patch.object(s.matrix,"scenario",side_effect=replay):
            e=self.env()
            e.step("long_ce:5")
            out=e.step("long_ce:5")["next_observation"]
        self.assertEqual(out["cash_inr"],100100.)
        self.assertEqual(out["available_funding_inr"],100000.)
        self.assertEqual(out["remaining_session_loss_allowance_inr"],1400.)

    def test_gate_rejection_zero_but_missing_entry_not_zero(self):
        def reject(db,c,d,*args):
            return {"state":"delayed_entry_budget_rejected","entry_complete":False,
                    "entry_received_utc":s.p._iso(d+timedelta(seconds=2)),"net_pnl_inr":None}
        with patch.object(s.matrix,"select_at",side_effect=candidate),patch.object(s.matrix,"scenario",side_effect=reject):
            e=self.env()
            row=e.step("long_ce:5")
            self.assertEqual(row["reward_inr"],0.)
            self.assertFalse(row["truncated"])
            self.assertEqual(e.cash,100000.)
        with patch.object(s.matrix,"select_at",side_effect=candidate),patch.object(s.matrix,"scenario",return_value={"state":"entry_unobservable","net_pnl_inr":None}):
            e=self.env();self.assertIsNone(e.step("long_ce:5")["reward_inr"])
            self.assertEqual(e.status,"censored_unresolved_execution")

    def test_cashflow_tamper_fails_closed(self):
        def bad(*a,**kw):
            result=settled(*a,**kw);result["net_pnl_inr"]=100000.
            return result
        with patch.object(s.matrix,"select_at",side_effect=candidate),patch.object(s.matrix,"scenario",side_effect=bad):
            e=self.env()
            with self.assertRaises(ValueError):e.step("long_ce:5")
            self.assertEqual(e.cash,100000.)
            self.assertEqual(e.trades,0)

    def test_sequential_adaptive_clock_accepts_early_observed_exit(self):
        config={"exit_mode":"trailing","stop_net":500.,"target_net":300.,"trail_net":100.}
        def adaptive_replay(db,c,d,h,delay,capital,slip,now,*,exit_config):
            x=settled(db,c,d,h,delay,capital,slip,now)
            from datetime import timedelta
            maximum,_=s.matrix.exit_clock(d,h)
            first=d+timedelta(milliseconds=delay,seconds=5)
            due=first+timedelta(seconds=5)
            exit_=due+timedelta(milliseconds=delay)
            x.update(exit_decision_utc=s.p._iso(due),exit_ready_utc=s.p._iso(exit_),
                     exit_received_utc=s.p._iso(exit_),exit_window_end_utc=s.p._iso(exit_+timedelta(seconds=5)),
                     maximum_exit_decision_utc=s.p._iso(maximum),entry_window_end_utc=s.p._iso(first),
                     exit_plan={"trigger_clock_utc":s.p._iso(due),"first_monitor_utc":s.p._iso(first),
                                "maximum_exit_utc":s.p._iso(maximum),"config":exit_config,
                                "marks_are_fills":False,"exit_trigger":"loss_mark"})
            x["exits"][0]["received_utc"]=s.p._iso(exit_)
            return x
        with patch.object(s.matrix,"select_at",side_effect=candidate),patch.object(s.matrix,"scenario",side_effect=adaptive_replay):
            e=self.env(exit_config=config)
            x=e.step("long_ce:60")
        self.assertEqual(x["reward_inr"],-660.)
        self.assertEqual(x["next_observation"]["clock_ist"],"10:30")
        self.assertEqual(x["execution"]["exit_plan"]["exit_trigger"],"loss_mark")

    def test_no_source_flat_baselines_never_invent_trades(self):
        with sqlite3.connect(":memory:") as db:
            r=s.run(db,{},[DAY],[DAY],now=NOW)
        for policy in r["policies"].values():
            self.assertEqual(policy["completed_trades"],0)
            self.assertEqual(policy["all_session_net_inr"],0.)
        self.assertFalse(r["rl_training_ready"])
        self.assertFalse(r["broker_orders_enabled"])
