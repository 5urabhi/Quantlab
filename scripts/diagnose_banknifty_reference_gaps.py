"""Read verified original index minutes and four split/bonus boundaries.

No provider calls, data writes beyond a separate JSON report, or model fitting.
Run at low priority in the isolated reference worktree.
"""
import argparse
from collections import Counter
from datetime import date,datetime,timedelta,timezone
import json
from pathlib import Path
import uuid
import numpy as np
from scripts import audit_banknifty_underlying as old,audit_banknifty_closes as closes
from workstation_api import service,banknifty_aux_reference as aux
from workstation_api import banknifty_calendar_reference as cal,banknifty_dhan_daily_reference as daily
from workstation_api import banknifty_reference_diagnostics as diag,banknifty_research_weights as w
from workstation_api import nse_session_policy as policy

def event_boundaries(root,events,days,progress):
    symbols={v:k for k,v in policy.BANK_CAS_IDENTITIES.items()}
    result=[]
    for event in sorted(events,key=lambda e:(e["ex_date"],e["symbol"],e["purpose"])):
        if not set(event["candidate_event_types"])&{"split","bonus"}:continue
        factor=diag.multiplier(event["purpose"])
        day=event["ex_date"];identity=symbols.get(event["symbol"])
        row={"event":event,"identity":identity,"share_multiplier_candidate":factor,
             "historical_identity_certified":False,"adjustment_authorized":False}
        if not identity or factor is None or day not in days:
            row["state"]="unresolved_identity_terms_or_daily_date";result.append(row);continue
        prior=max((d for d in days if d<day),default=None)
        if prior is None or (date.fromisoformat(day)-date.fromisoformat(prior)).days>7:
            row["state"]="prior_session_unavailable";result.append(row);continue
        start=date.fromisoformat(prior);stop=date.fromisoformat(day)+timedelta(days=1)
        progress("ACTION "+event["symbol"]+" "+day)
        try:
            minute,meta=old.read_equity(identity,start,stop)
            d,dmeta=closes.read_source(root/"data",identity,None,start,stop)
            prev=minute.get(prior);current=minute.get(day)
            n=policy.cash_bank_minutes(prior,identity)
            p=float(prev[n-1,3]) if old.valid(prev,n)[-1] else None
            o=float(current[0,0]) if old.valid(current,policy.cash_bank_minutes(day,identity))[0] else None
            d0=d.get(prior,{}).get("close");d1=d.get(day,{}).get("close")
            row.update(state="compared" if all(v is not None for v in (p,o,d0,d1)) else "partial_evidence",
                       prior_session=prior,minute_before_close=p,minute_ex_date_open=o,
                       daily_before_close=d0,daily_ex_date_close=d1,
                       minute_boundary=diag.boundary(p,o,factor),daily_boundary=diag.boundary(d0,d1,factor),
                       minute_source=meta,daily_source=dmeta)
        except (ValueError,OSError,KeyError,TypeError,OverflowError) as exc:
            row.update(state="source_review_required",reason=type(exc).__name__)
        result.append(row)
    return result

def run(root,audit_path,progress=print):
    service.DATA=root/"data"
    if audit_path.is_symlink() or not audit_path.is_file() or audit_path.stat().st_size>64*1024*1024:
        raise ValueError("Choose bounded saved underlying audit")
    raw=audit_path.read_bytes();report=json.loads(raw)
    a=date.fromisoformat(report["from_inclusive"]);b=date.fromisoformat(report["to_exclusive"])
    broker=daily.sync(a,b,download=False)
    if broker["state"]!="complete_requested_windows":
        raise ValueError("Complete cached broker daily windows required; no network attempted")
    review=cal.review_saved_calendar(report)
    dates=sorted(set(review["remaining_unclassified_weekdays"])&set(broker["rows"]))
    if len(dates)>100:raise ValueError("Gap diagnostic requires bounded unresolved dates")
    by_day={d:{} for d in dates};failures={};source_meta={}
    if dates:
        first=date.fromisoformat(dates[0]);last=date.fromisoformat(dates[-1])+timedelta(days=1)
        for identity in old.INDICES:
            progress("INDEX "+identity)
            rows,meta=old.read_index(identity,first,last)
            source_meta[identity]=meta
            if meta["state"]!="verified":
                failures[identity]=meta["state"];continue
            for day in dates:
                by_day[day][identity]=np.flatnonzero(old.valid(rows.get(day))).tolist()
            del rows
    gaps=[{"date":day,**diag.summarize_gaps(by_day[day],failures)} for day in dates]
    events={};action_receipts=[];action_errors={}
    for path in sorted(aux.folder().glob("*.json")):
        try:
            r=aux._read(path,datetime.now(timezone.utc))
            if r["kind"]!="actions":continue
            action_receipts.append(r["receipt_sha256"])
            for row in r["normalized"]["rows"]:
                events[(row["symbol"],row["ex_date"],row["purpose"])]=row
        except (ValueError,OSError,TypeError,KeyError,OverflowError) as exc:
            action_errors[path.name]=type(exc).__name__
    actions=event_boundaries(root,list(events.values()),set(broker["rows"]),progress)
    return {"version":"banknifty_reference_diagnostics_v1","audit_sha256":w.digest(raw),
            "broker_daily_windows":broker["windows"],"unresolved_dates_with_broker_daily":len(dates),
            "target_missing_normal_grid_slots":sum(375-r["target_slots"] for r in gaps if r["target_slots"] is not None),
            "target_unverified_dates":sum(r["target_slots"] is None for r in gaps),
            "gap_signatures":gaps,"index_source_evidence":source_meta,"action_receipts":action_receipts,
            "action_errors":action_errors,"action_rows":len(events),
            "event_types":dict(Counter(tag for e in events.values() for tag in e["candidate_event_types"])),
            "structural_action_boundaries":actions,"calendar_certified":False,
            "price_adjustment_certified":False,"provider_requests":0,"price_mutations":0,"trade_qualified":False}

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--shared-root",type=Path,default=service.ROOT)
    p.add_argument("--underlying-report",type=Path,required=True)
    a=p.parse_args();root=a.shared_root.resolve()
    report=run(root,a.underlying_report,lambda s:print(s,flush=True))
    out=root/"results"/("banknifty_reference_diagnostics_"+uuid.uuid4().hex+".json")
    out.parent.mkdir(parents=True,exist_ok=True)
    with out.open("x",encoding="utf-8") as f:json.dump(report,f,indent=2,allow_nan=False)
    print("GAP SIGNATURES")
    for row in report["gap_signatures"]:
        print(row["date"],"target",row["target_slots"],"missing",row["target_missing_ist_end_exclusive"],
              "common",row["common_missing_ist_end_exclusive"],"active indices",row["active_index_count"])
    print("ACTION BOUNDARIES")
    for row in report["structural_action_boundaries"]:
        print(row["event"]["ex_date"],row["event"]["symbol"],row["share_multiplier_candidate"],
              row.get("minute_boundary"),row.get("daily_boundary"),row["state"])
    print("MISSING NORMAL GRID SLOTS",report["target_missing_normal_grid_slots"])
    print("REPORT",out,flush=True)

if __name__=="__main__":main()
