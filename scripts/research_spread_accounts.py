"""Read-only issue #93: independent one-position proxy accounts.

No actual queue position, order acknowledgements, exchange event clock or fills.
Use original validated subsecond paired books; never interpolate missing books.
One capture per distinct IST date, fixed parameters, no return-driven tuning.
"""
from __future__ import annotations

import argparse
from bisect import bisect_left
from collections import Counter
from datetime import datetime
import json
import math
from pathlib import Path
from statistics import mean, median
from zoneinfo import ZoneInfo
import uuid

from scripts import benchmark_subsecond_spreads as replay
from workstation_api import liquidity_spreads as fees, service

IST=ZoneInfo("Asia/Kolkata")
CAPITAL=100000.
DELAYS_MS=(250,1000,2000,5000)
LOTS=(1,3)
POLICIES=("marketable","passive_touch","passive_through_twice")
ENTRY_SECONDS=10.
HOLD_SECONDS=30.
MAX_GAP_SECONDS=1.
MIN_DATES=15
MIN_DURATION=600
MAX_CAPTURES=90


def top(row,side):
    level=row[1][side][0]
    return float(level["price"]),int(level["quantity"])


def cost(buy,sell,qty):
    return fees.fee_schedule(buy*qty,sell*qty,broker_profile="dhan")


def next_quote(path,times,start,deadline,accept,*,consecutive=1):
    """Search a bounded continuous receipt path; an unknown interval stops replay.

    Touch means opposite quote at the limit, not a confirmed execution.
    Through twice requires two distinct packet pairs, not queue observation.
    """
    i=bisect_left(times,start)
    prev=start
    hits=0
    digest=None
    while i<len(path) and times[i]<=deadline:
        row=path[i]
        t=times[i]
        if t-prev>MAX_GAP_SECONDS:
            return "gap",None
        prev=t
        if accept(row):
            pair=row[2]["pair_sha256"]
            if pair!=digest:
                hits+=1
                digest=pair
            if hits>=consecutive:
                return "found",row
        else:
            hits=0
            digest=None
        i+=1
    return ("not_found" if deadline-prev<=MAX_GAP_SECONDS else "gap"),None


def at_quote(path,times,when):
    i=bisect_left(times,when)
    if i>=len(path) or times[i]-when>MAX_GAP_SECONDS:
        return None
    return path[i]


