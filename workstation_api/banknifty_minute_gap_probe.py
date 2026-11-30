"""Isolated, resumable BankNIFTY historical minute-gap recovery probe.

Only dates with both observed index minutes and cached broker daily activity
are eligible. Original replies stay outside the canonical price loader.
Never replace overlapping bars or promote probe data during active training.
"""
from datetime import date,datetime,timedelta,timezone
from dataclasses import asdict
from collections import Counter
from pathlib import Path
import pandas as pd
import json
import math
import os
import uuid
from index_research import dhan_data as dhan
from . import service,index_spot,historical_alpha as hist
from . import banknifty_dhan_daily_reference as daily,banknifty_calendar_reference as cal
from . import banknifty_research_weights as w,job_safety

VERSION="banknifty_isolated_minute_gap_probe_v1"
MAX_BYTES=16*1024*1024
MAX_DATES=60
MAX_SPAN=60

def windows(dates):
    """Combine neighboring observed dates without broad historical downloads."""
    days=sorted({date.fromisoformat(d) for d in dates})
    if len(days)>MAX_DATES:raise ValueError("Probe date budget exceeded")
    if not days:return []
    start=prior=days[0];out=[]
    for day in days[1:]:
        if (day-prior).days>4 or (day-start).days>=MAX_SPAN:
            out.append((start,prior+timedelta(days=1)))
            start=day
        prior=day
    out.append((start,prior+timedelta(days=1)))
    return out

def body(inst,start,stop):
    if inst.label!="BANKNIFTY_INDEX" or inst.exchange_segment!="IDX_I" or inst.instrument!="INDEX":
        raise ValueError("Require exact BankNIFTY spot identity")
    return {"securityId":inst.security_id,"exchangeSegment":"IDX_I","instrument":"INDEX",
            "oi":False,"interval":"1","fromDate":start.isoformat()+" 00:00:00",
            "toDate":stop.isoformat()+" 00:00:00"}

def normalize(response,inst,start,stop,*,quality=None):
    # The shared converter rejects malformed arrays, conflicting duplicate
    # timestamps and all-invalid responses. Its accepted frame excludes every
    # rejected bar. Preserve the untouched reply in the isolated receipt;
    # never discard otherwise valid observations merely because some failed.
    frame=dhan.candles_to_frame(response,inst)
    total=int(frame.attrs.get("total_provider_bars",len(frame)))
    rejected=int(frame.attrs.get("rejected_provider_bars",0))
    if frame.empty or total>MAX_SPAN*1500 or len(frame)+rejected!=total:
        raise ValueError("Empty, oversized or inconsistent minute probe")
    sidecar=frame.attrs.get("rejected_provider_rows")
    if rejected and (sidecar is None or len(sidecar)!=rejected):
        raise ValueError("Rejected bar evidence unavailable")
    reasons=Counter();by_date=Counter();by_slot={}
    rejected_outside_scope=0
    if rejected:
        for r in sidecar.itertuples(index=False):
            reasons[str(r.reason)]+=1
            t=r.datetime
            if pd.isna(t) or not start<=t.date()<stop:
                rejected_outside_scope+=1;continue
            slot=t.hour*60+t.minute-555
            if t.second or t.microsecond or not 0<=slot<375:
                rejected_outside_scope+=1;continue
            day=t.date().isoformat()
            by_date[day]+=1
            by_slot.setdefault(day,set()).add(slot)
    rows={};outside_dates=0;outside_grid=0
    for r in frame.itertuples(index=False):
        t=r.datetime
        if not start<=t.date()<stop:
            outside_dates+=1;continue
        slot=t.hour*60+t.minute-555
        if t.second or t.microsecond:raise ValueError("Non-minute timestamp in minute reply")
        if not 0<=slot<375:
            outside_grid+=1;continue
        val=tuple(float(getattr(r,k)) for k in ("open","high","low","close","volume"))
        if not all(math.isfinite(x) for x in val) or min(val[:4])<=0 or val[4]<0 or val[1]<max(val[0],val[2],val[3]) or val[2]>min(val[0],val[1],val[3]):
            raise ValueError("Invalid minute probe OHLCV")
        group=rows.setdefault(t.date().isoformat(),{})
        if slot in group:raise ValueError("Duplicate normalized minute slot")
        group[slot]=val
    if not rows:raise ValueError("No usable normal-grid minutes in reply")
    if quality is not None:
        quality.update(total_provider_bars=total,accepted_provider_bars=len(frame),
                       rejected_provider_bars=rejected,rejected_reason_counts=dict(reasons),
                       rejected_normal_grid_rows_by_date=dict(sorted(by_date.items())),
                       rejected_normal_grid_slots_by_date={d:sorted(v) for d,v in sorted(by_slot.items())},
                       rejected_outside_scope_or_grid_rows=rejected_outside_scope,
                       accepted_outside_requested_dates=outside_dates,
                       accepted_outside_normal_grid=outside_grid,
                       accepted_normal_grid_rows=sum(len(v) for v in rows.values()),
                       rejected_bars_used_as_prices=0)
    return rows

