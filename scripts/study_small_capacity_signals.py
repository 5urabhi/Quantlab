"""Exploratory delayed-return event study, not a trading or account backtest.

Use original receipt-verified minute bars and original benchmark date windows.
No new downloads, repairs, orders, fitted model, or threshold optimization.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from datetime import date
import json
import math
from pathlib import Path
import random
from statistics import mean, median
import uuid

from scripts.benchmark_small_capacity import ROOT, valid_price, signals, choose, POLICIES

HORIZONS = (15, 30, 60, 120)
LOOKBACK = 15
THRESHOLD = 40
MIN_PEERS = 10
ENTRY_DELAY = 1
CUTOFF = 345  # 15:00 IST open; conservative research cutoff, not exchange close
HURDLES = (10, 20, 40, 70, 100)


def schedule():
    # Same decision population for every horizon, independent of future bars.
    return range(LOOKBACK, CUTOFF - 1 - ENTRY_DELAY - max(HORIZONS) + 1, 15)


def endpoint_return(a, entry, exit_):
    if a is None or exit_ >= len(a) or not valid_price(a[entry, 0]) or not valid_price(a[exit_, 0]):
        return None
    return (float(a[exit_, 0])/float(a[entry, 0])-1)*10000


def day_stats(values):
    if not values:
        return None
    xs = list(values)
    rng = random.Random(20261201)
    # Descriptive day-block bootstrap on equal-weight session means.
    draws = sorted(mean(rng.choices(xs, k=len(xs))) for _ in range(1000)) if len(xs)>=10 else []
    return {"sessions":len(xs),"equal_session_mean_bps":round(mean(xs),4),
            "positive_sessions":sum(x>0 for x in xs),
            "descriptive_day_bootstrap_95_bps":[round(draws[25],4),round(draws[974],4)] if draws else None}


def study(panel, days, *, lookback=LOOKBACK, threshold=THRESHOLD, min_peers=MIN_PEERS):
    rows = defaultdict(list)
    counts = defaultdict(Counter)
    for day in days:
        for t in schedule():
            residual = signals(panel,day,t,lookback,min_peers)
            entry = t+1+ENTRY_DELAY
            for policy in POLICIES:
                selected = choose(residual,policy,threshold)
                for horizon in HORIZONS:
                    key = (policy,horizon)
                    c = counts[key]
                    c["scheduled"]+=1
                    if not residual:
                        c["insufficient_formation"]+=1
                        continue
                    if selected is None:
                        c["no_signal"]+=1
                        continue
                    identity, value = selected
                    c["signal"]+=1
                    exit_ = entry+horizon
                    target = panel[identity][day]
                    ret = endpoint_return(target,entry,exit_)
                    if ret is None:
                        c["missing_selected_endpoint"]+=1
                        continue
                    controls = [endpoint_return(panel[other][day],entry,exit_)
                                for other in residual if other!=identity]
                    observed = [r for r in controls if r is not None]
                    # Missing peer outcomes are counted, never replaced. Selection
                    # is made before inspecting any future data.
                    c["control_expected"]+=len(controls)
                    c["control_observed"]+=len(observed)
                    if len(observed)<min_peers-1 or len(observed)<.8*len(controls):
                        c["insufficient_control_outcomes"]+=1
                        continue
                    benchmark = median(observed)
                    c["matched_outcomes"]+=1
                    rows[key].append({"day":day,"decision_minute":t,
                        "entry_minute":entry,"exit_minute":exit_,
                        "identity":identity,"residual_bps":value,
                        "gross_bps":ret,"control_bps":benchmark,
                        "excess_bps":ret-benchmark,
                        "observed_controls":len(observed),"expected_controls":len(controls)})
    out = {}
    for (policy,horizon),c in counts.items():
        r = rows[(policy,horizon)]
        gross = [x["gross_bps"] for x in r]
        excess = [x["excess_bps"] for x in r]
        session = defaultdict(list)
        raw_session = defaultdict(list)
        for x in r:
            session[x["day"]].append(x["excess_bps"])
            raw_session[x["day"]].append(x["gross_bps"])
        # One exhaustive category per scheduled decision.
        if c["scheduled"] != sum(c[k] for k in
            ("insufficient_formation","no_signal","missing_selected_endpoint",
             "insufficient_control_outcomes","matched_outcomes")):
            raise AssertionError("Outcome accounting mismatch")
        out[f"{policy}_{horizon}m"] = {
            "counts":dict(c),
            "mean_gross_bps":round(mean(gross),4) if gross else None,
            "mean_control_bps":round(mean(x["control_bps"] for x in r),4) if r else None,
            "mean_excess_bps":round(mean(excess),4) if excess else None,
            "positive_gross":sum(x>0 for x in gross),
            "positive_excess":sum(x>0 for x in excess),
            "above_assumed_cost_hurdles_bps":{str(h):sum(x>h for x in gross) for h in HURDLES},
            "gross_session_stats":day_stats([mean(v) for v in raw_session.values()]),
            "excess_session_stats":day_stats([mean(v) for v in session.values()]),
            "outcomes":r}
    return out


def audit_exits(reference, panel, minutes_for):
    result=[]
    seen=set()
    for parts in reference["runs"].values():
        for run in parts.values():
            for trade in run["trades"]:
                if trade["state"]!="unresolved_exit":
                    continue
                day, identity, exit_ = trade["day"],trade["identity"],trade["planned_exit_minute"]
                key=(day,identity,exit_)
                if key in seen:
                    continue
                seen.add(key)
                a=panel.get(identity,{}).get(day)
                valid=[] if a is None else [i for i in range(len(a)) if valid_price(a[i,0])]
                # Report actual observed slots; not an inferred exchange schedule.
                result.append({"day":day,"identity":identity,
                    "planned_exit_minute":exit_,"existing_policy_minutes":minutes_for(identity,day),
                    "source_open_slots":len(valid),"last_observed_open_minute":valid[-1] if valid else None,
                    "planned_exit_observed":exit_ in valid,
                    "missing_before_15_00":[i for i in range(CUTOFF+1) if i not in set(valid)]})
    return result


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--reference",type=Path,required=True)
    a=p.parse_args()
    ref=json.loads(a.reference.read_text())
    if ref.get("version")!=1 or ref.get("broker_orders_enabled") is not False:
        p.error("Expected original read-only small-capacity benchmark v1")
    start,end=map(date.fromisoformat,(ref["start"],ref["end_exclusive"]))
    if not 1<=(end-start).days<=365:
        p.error("Reference interval outside bound")
    from scripts.audit_banknifty_underlying import read_equity, minutes_for
    panel,evidence,drift={},{},[]
    for identity,old in ref["source_evidence"].items():
        if not identity.startswith("NSE_EQ:") or old.get("state")!="verified":
            continue
        bars,meta=read_equity(identity,start,end)
        evidence[identity]=meta
        if old.get("sha256")!=meta.get("sha256") or meta.get("state")!="verified":
            drift.append(identity)
        if meta.get("state")=="verified" and bars:
            panel[identity]=bars
    if len(panel)<MIN_PEERS:
        raise SystemExit("Insufficient verified original equity sources")
    dates={k:ref[k+"_dates"] for k in ("earlier","later")}
    if any(not start.isoformat()<=d<end.isoformat() for days in dates.values() for d in days):
        raise ValueError("Invalid reference dates")
    if set(dates["earlier"]) & set(dates["later"]) or any(v!=sorted(set(v)) for v in dates.values()):
        raise ValueError("Invalid reference partition")
    result={"version":1,"reference":str(a.reference),"source_evidence":evidence,
        "source_hash_drift":drift,"observed_universe":len(panel),"dates":dates,
        "parameters":{"horizons":HORIZONS,"lookback":LOOKBACK,"threshold_bps":THRESHOLD,
                      "entry_delay_minutes":ENTRY_DELAY,"min_peers":MIN_PEERS,
                      "last_exit_minute":CUTOFF,"decision_minutes":list(schedule())},
        "exit_audit":audit_exits(ref,panel,minutes_for),
        "studies":{k:study(panel,days) for k,days in dates.items()},
        "broker_orders_enabled":False,
        "limitations":["Exploratory overlapping event outcomes, not account P&L or independent trades.",
          "Same original period already inspected; no untouched validation or parameter search.",
          "Gross OHLC endpoint proxy; cost hurdles illustrative, not tariff or fill evidence.",
          "Matched peer median is a descriptive control, not an executable hedge; missing outcomes reported.",
          "Session bootstrap descriptive, assumes resampling days; not proof of significance.",
          "Archive universe and source drift can affect results; no PIT/sector or competition certification.",
          "Original unresolved positions remain unresolved; no price fabricated."]}
    root=ROOT/"results"
    root.mkdir(exist_ok=True)
    target=root/("small_capacity_signal_study_"+uuid.uuid4().hex+".json")
    with target.open("x",encoding="utf-8") as fd:
        json.dump(result,fd,indent=2,allow_nan=False)
    compact={k:{name:{x:y for x,y in study.items() if x!="outcomes"}
                for name,study in v.items()} for k,v in result["studies"].items()}
    print(json.dumps({"source_hash_drift":drift,"observed_universe":len(panel),
        "exit_audit":result["exit_audit"],"studies":compact},indent=2,allow_nan=False))
    print("REPORT",target)


if __name__=="__main__":
    main()