def evaluate(path,times,decision,order,delay,policy):
    qty=order["qty"]
    start=decision+delay
    buy_limit,sell_limit=order["buy"],order["sell"]
    if policy=="marketable":
        row=at_quote(path,times,start)
        if row is None:return {"state":"unknown_entry","end":start}
        buy,size=top(row,"ask")
        if size<qty:return {"state":"entry_size_unavailable","end":row[0]}
    else:
        strict=policy=="passive_through_twice"
        state,row=next_quote(path,times,start,start+ENTRY_SECONDS,
            lambda x:top(x,"ask")[1]>=qty and
                (top(x,"ask")[0]<buy_limit if strict else top(x,"ask")[0]<=buy_limit),
            consecutive=2 if strict else 1)
        if state=="gap":return {"state":"unknown_entry","end":start+ENTRY_SECONDS}
        if row is None:return {"state":"entry_no_cross_proxy","end":start+ENTRY_SECONDS}
        buy=buy_limit
    entry=row[0]
    if cost(buy,buy,qty)["buy_leg"]["cash_debit"]>order["budget"]:
        return {"state":"entry_budget_unavailable","end":entry}
    # Proxy for immediate adverse selection; no imputation if unavailable.
    mark=at_quote(path,times,entry+5.)
    markout=None if mark is None or top(mark,"bid")[1]<qty else (top(mark,"bid")[0]-buy)*qty
    exit_start=entry+delay
    deadline=exit_start+HOLD_SECONDS
    if policy!="marketable":
        strict=policy=="passive_through_twice"
        state,target=next_quote(path,times,exit_start,deadline,
            lambda x:top(x,"bid")[1]>=qty and
                (top(x,"bid")[0]>sell_limit if strict else top(x,"bid")[0]>=sell_limit),
            consecutive=2 if strict else 1)
        if state=="gap":
            return {"state":"unknown_exit","end":deadline,"entry":entry,"buy":buy,"markout_5s":markout}
        if target is not None:
            row=target
            sell=sell_limit
            exit_kind="target_cross_proxy"
        else:
            row=at_quote(path,times,deadline+delay)
            if row is None or top(row,"bid")[1]<qty:
                return {"state":"unknown_exit","end":deadline+delay,"entry":entry,"buy":buy,"markout_5s":markout}
            sell=top(row,"bid")[0]
            exit_kind="timeout_bid_proxy"
    else:
        # Fixed-hold marketable control, not an actual fill or equal holding
        # period to the passive target arm.
        row=at_quote(path,times,deadline+delay)
        if row is None or top(row,"bid")[1]<qty:
            return {"state":"unknown_exit","end":deadline+delay,"entry":entry,"buy":buy,"markout_5s":markout}
        sell=top(row,"bid")[0]
        exit_kind="fixed_hold_bid_proxy"
    gross=(sell-buy)*qty
    fee=cost(buy,sell,qty)["total_estimated"]
    return {"state":"resolved_proxy","end":row[0],"entry":entry,"buy":buy,
            "sell":sell,"qty":qty,"gross":gross,"estimated_fee":fee,
            "net":gross-fee,"exit_kind":exit_kind,"markout_5s":markout}


def session_bounds(manifest):
    if (manifest.get("version")!=1 or manifest.get("state")!="complete"
            or manifest.get("broker_orders_enabled") is not False
            or manifest.get("clock")!="local_receive_not_exchange"):
        raise ValueError("Not a completed local-receive research capture")
    s=manifest["stats"]
    if any(s.get(k,0)!=0 for k in ("dropped_queue","dropped_writer","hook_errors","unaccounted")):
        raise ValueError("Capture has local losses")
    if s["offered"]!=s["saved"] or s["saved"]<=0:
        raise ValueError("Capture accounting mismatch")
    if manifest.get("reason")!="duration_elapsed":
        raise ValueError("Capture did not finish its requested duration")
    start=datetime.fromisoformat(manifest["started_utc"])
    end=datetime.fromisoformat(manifest["updated_utc"])
    if start.tzinfo is None or end.tzinfo is None:
        raise ValueError("Naive capture timestamp")
    duration=int(manifest["requested_seconds"])
    if not MIN_DURATION<=duration<=900:
        raise ValueError("Capture shorter than 600 seconds or outside bound")
    start_epoch=start.timestamp()
    stop=start_epoch+duration
    day=start.astimezone(IST).date().isoformat()
    if end.timestamp()<stop or end.astimezone(IST).date().isoformat()!=day:
        raise ValueError("Incomplete or cross-date capture")
    return day,start_epoch,stop