def compare(original,received):
    missing=set(range(375))-set(original)
    overlap=set(original)&set(received)
    conflicts=[i for i in sorted(overlap) if any(not math.isclose(x,y,rel_tol=1e-9,abs_tol=1e-7) for x,y in zip(original[i],received[i]))]
    recovered=sorted(missing&set(received))
    return {"before_slots":len(original),"provider_slots":len(received),
            "missing_before":len(missing),"recovered_slots":recovered,
            "still_missing_slots":sorted(missing-set(received)),
            "overlap_conflict_slots":conflicts,"original_slots_absent_from_probe":sorted(set(original)-set(received)),
            "candidate_union_slots":len(set(original)|set(received)),
            "safe_nonconflicting_candidate":bool(recovered) and bool(overlap) and not conflicts,
            "promoted":False}

def root():
    p=service.DATA/"dhan"/"banknifty_gap_probe"
    if any(q.is_symlink() for q in (service.DATA,p.parent,p)):raise ValueError("Unsafe probe directory")
    return p

def read_receipt(path,inst,start,stop,now,*,quality=None):
    if path.is_symlink() or not path.is_file() or not 0<path.stat().st_size<=MAX_BYTES:
        raise ValueError("Invalid probe receipt path")
    v=json.loads(path.read_text(encoding="utf-8"));digest=v.pop("receipt_sha256")
    observed=datetime.fromisoformat(v["observed_utc"])
    if (digest!=w.digest(w.canonical(v)) or v["version"]!=VERSION or v["request"]!=body(inst,start,stop)
            or v["instrument"]!=asdict(inst) or observed.tzinfo is None or observed>now):
        raise ValueError("Probe receipt verification failed")
    return normalize(v["response"],inst,start,stop,quality=quality),digest

def save_receipt(path,inst,source,start,stop,response,now):
    # Store the response before quality assessment, including rejected or
    # all-invalid replies. A blocked receipt stays blocked on replay; review
    # it before any fresh request. This directory is not a model input.
    v={"version":VERSION,"instrument":asdict(inst),"identity_source":source,
       "request":body(inst,start,stop),"observed_utc":now.isoformat(),"response":response,
       "source":"Dhan v2 /charts/intraday","promoted":False}
    raw=w.canonical({**v,"receipt_sha256":w.digest(w.canonical(v))})
    if len(raw)>MAX_BYTES:raise ValueError("Probe receipt size exceeded")
    tmp=path.parent/("."+uuid.uuid4().hex+".tmp")
    try:
        with tmp.open("xb") as f:
            os.fchmod(f.fileno(),0o600);f.write(raw);f.flush();os.fsync(f.fileno())
        try:os.link(tmp,path)
        except FileExistsError:pass
    finally:tmp.unlink(missing_ok=True)

