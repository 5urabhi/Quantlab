"""Audit and selectively repair missing historical daily FRED context for V5.

Uses the frozen development calendar, explicit archive availability and the
existing bounded provider adapter. No BANKNIFTY downloads, training, orders,
or retrieval of excluded evaluation dates.
"""
import argparse
from contextlib import closing
from datetime import date, datetime, time, timedelta
import json
import os
from pathlib import Path
import sqlite3
import uuid

from dotenv import load_dotenv
from scripts import benchmark_banknifty_feature_groups as fg
from scripts import benchmark_banknifty_v5 as v5
from scripts import prepare_banknifty_data as prep
from workstation_api import service, shared_market_data, market_context as mc
from workstation_api import context_feeds as feeds, cpr_context_archive as fred

# S&P 500 historical vintages previously failed. Do not repeatedly query
# that restricted/unavailable series by default; SPY remains a separate proxy.
DEFAULT_FACTORS=tuple(k for k in feeds.FRED_SERIES if k!="SP500_CLOSE")
CUTOFF=time(12,0)
THRESHOLD=.95


def windows(dates):
    dates=sorted(date.fromisoformat(d) for d in dates)
    if not dates or len(set(dates))!=len(dates):
        raise ValueError("Need distinct chronological development sessions")
    if (dates[-1]-dates[0]).days>3660:
        raise ValueError("Development scope exceeds bounded history")
    result=[]
    a=dates[0]
    stop=dates[-1]+timedelta(days=1)
    while a<stop:
        b=min(stop,a+timedelta(days=fred.MAX_DAYS))
        use=[d for d in dates if a<=d<b]
        if use:result.append((a,b,use))
        a=b
    return result


def coverage(dates,timelines,factors):
    records={k:{"available":0,"sessions":len(dates),"unavailable":0,
                "stale_or_missing_anchor":0} for k in factors}
    for day in dates:
        _,details,_=mc.factor_at(timelines,datetime.combine(day,CUTOFF,feeds.IST))
        for k,r in records.items():
            state=details[k]["state"]
            if state not in ("available","unavailable","stale_or_missing_anchor"):
                raise ValueError("Unexpected factor availability state")
            r[state]+=1
    for r in records.values():
        r["fraction"]=r["available"]/r["sessions"] if r["sessions"] else None
    return records


def scan(ranges):
    path=shared_market_data.database_path()
    start=datetime.combine(ranges[0][0],time.min,feeds.IST)
    stop=datetime.combine(ranges[-1][1],time.min,feeds.IST)
    if path.is_file():
        with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=10)) as db:
            db.execute("PRAGMA query_only=ON")
            timelines,meta=mc.load_timelines(db,start,stop,"archive")
    else:
        timelines,meta={},{"rows":0,"ambiguous_factors":[]}
    records=[]
    for a,b,days in ranges:
        records.append({"from":str(a),"to_exclusive":str(b),"sessions":len(days),
                        "factors":coverage(days,timelines,tuple(mc.FACTORS))})
    total={}
    for k in mc.FACTORS:
        n=sum(w["sessions"] for w in records)
        a=sum(w["factors"][k]["available"] for w in records)
        total[k]={"available_sessions":a,"sessions":n,"fraction":a/n,
                  "timeline_present":k in timelines}
    return {"at_ist":"12:00","mode":"archive","timeline_metadata":meta,
            "total":total,"windows":records,
            "note":"Noon snapshots of causal factor availability, not complete per-minute feature coverage. Market closure and absent prior anchors can be legitimate gaps."}


def repair_plan(report,chosen):
    ambiguous=set(report["timeline_metadata"].get("ambiguous_factors",[]))
    planned=[]
    for w in reversed(report["windows"]):
        for k in chosen:
            x=w["factors"][k]
            if k not in ambiguous and x["fraction"]<THRESHOLD:
                planned.append({"from":w["from"],"to_exclusive":w["to_exclusive"],
                                "factor":k,"before":x["fraction"]})
    return planned


def hard_failure(record):
    reasons=[str(record.get("reason",""))]
    reasons.extend(str(x.get("reason","")) for x in record.get("attempts",[]))
    if any("key_rejected" in r for r in reasons):return "key_rejected"
    if any(any(code in r for code in ("source_restriction","series_unavailable",
                                      "historical_vintages_unavailable",
                                      "Source differs from existing series")) for r in reasons):
        return "unsupported_or_conflicting_series"
    return None


