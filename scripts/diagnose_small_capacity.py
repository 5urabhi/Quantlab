"""Read-only decomposition of an existing small-capacity benchmark report.

Recover pre-slippage proxy prices using the recorded slippage convention.
Do not change trades, rerank candidates, impute exits or claim alternative
account returns. No broker calls, downloads or data repair.
"""
import argparse
from collections import Counter
import json
import math
from pathlib import Path
from statistics import mean


def diagnose(run, fee):
    slip = float(run["slippage_bps_per_side"])/10000
    if not 0 <= slip < 1 or not math.isfinite(fee) or fee < 0:
        raise ValueError("Invalid recorded costs")
    gross, after_slip, net, slippage, notionals = [], [], [], [], []
    unresolved = []
    by_identity = Counter()
    for trade in run["trades"]:
        if trade["state"] != "resolved":
            unresolved.append(trade)
            continue
        buy, sell, shares = trade["buy"], trade["sell"], trade["shares"]
        if not all(math.isfinite(v) and v > 0 for v in (buy,sell,shares)):
            raise ValueError("Invalid trade evidence")
        raw_buy, raw_sell = buy/(1+slip), sell/(1-slip)
        g = (raw_sell-raw_buy)*shares
        a = (sell-buy)*shares
        n = a-fee
        if abs(n-trade["net"])>0.00001:
            raise ValueError("Recorded net does not reconcile")
        gross.append(g)
        after_slip.append(a)
        net.append(n)
        slippage.append(g-a)
        notionals.append(raw_buy*shares)
        by_identity[trade["identity"]]+=1
    if len(net)!=run["counts"].get("resolved",0):
        raise ValueError("Resolved count mismatch")
    if abs(sum(net)-run["resolved_net"])>.02:
        raise ValueError("Resolved sum mismatch")
    avg=lambda x: round(mean(x),4) if x else None
    return {"state":run["state"],"resolved":len(net),
            "mean_entry_notional":avg(notionals),
            "mean_raw_gross":avg(gross),
            "mean_slippage_cost":avg(slippage),
            "mean_after_slippage_before_fee":avg(after_slip),
            "mean_fixed_fee":fee if net else None,
            "mean_net":avg(net),
            "positive_raw_gross":sum(x>0 for x in gross),
            "positive_after_slippage":sum(x>0 for x in after_slip),
            "positive_net":sum(x>0 for x in net),
            "raw_gross_total":round(sum(gross),2),
            "slippage_total":round(sum(slippage),2),
            "fixed_fee_total":round(fee*len(net),2),
            "resolved_net":round(sum(net),2),
            "breakeven_fee_per_trade":avg(after_slip),
            "unresolved":unresolved,"days_skipped_after_unresolved":run["counts"].get("days_after_unresolved_exit",0),
            "entry_missing":run["counts"].get("entry_price_missing",0),
            "resolved_count_by_identity":dict(by_identity)}


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--report",type=Path,required=True)
    a=p.parse_args()
    r=json.loads(a.report.read_text())
    if r.get("version")!=1 or r.get("broker_orders_enabled") is not False:
        raise ValueError("Expected original read-only small-capacity report v1")
    fee=float(r["parameters"]["round_trip_cost"])
    result={name:{part:diagnose(run,fee) for part,run in parts.items()}
            for name,parts in r["runs"].items()}
    print(json.dumps({"source":str(a.report),"runs":result,
          "note":"Same resolved hypothetical trades only. Gross prices are recovered OHLC proxies, not fills. Breakeven fee may be negative. Unresolved exits remain unresolved. No alternate account return or new strategy evidence."},indent=2,allow_nan=False))


if __name__=="__main__":
    main()