def account(paths,start,stop,*,policy,delay_ms,lots):
    if policy not in POLICIES or delay_ms not in DELAYS_MS or lots not in LOTS:
        raise ValueError("Unregistered fixed policy, delay or lot count")
    delay=delay_ms/1000.
    # All arms reserve the same nominal horizon; no retrospective choice of
    # candidate based on the last observed quote of an individual connection.
    horizon=ENTRY_SECONDS+HOLD_SECONDS+3*max(DELAYS_MS)/1000.+MAX_GAP_SECONDS
    candidate_rows=[]
    lookup={}
    for key,raw in paths.items():
        path=[r for r in raw if r[1]["pair_skew_ms"]<=replay.MAX_SKEW_MS]
        if not path:continue
        times=[r[0] for r in path]
        lookup[key]=(path,times)
        last=-math.inf
        digest=None
        for t,book,row in path:
            decision=t+row["receive_to_decision_ns"]/1e9
            if t<start or decision+horizon>stop:continue
            if decision-last<.1 or row["pair_sha256"]==digest:continue
            last,digest=decision,row["pair_sha256"]
            bid,bq=top((t,book,row),"bid")
            ask,aq=top((t,book,row),"ask")
            lot=int(row["contract"]["lot_size"])
            qty=lots*lot
            if lot<=0 or qty>min(bq,aq) or not 150<=bid<ask<=450:continue
            estimate=cost(bid,ask,qty)
            if (ask-bid)*qty<=estimate["total_estimated"]:continue
            candidate_rows.append((decision,key,{"buy":bid,"sell":ask,"qty":qty,
                "side":row["contract"]["side"],"spread_bps":(ask-bid)/((ask+bid)/2)*10000}))
    candidate_rows.sort(key=lambda v:(v[0],v[1]))
    available=start
    equity=peak=CAPITAL
    dd=0.
    counts=Counter()
    trades=[]
    blocked=False
    for decision,key,order in candidate_rows:
        if blocked:counts["after_unknown_outcome"]+=1;continue
        if decision<available:counts["busy"]+=1;continue
        order={**order,"budget":equity}
        if cost(order["buy"],order["sell"],order["qty"])["buy_leg"]["cash_debit"]>equity:
            counts["budget_unavailable"]+=1
            continue
        path,times=lookup[key]
        result=evaluate(path,times,decision,order,delay,policy)
        state=result["state"]
        counts[state]+=1
        available=max(decision+delay,result["end"])
        if state.startswith("unknown_"):
            blocked=True
        if state=="resolved_proxy":
            equity+=result["net"]
            peak=max(peak,equity)
            dd=max(dd,(peak-equity)/peak)
        trades.append({"identity":key[0],"connection_epoch":key[1],"decision":decision,
                       "side":order["side"],"spread_bps":order["spread_bps"],**result})
    resolved=[r for r in trades if r["state"]=="resolved_proxy"]
    nets=[r["net"] for r in resolved]
    marks=[r["markout_5s"] for r in resolved if r["markout_5s"] is not None]
    return {"state":"blocked_unknown_outcome" if blocked else "complete_proxy",
        "eligible_candidates":len(candidate_rows),"counts":dict(counts),
        "resolved":len(resolved),"realized_proxy_net":round(sum(nets),2),
        "mean_resolved_net":round(mean(nets),4) if nets else None,
        "median_resolved_net":round(median(nets),4) if nets else None,
        "positive_resolved":sum(v>0 for v in nets),
        "estimated_fees":round(sum(r["estimated_fee"] for r in resolved),2),
        "mean_resolved_5s_bid_markout":round(mean(marks),4) if marks else None,
        "observed_markouts":len(marks),"realized_drawdown_pct":round(dd*100,4),
        "final_equity_proxy":None if blocked else round(equity,2),"trades":trades}