def run(audit,*,download=False,progress=print,fetcher=None,now=None):
    now=now or datetime.now(timezone.utc)
    start=date.fromisoformat(audit["from_inclusive"]);stop=date.fromisoformat(audit["to_exclusive"])
    d=daily.sync(start,stop,download=False,now=now)
    if d["state"]!="complete_requested_windows":raise ValueError("Verified cached broker daily windows required")
    candidates=sorted(set(cal.review_saved_calendar(audit)["remaining_unclassified_weekdays"])&set(d["rows"]))
    if len(candidates)>MAX_DATES:raise ValueError("Candidate date budget exceeded")
    if not candidates:raise ValueError("No corroborated unresolved dates")
    first=date.fromisoformat(candidates[0]);last=date.fromisoformat(candidates[-1])+timedelta(days=1)
    original,hashes,rejected=hist.shared_index_sources(first,last,[hist.MAX_TOTAL])
    if rejected:raise ValueError("Original index receipt failures; review before probing")
    dates=[day for day in candidates if 0<len(original.get(day,{}))<375]
    inst,source=index_spot.resolve_with_evidence("banknifty_pit")
    if inst is None:raise ValueError("Exact BankNIFTY identity unavailable")
    directory=root()
    if download:directory.mkdir(parents=True,exist_ok=True)
    report={"version":VERSION,"source_hashes":hashes,"requested_candidate_dates":candidates,
            "eligible_partial_dates":dates,"windows":[],"sessions":[],"provider_requests":0,
            "price_mutations":0,"promoted":False,"trade_qualified":False}
    for a,b in windows(dates):
        payload=body(inst,a,b)
        path=directory/(w.digest(w.canonical(payload))+".json")
        window={"from":a.isoformat(),"to_exclusive":b.isoformat()}
        quality={}
        try:
            if path.exists() or path.is_symlink():
                rows,digest=read_receipt(path,inst,a,b,now,quality=quality);state="reused"
            elif not download:
                report["windows"].append({**window,"state":"not_acquired"});continue
            else:
                if fetcher is None:
                    from .underlying_session_repair import provider_guard
                    provider_guard(datetime.now(timezone.utc))
                progress(f"PROBE BANKNIFTY {a} .. {b} (exclusive)")
                report["provider_requests"]+=1
                response=fetcher("/charts/intraday",payload) if fetcher else dhan._post_json("/charts/intraday",payload,os.environ.get("DHAN_ACCESS_TOKEN",""))
                observed=now if fetcher else datetime.now(timezone.utc)
                save_receipt(path,inst,source,a,b,response,observed)
                rows,digest=read_receipt(path,inst,a,b,observed,quality=quality);state="downloaded"
            report["windows"].append({**window,"state":state,"receipt_sha256":digest,"quality":quality})
            for day in dates:
                if a.isoformat()<=day<b.isoformat():
                    report["sessions"].append({"date":day,**compare(original[day],rows.get(day,{})),
                                              "rejected_normal_grid_rows":quality["rejected_normal_grid_rows_by_date"].get(day,0),
                                              "rejected_normal_grid_slots":quality["rejected_normal_grid_slots_by_date"].get(day,[]),
                                              "probe_receipt_sha256":digest})
        except (ValueError,OSError,RuntimeError,TypeError,KeyError,OverflowError) as exc:
            report["windows"].append({**window,"state":"blocked","reason":job_safety.scrub(exc)[:180],
                                      "isolated_receipt_present":path.is_file() and not path.is_symlink()})
            break
    report["summary"]={"eligible_dates":len(dates),"compared_dates":len(report["sessions"]),
                       "missing_minutes_before":sum(375-len(original[d]) for d in dates),
                       "observed_candidate_recovered_minutes":sum(len(r["recovered_slots"]) for r in report["sessions"]),
                       "nonconflicting_candidate_recovered_minutes":sum(len(r["recovered_slots"]) for r in report["sessions"] if r["safe_nonconflicting_candidate"]),
                       "overlap_conflicts":sum(len(r["overlap_conflict_slots"]) for r in report["sessions"]),
                       "rejected_provider_bars":sum(v.get("quality",{}).get("rejected_provider_bars",0) for v in report["windows"]),
                       "rejected_normal_grid_rows_on_compared_dates":sum(r["rejected_normal_grid_rows"] for r in report["sessions"]),
                       "missing_minutes_after_candidate_union":sum(len(r["still_missing_slots"]) for r in report["sessions"]) if len(report["sessions"])==len(dates) else None}
    report["state"]="all_eligible_dates_compared" if len(report["sessions"])==len(dates) else "partial"
    return report
