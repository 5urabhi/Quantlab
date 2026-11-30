"""Audit and selectively repair missing historical daily FRED context for V5.

Uses the frozen development calendar, explicit archive availability and the
existing bounded provider adapter. No BANKNIFTY downloads, training, orders,
or retrieval of excluded evaluation dates.
"""
import argparse
from contextlib import closing
from collections import Counter
from statistics import median
from datetime import date, datetime, time, timedelta
import json
import os
from pathlib import Path
import sqlite3
import uuid

from dotenv import load_dotenv
from scripts import benchmark_banknifty_feature_groups as fg
from scripts import benchmark_banknifty_v5 as v5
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


def release_lag_audit(db,start,stop):
    """Inspect existing vintages, including rows published after the study cutoff.

    These metadata never become model inputs. Group by original observation
    to distinguish late first publication from subsequent revision receipts.
    """
    if not mc._exists(db,"market_context_observations"):
        return {}
    keys=tuple(feeds.FRED_SERIES)
    marks=",".join("?" for _ in keys)
    rows=db.execute("""SELECT o.factor,i.source,o.event_utc,MIN(o.available_utc)
        FROM market_context_observations o JOIN market_context_imports i USING(receipt_sha256)
        WHERE i.mode='archive' AND o.factor IN ("""+marks+""")
          AND o.event_utc>=? AND o.event_utc<?
        GROUP BY o.factor,i.source,o.event_utc ORDER BY o.factor,o.event_utc LIMIT 100001""",
        (*keys,mc._iso(start),mc._iso(stop))).fetchall()
    if len(rows)>100000:raise ValueError("Daily archive metadata exceeds audit bound")
    grouped={k:[] for k in keys}
    for factor,source,event,available in rows:
        if source!="FRED:"+feeds.FRED_SERIES[factor]:continue
        e,a=mc._stamp(event),mc._stamp(available)
        if a<e:continue
        grouped[factor].append((e,a,(a-e).total_seconds()/86400))
    out={}
    for k,items in grouped.items():
        if not items:
            out[k]={"distinct_events":0};continue
        lags=[x[2] for x in items]
        out[k]={"distinct_events":len(items),"first_event_utc":mc._iso(items[0][0]),
                "last_event_utc":mc._iso(items[-1][0]),
                "median_first_stored_availability_lag_days":median(lags),
                "max_first_stored_availability_lag_days":max(lags),
                "events_first_stored_available_after_7_days":sum(x>7 for x in lags),
                "events_first_stored_available_after_study":sum(a>stop for _,a,_ in items),
                "examples_late":[{"event_utc":mc._iso(e),"available_utc":mc._iso(a),"lag_days":lag}
                                 for e,a,lag in items if lag>7][:4]}
    return out


def missing_reasons(dates,timelines):
    """Distinguish no as-of vintage, age rejection, and prior-anchor gaps."""
    result={}
    for factor in feeds.FRED_SERIES:
        reasons=Counter()
        for day in dates:
            cutoff=datetime.combine(day,CUTOFF,feeds.IST)
            timeline=timelines.get(factor)
            rows=timeline.at(cutoff) if timeline else ()
            if not rows:
                reason="no_asof_observation"
            else:
                event,_,value,_,_=rows[0]
                age=(cutoff-event).total_seconds()/3600
                if not 0<=age<=168:reason="latest_event_older_than_7_days_or_future"
                elif value is None:reason="conflicting_latest_value"
                elif len(rows)<2:reason="missing_prior_event"
                elif rows[1][2] is None:reason="conflicting_prior_value"
                elif not 0<(event-rows[1][0]).total_seconds()/3600<=168:reason="prior_event_gap_over_7_days"
                elif mc.FACTORS[factor][0]=="daily_return" and min(value,rows[1][2])<=0:reason="invalid_price"
                else:reason="usable"
            reasons[reason]+=1
        result[factor]=dict(reasons)
    return result


def scan(ranges):
    path=shared_market_data.database_path()
    start=datetime.combine(ranges[0][0],time.min,feeds.IST)
    stop=datetime.combine(ranges[-1][1],time.min,feeds.IST)
    if path.is_file():
        with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=10)) as db:
            db.execute("PRAGMA query_only=ON")
            timelines,meta=mc.load_timelines(db,start,stop,"archive")
            lags=release_lag_audit(db,start,stop)
    else:
        timelines,meta={},{"rows":0,"ambiguous_factors":[]}
        lags={}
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
            "total":total,"windows":records,"stored_release_lags":lags,
            "fred_missing_reasons":missing_reasons([d for _,_,days in ranges for d in days],timelines),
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


def window_key(item):
    return (item["factor"],item["from"],item["to_exclusive"])


