"""Read-only replay of an opt-in subsecond journal; no broker calls.

Quote crossings are deliberately conservative fill proxies, not a matching
engine. Overlapping paths are a sensitivity experiment, not account returns.
"""
import argparse
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from datetime import datetime
from hashlib import sha256
import json
from pathlib import Path
from statistics import mean

from workstation_api import market_depth, service
from workstation_api import subsecond_research as cap
from workstation_api import liquidity_spreads as fees

DELAYS=(10,50,100,250,500,1000,2000,5000)
ENTRY=10.
HOLD=30.
EXIT_WINDOW=3.
MAX_SKEW_MS=100.
MAX_GAP=1.
POLICIES={"touch":0.,"inside_005":.05}


def quantiles(values):
    values=sorted(values)
    if not values:return None
    return {k:round(values[round((len(values)-1)*p)],4)
            for k,p in (("p50",.5),("p95",.95),("max",1.))}


def epoch(t):
    return datetime.fromisoformat(t).timestamp()


def read_capture(folder):
    manifest=json.loads((folder/"manifest.json").read_text())
    if manifest["state"]!="complete":
        raise ValueError("Choose a completed capture; do not read an active or failed writer.")
    paths=defaultdict(list)
    rejected=0
    n=0
    for line in (folder/"books.jsonl").open():
        n+=1
        row=json.loads(line)
        try:
            book=market_depth._validate_snapshot(row["book"],20)
            ident=book["identity"]
            term=row["contract"]
            if (ident!=term["identity"] or term not in manifest["cohort"] or
                    not fees.ID.fullmatch(ident) or
                    sha256((book["bid_packet_sha256"]+book["ask_packet_sha256"]).encode()).hexdigest()!=row["pair_sha256"]):
                raise ValueError("Invalid identity or pair evidence")
            t=epoch(book["received_utc"])
            b,a=epoch(book["bid_received_utc"]),epoch(book["ask_received_utc"])
            if (abs(max(b,a)-t)>1e-5 or
                    abs(abs(b-a)*1000-book["pair_skew_ms"])>.01):
                raise ValueError("Inconsistent local receipt clocks")
            paths[(ident,row["connection_epoch"])].append((t,book,row))
        except (ValueError,TypeError,KeyError,OverflowError):
            rejected+=1
    if n!=manifest["stats"]["saved"]:
        raise ValueError("Journal line count differs from completed manifest")
    for path in paths.values():path.sort(key=lambda item:item[0])
    return manifest,paths,rejected


def slice_path(path,times,lo,hi):
    return path[bisect_left(times,lo):bisect_right(times,hi)]


def covered(rows,lo,hi,maxgap=MAX_GAP):
    times=[lo]+[r[0] for r in rows]+[hi]
    return max(b-a for a,b in zip(times,times[1:]))<=maxgap


def quote_cross(path,times,decision,order,delay):
    """First later adequately sized opposite quote; never fill at decision."""
    buy,sell,qty=order["buy"],order["sell"],order["qty"]
    start=decision+delay
    deadline=start+ENTRY
    entries=slice_path(path,times,start,deadline)
    entry=next((r for r in entries if r[1]["ask"][0]["price"]<=buy
                and r[1]["ask"][0]["quantity"]>=qty),None)
    if entry is None:
        return ("no_entry_crossing" if covered(entries,start,deadline) else "entry_data_gap"),None
    sell_start=entry[0]+delay
    deadline=sell_start+HOLD
    exits=slice_path(path,times,sell_start,deadline)
    target=next((r for r in exits if r[1]["bid"][0]["price"]>=sell
                and r[1]["bid"][0]["quantity"]>=qty),None)
    if target is not None:
        return "target_crossing",sell
    lo=deadline+delay
    liquidation=next((r for r in slice_path(path,times,lo,lo+EXIT_WINDOW)
                      if r[1]["bid"][0]["quantity"]>=qty),None)
    if liquidation is None:
        return "unresolved_exit",None
    # We cannot know if a target fill occurred between sampled receipts.
    return ("timeout_liquidation" if covered(exits,sell_start,deadline)
            else "timeout_liquidation_with_exit_gaps"),liquidation[1]["bid"][0]["price"]


