import unittest
from scripts import research_spread_accounts as r


def quote(t,bid=300.,ask=305.,qty=90,digest=None):
    return (float(t),{"bid":[{"price":bid,"quantity":qty}],
                     "ask":[{"price":ask,"quantity":qty}],
                     "pair_skew_ms":0.},
            {"pair_sha256":str(t) if digest is None else digest,
             "receive_to_decision_ns":0,
             "contract":{"lot_size":30,"side":"CE"}})


def order():
    return {"buy":300.,"sell":305.,"qty":30,"budget":100000.}


class SpreadAccountTests(unittest.TestCase):
    def test_touch_does_not_fill_at_decision(self):
        p=[quote(0,299,300),quote(1,299,300),quote(2,305,306)]
        x=r.evaluate(p,[q[0] for q in p],0,order(),.25,"passive_touch")
        self.assertEqual(x["state"],"resolved_proxy")
        self.assertEqual(x["entry"],1.)
        self.assertEqual(x["end"],2.)
        self.assertEqual(x["gross"],150.)
        self.assertAlmostEqual(x["net"],150-r.cost(300,305,30)["total_estimated"])

    def test_two_distinct_through_quotes(self):
        p=[quote(1,298,299,digest="a"),quote(2,298,299,digest="a"),
           quote(3,298,299,digest="b")]
        state,found=r.next_quote(p,[q[0] for q in p],.25,4,
            lambda x:r.top(x,"ask")[0]<300,consecutive=2)
        self.assertEqual(state,"found")
        self.assertEqual(found[0],3)

    def test_missing_interval_cannot_be_treated_as_no_fill(self):
        p=[quote(2,298,299)]
        x=r.evaluate(p,[2.],0,order(),.25,"passive_touch")
        self.assertEqual(x["state"],"unknown_entry")

    def test_missing_exit_blocks_daily_account(self):
        p=[quote(0,300,305),quote(1,299,300),quote(8,305,306)]
        result=r.account({("NSE_FNO:123",1):p},0,600,
                         policy="passive_touch",delay_ms=250,lots=1)
        self.assertEqual(result["state"],"blocked_unknown_outcome")
        self.assertIsNone(result["final_equity_proxy"])
        self.assertEqual(result["counts"]["unknown_exit"],1)
        self.assertEqual(result["resolved"],0)

    def test_marketable_control_uses_opposite_quotes(self):
        p=[quote(i,300,305) for i in range(40)]
        x=r.evaluate(p,[q[0] for q in p],0,order(),.25,"marketable")
        self.assertEqual(x["state"],"resolved_proxy")
        self.assertEqual(x["buy"],305.)
        self.assertEqual(x["sell"],300.)
        self.assertLess(x["net"],-150.)

    def test_complete_accounts_do_not_overlap(self):
        p=[quote(i,300,305) for i in range(120)]
        result=r.account({("NSE_FNO:123",1):p},0,120,
                         policy="marketable",delay_ms=250,lots=1)
        resolved=[v for v in result["trades"] if v["state"]=="resolved_proxy"]
        self.assertGreaterEqual(len(resolved),1)
        self.assertTrue(all(b["decision"]>=a["end"] for a,b in zip(resolved,resolved[1:])))
        self.assertEqual(result["state"],"complete_proxy")

    def test_incomplete_capture_rejected(self):
        manifest={"version":1,"state":"complete","broker_orders_enabled":False,
                  "clock":"local_receive_not_exchange","reason":"duration_elapsed",
                  "requested_seconds":600,"started_utc":"2026-12-01T04:00:00+00:00",
                  "updated_utc":"2026-12-01T04:10:01+00:00",
                  "stats":{"offered":20,"saved":20,"dropped_queue":0}}
        self.assertEqual(r.session_bounds(manifest)[0],"2026-12-01")
        manifest["stats"]["dropped_queue"]=1
        with self.assertRaises(ValueError):
            r.session_bounds(manifest)

    def test_incomplete_daily_subtotal_not_full_pnl(self):
        a={"state":"complete_proxy","resolved":1,"realized_proxy_net":-20}
        b={"state":"blocked_unknown_outcome","resolved":2,"realized_proxy_net":30}
        s=r.summarize({"2026-12-01":{"x":a},"2026-12-02":{"x":b}})["x"]
        self.assertEqual(s["sum_complete_daily_proxy_net"],-20)
        self.assertEqual(s["incomplete_day_resolved_net_only"],30)
        self.assertEqual(s["unknown_outcome_dates"],1)


if __name__=="__main__":
    unittest.main()