def summarize(sessions):
    days=sorted(sessions)
    keys=sorted({k for v in sessions.values() for k in v})
    result={}
    for key in keys:
        cells=[sessions[d][key] for d in days]
        complete=[r for r in cells if r["state"]=="complete_proxy"]
        result[key]={"dates":len(cells),"complete_proxy_dates":len(complete),
            "unknown_outcome_dates":len(cells)-len(complete),
            "resolved_proxy_trades":sum(r["resolved"] for r in cells),
            "sum_complete_daily_proxy_net":round(sum(r["realized_proxy_net"] for r in complete),2),
            "complete_positive_dates":sum(r["realized_proxy_net"]>0 for r in complete),
            "incomplete_day_resolved_net_only":round(sum(r["realized_proxy_net"] for r in cells
                if r["state"]!="complete_proxy"),2)}
    return result


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--capture",type=Path,action="append",
        help="Completed capture folder; repeat, at most one per IST date. Default scan existing local captures.")
    a=p.parse_args()
    folders=a.capture or sorted((service.DATA/"dhan"/"subsecond_research").glob("capture_*"))
    if len(folders)>MAX_CAPTURES:
        p.error("Choose at most 90 captures explicitly")
    sessions,evidence,excluded={},[],[]
    for folder in folders:
        try:
            # Inspect manifest first, avoiding unnecessary large file reads.
            preliminary=json.loads((folder/"manifest.json").read_text())
            day,start,stop=session_bounds(preliminary)
            if day in sessions:
                excluded.append({"capture":folder.name,"reason":"duplicate_IST_date"})
                continue
            manifest,paths,rejected=replay.read_capture(folder)
            if manifest!=preliminary or rejected or not paths:
                raise ValueError("Invalid or changing journal evidence")
            rows=sum(len(x) for x in paths.values())
            if rows!=manifest["stats"]["saved"]:
                raise ValueError("Validated row accounting mismatch")
            evidence.append({"capture":folder.name,"date":day,"rows":rows,
                             "cohort":manifest["cohort"],"connections":manifest["stats"]["connections"]})
        except (ValueError,TypeError,KeyError,OSError) as exc:
            excluded.append({"capture":folder.name,"reason":type(exc).__name__})
            continue
        sessions[day]={f"{policy}_{lots}lot_{delay}ms":account(paths,start,stop,
            policy=policy,delay_ms=delay,lots=lots)
            for policy in POLICIES for lots in LOTS for delay in DELAYS_MS}
    dates=sorted(sessions)
    summary=summarize(sessions)
    cut=max(1,int(len(dates)*.7)) if dates else 0
    result={"issue":93,"version":1,"state":"exploratory_only",
        "broker_orders_enabled":False,"qualified_dates":len(dates),
        "minimum_dates":MIN_DATES,"minimum_duration_seconds":MIN_DURATION,
        "minimum_date_count_met":len(dates)>=MIN_DATES,
        "dates":dates,"capture_evidence":evidence,"excluded_captures":excluded,
        "parameters":{"capital_per_day":CAPITAL,"lots":LOTS,"delays_ms":DELAYS_MS,
            "entry_seconds":ENTRY_SECONDS,"hold_seconds":HOLD_SECONDS,
            "maximum_gap_seconds":MAX_GAP_SECONDS,"fee_profile":"dhan"},
        "summary":summary,"earlier_descriptive":summarize({d:sessions[d] for d in dates[:cut]}),
        "later_descriptive":summarize({d:sessions[d] for d in dates[cut:]}),
        "sessions":sessions,
        "limitations":["Two-sided fills are unobserved; touch and strict-through-twice are quote-crossing proxies, not queue simulations or fill probabilities.",
            "Marketable control uses sampled prices and displayed size, not order acknowledgement; its hold differs from passive exits.",
            "Unknown entry or exit blocks the daily account. Incomplete-day realized subtotal is not full account P&L.",
            "Daily accounts are separately funded, not compounded. Drawdown uses resolved equity only.",
            "Fixed local receipt delays, not actual exchange latency; capture duration and no local losses do not prove continuous feed coverage.",
            "One bounded capture per IST date; 15 dates alone do not establish full sessions, regime coverage or independent validation.",
            "Repository fee estimate, not live tariff verification. No partial fills, queue position, inventory hedge, cancellation or broker execution calibration."]}
    out=service.ROOT/"results"
    out.mkdir(exist_ok=True)
    target=out/("issue93_spread_accounts_"+uuid.uuid4().hex+".json")
    with target.open("x",encoding="utf-8") as fd:
        json.dump(result,fd,indent=2,allow_nan=False)
    print(json.dumps({k:v for k,v in result.items() if k not in ("sessions","capture_evidence")},indent=2,allow_nan=False))
    print("REPORT",target)


if __name__=="__main__":
    main()