def verified_prior_windows(root,manifest_hash):
    """Resume from persisted reports only when the original receipt still exists."""
    path=shared_market_data.database_path()
    if not path.is_file():return {}
    folder=root/"results"
    candidates=sorted(folder.glob("banknifty_v5_daily_context_repair_*.json"))
    if len(candidates)>256:
        raise ValueError("Too many repair reports; archive old reports outside results")
    saved={}
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=10)) as db:
        db.execute("PRAGMA query_only=ON")
        if not all(mc._exists(db,t) for t in ("market_context_imports","market_context_raw_reports","market_context_observations")):
            return {}
        for file in candidates:
            if file.is_symlink() or not file.is_file() or file.stat().st_size>8*1024**2:continue
            try:
                previous=json.loads(file.read_text(encoding="utf-8"))
                if previous.get("manifest_sha256")!=manifest_hash or previous.get("version") not in (
                        "v5_daily_context_repair_v1","v5_daily_context_repair_v2"):continue
                for item in previous.get("attempts",[]):
                    factor=item["factor"]
                    if factor not in feeds.FRED_SERIES:continue
                    row=item["result"]["factors"].get(factor,{})
                    digest=row.get("receipt_sha256")
                    if row.get("state") not in ("saved","already_present") or not isinstance(digest,str):continue
                    found=db.execute("""SELECT 1 FROM market_context_imports i
                        JOIN market_context_raw_reports r USING(receipt_sha256)
                        JOIN market_context_observations o USING(receipt_sha256)
                        WHERE i.receipt_sha256=? AND i.source=? AND i.mode='archive' AND o.factor=? LIMIT 1""",
                        (digest,"FRED:"+feeds.FRED_SERIES[factor],factor)).fetchone()
                    if found:saved[window_key(item)]=digest
            except (OSError,ValueError,KeyError,TypeError,AttributeError):continue
    return saved


def fair_plan(plan,chosen):
    """Round-robin factors, newest missing window within each factor."""
    queues={k:[p for p in plan if p["factor"]==k] for k in chosen}
    return [queues[k][i] for i in range(max(map(len,queues.values()),default=0))
            for k in chosen if i<len(queues[k])]


def hard_failure(record):
    reasons=[str(record.get("reason",""))]
    reasons.extend(str(x.get("reason","")) for x in record.get("attempts",[]))
    if any("key_rejected" in r for r in reasons):return "key_rejected"
    if any(any(code in r for code in ("source_restriction","series_unavailable",
                                      "historical_vintages_unavailable",
                                      "Source differs from existing series")) for r in reasons):
        return "unsupported_or_conflicting_series"
    return None


def run(root,manifest,*,repair,confirmed,max_windows,include_sp500,factors=None,retry_saved=False,progress=print):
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
    if factors is not None:
        if not factors or len(set(factors))!=len(factors) or any(k not in chosen for k in factors):
            raise ValueError("Select supported distinct FRED factors; SP500 requires explicit opt-in")
        chosen=tuple(factors)
    full_plan=repair_plan(before,chosen)
    previous={} if retry_saved else verified_prior_windows(root,digest)
    skipped=[{**p,"receipt_sha256":previous[window_key(p)]} for p in full_plan if window_key(p) in previous]
    plan=fair_plan([p for p in full_plan if window_key(p) not in previous],chosen)
    report={"version":"v5_daily_context_repair_v2","manifest_sha256":digest,
            "first_session":dates[0],"last_session":dates[-1],"excluded_from":excluded[0],
            "state":"audit_complete","fred_key_configured":bool(os.getenv("FRED_API_KEY","").strip()),
            "before":before,"plan":plan,"attempts":[],"blocked_factors":{},
            "selected_factors":list(chosen),"previously_saved_windows_skipped":skipped,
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
    progress("STORED RELEASE LAGS "+json.dumps(before.get("stored_release_lags",{}),indent=2))
    progress("MISSING REASONS "+json.dumps(before.get("fred_missing_reasons",{}),indent=2))
    progress("Previously saved windows skipped: "+str(len(skipped)))
    progress("Deficient unattempted factor-windows: "+str(len(plan)))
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
        progress("AFTER MISSING REASONS "+json.dumps(report["after"].get("fred_missing_reasons",{}),indent=2))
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
    p.add_argument("--factors",help="Comma-separated supported FRED factor identities")
    p.add_argument("--retry-saved",action="store_true",
                   help="Explicitly retry already saved windows; normally these are skipped")
    a=p.parse_args()
    run(a.shared_root.resolve(),a.v4_manifest,repair=a.repair,confirmed=a.confirm_reviewed,
        max_windows=a.max_factor_windows,include_sp500=a.include_sp500,
        factors=tuple(a.factors.split(",")) if a.factors else None,retry_saved=a.retry_saved,
        progress=lambda s:print(s,flush=True))


if __name__=="__main__":
    main()