def run(folder):
    manifest,paths,rejected=read_capture(folder)
    allrows=[row for path in paths.values() for _,_,row in path]
    intervals=[(b[0]-a[0])*1000 for path in paths.values() for a,b in zip(path,path[1:])]
    per_contract={}
    for ident in sorted({key[0] for key in paths}):
        values=[p for (i,_),p in paths.items() if i==ident]
        gaps=[(b[0]-a[0])*1000 for p in values for a,b in zip(p,p[1:])]
        per_contract[ident]={"books":sum(map(len,values)),"receipt_gap_ms":quantiles(gaps)}
    report={"capture":str(folder),"capture_manifest":manifest,"rejected_rows":rejected,
            "local_compute_ms":quantiles([r["decision_ns"]/1e6 for r in allrows]),
            "receive_to_decision_ms":quantiles([r["receive_to_decision_ns"]/1e6 for r in allrows]),
            "bid_ask_pair_skew_ms":quantiles([r["book"]["pair_skew_ms"] for r in allrows]),
            "same_connection_receipt_gap_ms":quantiles(intervals),
            "gap_counts_at_or_below_ms":{str(d):sum(x<=d for x in intervals) for d in DELAYS},
            "receipt_gap_count":len(intervals),"contracts":per_contract,
            "entry_timeout_seconds":ENTRY,"exit_target_timeout_seconds":HOLD,
            "max_pair_skew_ms":MAX_SKEW_MS,"data_gap_threshold_seconds":MAX_GAP,
            "broker_orders_enabled":False,
            "limitations":["Local receive clock, not exchange-to-client latency or broker RTT.",
              "The captured pair is validated but not an exchange-synchronous book.",
              "Both cost scenarios share candidate sizing ranked by modeled broker net.",
              "One new pair per contract per 100ms or slower; overlapping hypothetical paths.",
              "No exchange queue, partial-fill or user fill evidence. Unresolved paths are counted, not imputed.",
              "Only one bounded selected cohort; no full-chain or out-of-sample strategy claim."],
            "policies":{}}
    # Same strong skew screen for each scenario. Excluded updates remain
    # visible in the cadence report rather than pretending sub-ms precision.
    report["books_with_pair_skew_le_100ms"]=sum(r["book"]["pair_skew_ms"]<=MAX_SKEW_MS for r in allrows)
    max_delay=max(DELAYS)/1000.
    # Reserve identical future windows for all latency arms, within a
    # connection. Last observation is not proof of continuous coverage.
    for name,improvement in POLICIES.items():
        records={d:{"counts":Counter(),"fixed":[],"broker":[]} for d in DELAYS}
        selected=0
        eligible=0
        for key,raw_path in paths.items():
            path=[p for p in raw_path if p[1]["pair_skew_ms"]<=MAX_SKEW_MS]
            if not path:continue
            times=[p[0] for p in path]
            last_decision=float("-inf")
            previous_digest=None
            for t,book,row in path:
                decision=t+row["receive_to_decision_ns"]/1e9
                if decision+3*max_delay+ENTRY+HOLD+EXIT_WINDOW>times[-1]:continue
                if decision-last_decision<.1 or row["pair_sha256"]==previous_digest:continue
                last_decision=decision;previous_digest=row["pair_sha256"]
                eligible+=1
                order=cap.candidate(book,row["contract"]["lot_size"],improvement)
                if order is None:continue
                selected+=1
                for delay in DELAYS:
                    rec=records[delay]
                    state,exit_price=quote_cross(path,times,decision,order,delay/1000.)
                    rec["counts"][state]+=1
                    if exit_price is None:continue
                    buy,qty=order["buy"],order["qty"]
                    gross=(exit_price-buy)*qty
                    cost=fees.fee_schedule(buy*qty,exit_price*qty,broker_profile="zerodha")
                    rec["fixed"].append(gross-60)
                    rec["broker"].append(gross-cost["total_estimated"])
        cells={}
        for d,rec in records.items():
            fixed,broker=rec["fixed"],rec["broker"]
            cells[str(d)]={"counts":dict(rec["counts"]),"resolved":len(broker),
                "mean_fixed_net":round(mean(fixed),2) if fixed else None,
                "mean_broker_net":round(mean(broker),2) if broker else None,
                "positive_fixed":sum(x>0 for x in fixed),"positive_broker":sum(x>0 for x in broker)}
        report["policies"][name]={"eligible_decisions":eligible,"selected_candidates":selected,"delays_ms":cells}
    out=folder/"replay_report.json"
    temp=out.with_suffix(".tmp");temp.write_text(json.dumps(report,indent=2,allow_nan=False));temp.replace(out)
    print(json.dumps(report,indent=2,allow_nan=False))
    print("REPORT",out)
    return report


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--capture",type=Path)
    a=p.parse_args()
    folder=a.capture
    if folder is None:
        root=service.DATA/"dhan"/"subsecond_research"
        folders=sorted(root.glob("capture_*"),key=lambda p:p.stat().st_mtime,reverse=True)
        if not folders:raise SystemExit("No capture found. Launch explicit research mode first.")
        folder=folders[0]
    run(folder)


if __name__=="__main__":
    main()
