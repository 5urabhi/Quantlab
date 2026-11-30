from datetime import datetime,timedelta
from unittest import TestCase
from workstation_api import banknifty_position_sizing as s

NOW=datetime.fromisoformat("2026-11-24T10:30:00+05:30")

def book(identity="NSE_FNO:1001",strike=63000.,side="CE",bid=299.,ask=300.,qty=1200,bidqty=None,stamp=NOW):
    return {"identity":identity,"strike":strike,"option_type":side,"expiry":"2026-11-24",
            "lot_size":30,"stamp":stamp,"received_utc":stamp.isoformat(),"digest":"fixture",
            "bid":bid,"ask":ask,"book":{"bid":[{"price":bid,"quantity":qty if bidqty is None else bidqty}],
                                      "ask":[{"price":ask,"quantity":qty}]}}

def choose(books,*,strategy="LONG_OPTION",capital=100000.,budget=20000.,max_lots=3):
    return s.choose(strategy,books,NOW,capital=capital,max_modeled_loss=budget,
                    max_lots=max_lots,participation_pct=25.,slippage_bps=0.,fixed_fee_per_side=30.)

class PositionSizingTests(TestCase):
    def test_largest_whole_lot_with_fee_reserve(self):
        out=choose([book()])
        self.assertEqual(out["selected_lots"],2)
        self.assertEqual(out["selected_budget"]["modeled_loss_proxy_inr"],18060.)
        self.assertEqual(out["ladder"][2]["reason"],"modeled_loss_limit")
        self.assertEqual(choose([book()],budget=9059.)["selected_lots"],0)
        self.assertEqual(choose([book()],budget=9060.)["selected_lots"],1)

    def test_roundtrip_depth_caps_size(self):
        out=choose([book(qty=1200,bidqty=240)])
        self.assertEqual(out["selected_lots"],2)
        self.assertEqual(out["ladder"][2]["reason"],"roundtrip_depth_insufficient")
        out=choose([book(qty=119)])
        self.assertEqual(out["selected_lots"],0)
        self.assertEqual(out["ladder"][0]["reason"],"entry_depth_insufficient")

    def test_spread_funding_and_loss_are_separate(self):
        legs=[book(),book("NSE_FNO:1002",63100.,bid=199.,ask=200.)]
        out=choose(legs,strategy="bull_call_debit",budget=7000.)
        self.assertEqual(out["selected_lots"],2)
        self.assertEqual(out["selected_budget"]["gross_buy_funding_with_exit_fee_reserve_inr"],18090.)
        self.assertEqual(out["selected_budget"]["modeled_loss_proxy_inr"],6180.)
        blocked=choose(legs,strategy="bull_call_debit",capital=8000.,budget=7000.)
        self.assertEqual(blocked["selected_lots"],0)
        self.assertEqual(blocked["ladder"][0]["reason"],"capital_funding_limit")
        self.assertFalse(out["actual_max_loss_certified"])

    def test_stale_future_and_exhausted_budget(self):
        self.assertEqual(choose([book(stamp=NOW+timedelta(seconds=1))])["selected_lots"],0)
        self.assertEqual(choose([book(stamp=NOW-timedelta(seconds=9))])["selected_lots"],0)
        self.assertEqual(choose([book()],budget=0)["reason"],"modeled_loss_budget_exhausted")
        with self.assertRaises(ValueError):choose([book()],budget=100001.)
        with self.assertRaises(ValueError):choose([book()],max_lots=True)
        legs=[book(),book("NSE_FNO:1002",63100.,bid=199.,ask=200.,stamp=NOW-timedelta(seconds=3))]
        self.assertEqual(choose(legs,strategy="bull_call_debit")["reason"],"unsynchronized_predecision_legs")