def run(root,manifest,*,repair,confirmed,max_windows,include_sp500,progress=print):
    if repair and not confirmed:
        raise ValueError("Review historical data permissions and availability assumptions; use --confirm-reviewed")
    if not 1<=max_windows<=36:raise ValueError("Bounded factor-window count 1..36")
    if not (root/"data").is_dir():raise ValueError("Shared data directory unavailable")
    service.DATA=root/"data"
    load_dotenv(root/".env",override=False)
    value,digest=fg.read_json(manifest)
    train,old_validation,excluded=v5.development_scope(value)
    dates=train+old_validation
    if not dates or set(dates)&set(excluded) or max(dates)>=min(excluded):
        raise ValueError("Excluded evaluation dates must remain outside development scope")
    ranges=windows(dates)
    before=scan(ranges)
    chosen=tuple(feeds.FRED_SERIES) if include_sp500 else DEFAULT_FACTORS
    plan=repair_plan(before,chosen)
    report={"version":"v5_daily_context_repair_v1","manifest_sha256":digest,
            "first_session":dates[0],"last_session":dates[-1],"excluded_from":excluded[0],
            "state":"audit_complete","fred_key_configured":bool(os.getenv("FRED_API_KEY","").strip()),
            "before":before,"plan":plan,"attempts":[],"blocked_factors":{},
            "sp500_included":include_sp500,"trade_qualified":False,"broker_orders_enabled":False,
            "notes":["Existing Alpaca proxy history is not downloaded again.",
                     "Unmapped intraday futures, Asian exchanges and participant reports require their own authorized archives.",
                     "Source-native event and archive availability timestamps are preserved."]}
    out=root/"results"/("banknifty_v5_daily_context_repair_"+uuid.uuid4().hex+".json")
    out.parent.mkdir(parents=True,exist_ok=True)
    def save():
        temp=out.with_suffix(".tmp")
        temp.write_text(json.dumps(report,indent=2,allow_nan=False),encoding="utf-8")
        temp.replace(out)
    save()
    progress("BEFORE "+json.dumps({k:before["total"][k] for k in feeds.FRED_SERIES},indent=2))
    progress("Deficient supported factor-windows: "+str(len(plan)))
    if repair and report["fred_key_configured"]:
        report["state"]="repair_running";save()
        for item in plan:
            factor=item["factor"]
            if factor in report["blocked_factors"]:continue
            if len(report["attempts"])>=max_windows:break
            a,b=date.fromisoformat(item["from"]),date.fromisoformat(item["to_exclusive"])
            if not fred.alpha_retraining.safe_window(mc._now()):
                report["state"]="paused_market_priority";break
            progress("REPAIR "+factor+" "+str(a)+" -> "+str(b))
            # Existing adapter handles storage safety, reviewed vintages,
            # source identity and rate-limit classification.
            result=fred.backfill(a,b,confirmed=True,factors=(factor,))
            outcome=result.get("factors",{}).get(factor,{})
            report["attempts"].append({**item,"result":result})
            progress("RESULT "+factor+" "+str(outcome.get("state",result.get("state"))))
            fatal=hard_failure(outcome)
            if fatal:
                report["blocked_factors"][factor]=fatal
            save()
            if result["state"]=="provider_rate_limited":
                report["state"]="paused_provider_rate_limit";break
            if fatal=="key_rejected":
                report["state"]="paused_key_rejected";break
            if outcome.get("state")=="paused_market_priority":
                report["state"]="paused_market_priority";break
        if report["state"]=="repair_running":
            report["state"]="bounded_repair_finished"
        report["after"]=scan(ranges)
        report["remaining_plan"]=repair_plan(report["after"],chosen)
    elif repair:
        report["state"]="fred_key_missing"
    save()
    final=report.get("after",before)
    progress("AFTER "+json.dumps({k:final["total"][k] for k in feeds.FRED_SERIES},indent=2))
    progress("STATE "+report["state"])
    progress("REPORT "+str(out))
    return report


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--shared-root",type=Path,required=True)
    p.add_argument("--v4-manifest",type=Path,required=True)
    p.add_argument("--repair",action="store_true")
    p.add_argument("--confirm-reviewed",action="store_true")
    p.add_argument("--max-factor-windows",type=int,default=18)
    p.add_argument("--include-sp500",action="store_true",
                   help="Retry S&P 500 vintages only after verifying historical provider entitlement")
    a=p.parse_args()
    run(a.shared_root.resolve(),a.v4_manifest,repair=a.repair,confirmed=a.confirm_reviewed,
        max_windows=a.max_factor_windows,include_sp500=a.include_sp500,
        progress=lambda s:print(s,flush=True))


if __name__=="__main__":
    main()
