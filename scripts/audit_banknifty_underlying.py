"""Receipt-backed BANKNIFTY spot audit. No option IO, model training or orders.

Audit original regular-comparison slots, dated constituent evidence, causal
feature samples and local global archive. Repair is a separate opt-in bounded
loopback workflow; never infer a missing trading day from a weekday alone.
"""
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
import argparse
import csv
import io
import json
import re
import resource
import time
import uuid

import numpy as np

from scripts import benchmark_market_dynamics as d
from scripts import market_dynamics_history as hist
from workstation_api import (service, historical_alpha as h,
    banknifty_forecast_features as f, nse_session_policy as policy,
    dhan_checkpoint, intraday_parquet as pq, cockpit_sources, index_spot)

from workstation_api import historical_gap_registry as gap_registry

VERSION="banknifty_underlying_audit_v1"
TARGET="INDEX:BANKNIFTY"
INDICES=(TARGET,*f.PEERS)
IDENTITY=re.compile(r"(?:NSE_EQ|BSE_EQ):[0-9]{1,12}")
MINUTES=375
PARTS=("training","validation","evaluation")
FEATURE_NAMES=(*d.ASSET_FIELDS,"session_vwap_proxy_distance_pct","session_log_volume")


def save(path,value):
    from scripts.prepare_banknifty_data import save_json
    save_json(path,value)


def valid(a,n=MINUTES):
    if a is None:return np.zeros(n,bool)
    x=a[:n,:4]
    return (np.isfinite(x).all(axis=1)&(x>0).all(axis=1)&
            (x[:,1]>=np.maximum.reduce(x[:,[0,2,3]],axis=1))&
            (x[:,2]<=np.minimum.reduce(x[:,[0,1,3]],axis=1)))


def minutes_for(identity,day):
    return policy.cash_bank_minutes(day,identity) if IDENTITY.fullmatch(identity) else MINUTES


def missing_ranges(mask):
    ix=np.flatnonzero(~mask)
    if not len(ix):return []
    runs=np.split(ix,np.flatnonzero(np.diff(ix)>1)+1)
    return [[int(r[0]),int(r[-1])+1] for r in runs]


def clock(m):
    m+=9*60+15
    return f"{m//60:02d}:{m%60:02d}"


def reviewed_calendar(path,start,stop,label):
    if path is None:return {},{"state":"observed_session_evidence_only"}
    if not label or path.is_symlink() or not path.is_file() or path.stat().st_size>250000:
        raise ValueError("Supply bounded reviewed calendar CSV and source label")
    raw=path.read_bytes();reader=csv.DictReader(io.StringIO(raw.decode("utf-8-sig")))
    if reader.fieldnames!=["session_date","state"]:
        raise ValueError("Calendar columns: session_date,state; REGULAR/CLOSED/SPECIAL")
    states={}
    for row in reader:
        day=date.fromisoformat(row["session_date"]).isoformat()
        if None in row or day in states or row["state"] not in ("REGULAR","CLOSED","SPECIAL"):
            raise ValueError("Invalid or duplicate reviewed calendar row")
        states[day]=row["state"]
    required={(start+timedelta(days=i)).isoformat() for i in range((stop-start).days)}
    if set(states)!=required:raise ValueError("Reviewed calendar must cover every requested date")
    return states,{"state":"user_reviewed_not_independently_certified","source":label[:300],
                   "sha256":sha256(raw).hexdigest()}


def session_evidence(indices,start,stop,calendar):
    target=indices.get(TARGET,{})
    observed=set().union(*(set(s) for s in indices.values()))
    complete_peer={day for name,source in indices.items() if name!=TARGET
                   for day,a in source.items() if valid(a).all()}
    # A partial target is evidence of market activity, not of the full
    # regular schedule. Complete peer/target or reviewed REGULAR is stronger.
    regular=set();unknown=[];special=[];contradictions=[];reasons={}
    for i in range((stop-start).days):
        day=start+timedelta(days=i);key=day.isoformat()
        if key in calendar:
            state=calendar[key]
            if state=="REGULAR":regular.add(key);reasons[key]="reviewed_regular"
            elif key in observed:
                special.append(key)
                if state=="CLOSED":contradictions.append(key)
            continue
        if day.weekday()>=5:
            if key in observed:special.append(key)
            continue
        if valid(target.get(key)).all() or key in complete_peer:
            regular.add(key);reasons[key]="observed_complete_index_or_peer"
        else:
            unknown.append(key)
    return sorted(regular),{"regular_expected_dates":sorted(regular),
        "regular_evidence_by_date":reasons,"unclassified_weekdays":unknown,
        "observed_nonregular_or_special_dates":special,"calendar_conflicts":contradictions,
        "partial_target_dates_without_regular_evidence":sorted(set(target)&set(unknown)),
        "note":"Observed complete regular-comparison index/peer sessions are evidence, not a certified exchange calendar. Unknown weekdays and special sessions are excluded from automatic repairs."}


def read_index(identity,start,stop):
    try:
        bars,hashes,errors=h.shared_index_sources(start,stop,[h.MAX_TOTAL],identity=identity)
        return {day:f.dense(rows) for day,rows in bars.items()},{"state":"verified",
                    "source_hashes":hashes,"rejected_receipts":errors}
    except (ValueError,OSError,KeyError,TypeError,OverflowError,csv.Error) as exc:
        # If receipts exist but none can be used, don't classify as a clean
        # missing source: their bytes/identity may require manual review.
        candidates=cockpit_sources._candidates(identity)
        return {},{"state":"unverified" if candidates else "absent",
                   "reason":type(exc).__name__,"source_hashes":{}}


def equity_ids(membership):
    ids={identity for values in membership.values() for identity in values.values()}
    root=service.DATA/"dhan"/"history"
    if root.is_symlink():raise ValueError("Unsafe equity history root")
    for segment in ("NSE_EQ","BSE_EQ"):
        path=root/segment
        if path.is_symlink():raise ValueError("Unsafe equity history segment")
        if not path.is_dir():continue
        for child in path.iterdir():
            key=segment+":"+child.name
            if IDENTITY.fullmatch(key) and child.is_dir() and not child.is_symlink() and (
                    (child/"1m.csv").exists() or (child/"1m.json").exists()):
                ids.add(key)
    if len(ids)>hist.MAX_EQUITIES:raise ValueError("Underlying equity audit exceeds bounded universe")
    return sorted(ids)


def read_equity(identity,start,stop,reused=None,expected_sha=None):
    try:
        path,sidecar=pq._raw(identity)
        if path.parent.is_symlink() or sidecar.parent.is_symlink():raise ValueError("Unsafe equity directory")
        if not path.exists() and not sidecar.exists():return {},{"state":"absent"}
        receipt=dhan_checkpoint._read_receipt(sidecar,identity=identity,interval=1)
        if reused is not None and expected_sha==receipt["sha256"] and path.is_file():
            # Earlier load_membership verified these exact original bytes.
            source=reused
        else:
            rows=h._read_file(path,receipt["sha256"],start,stop,[h.MAX_TOTAL],receipt["rows"])
            source={day:f.dense(bars) for day,bars in rows.items()}
        # Recheck content hash for reused evidence to detect concurrent mutation.
        if reused is not None and expected_sha==receipt["sha256"] and dhan_checkpoint.digest(path)!=expected_sha:
            raise ValueError("Source changed after membership read")
        return source,{"state":"verified","sha256":receipt["sha256"],"receipt_rows":receipt["rows"],
            "checked_request_ranges":receipt["coverage"],"rejected_provider_bars":receipt.get("rejected_provider_bars"),
            "minute_adjustment_convention":"not_verified_by_original_candle_receipt",
            "note":"Price/volume source integrity is distinct from corporate-action and total-return adjustment verification."}
    except (ValueError,OSError,KeyError,TypeError,OverflowError,csv.Error) as exc:
        return {},{"state":"unverified","reason":type(exc).__name__}


def partition_days(target):
    dates=sorted(day for day,a in target.items() if date.fromisoformat(day).weekday()<5 and valid(a).any())
    try:
        return {name:list(group) for name,group in zip(PARTS,hist.full_splits(dates))}
    except ValueError:
        return {"unpartitioned":dates}


def summarize_rows(identity,source,expected,parts,meta):
    rows=[];totals={};expected=set(expected)
    # Never infer a nonmember listing interval from today's catalog. The
    # denominator for those equities is their observed regular days only.
    for day in sorted(expected|set(source)):
        n=minutes_for(identity,day);a=source.get(day);mask=valid(a,n)
        actual=int(mask.sum());wanted=day in expected
        volume=int((np.isfinite(a[:n,4])&(a[:n,4]>=0)&mask).sum()) if a is not None else 0
        positive=int(((a[:n,4]>0)&mask).sum()) if a is not None else 0
        scope=next((p for p,ds in parts.items() if day in ds),"outside_target_partitions")
        state=("not_verified" if meta["state"]=="unverified" else
               "complete" if actual==n else "partial" if actual else "missing") if wanted else "observed_outside_expected"
        gaps=missing_ranges(mask) if wanted and meta["state"]!="unverified" else []
        rows.append({"identity":identity,"session":day,"partition":scope,"expected":wanted,
                     "scheduled_slots":n if wanted else None,"observed_slots":actual if meta["state"]!="unverified" else None,
                     "volume_slots":volume,"positive_volume_slots":positive,
                     "missing_ranges_slots_end_exclusive":gaps,
                     "missing_ranges_ist_end_exclusive":[[clock(x),clock(y)] for x,y in gaps],
                     "state":state})
        item=totals.setdefault(scope,Counter())
        if wanted:
            item["expected_sessions"]+=1;item["scheduled_slots"]+=n
            item[state+"_sessions"]+=1
            if meta["state"]!="unverified":
                item["observed_slots"]+=actual;item["missing_slots"]+=n-actual
                item["volume_slots"]+=volume;item["positive_volume_slots"]+=positive
        elif actual:item["observed_outside_expected_sessions"]+=1
    for item in totals.values():
        den=item["scheduled_slots"];unverified=item["not_verified_sessions"]>0
        item["coverage_fraction"]=None if not den or unverified else item["observed_slots"]/den
    seen=sorted(day for day,a in source.items() if valid(a,minutes_for(identity,day)).any())
    return {"first_observed":seen[0] if seen else None,"last_observed":seen[-1] if seen else None,
            "observed_sessions":len(seen),"partitions":{k:dict(v) for k,v in totals.items()}},rows


def anomaly_flags(identity,source):
    """Large discontinuities for review, not diagnosed corporate actions."""
    result=[];previous=None;total=0
    for day,a in sorted(source.items()):
        n=minutes_for(identity,day);mask=valid(a,n);ix=np.flatnonzero(mask)
        if not len(ix):continue
        if previous and mask[0] and (date.fromisoformat(day)-date.fromisoformat(previous[0])).days<=7:
            change=float(a[0,0]/previous[1]-1)
            if abs(change)>=.2:
                total+=1
                if len(result)<200:result.append({"session":day,"kind":"large_inter_session_gap","return_fraction":change})
        contiguous=ix[1:][np.diff(ix)==1]
        for j in contiguous:
            move=float(a[j,3]/a[j-1,3]-1)
            if abs(move)>=.1:
                total+=1
                if len(result)<200:result.append({"session":day,"minute":clock(int(j)),
                             "kind":"large_adjacent_close_change","return_fraction":move})
        previous=(day,float(a[n-1,3])) if mask[-1] else None
    return {"flag_count":total,"examples":result,"adjustment_certified":False,
            "note":"Review against dated official corporate actions, provider adjustment convention and security identity; no automatic price adjustment or data deletion."}


def feature_sample(identity,source,parts):
    """Deterministic per-partition samples: independent EMA/CPR and prefix check.

    This is sampled numerical QA, not an exhaustive feature certification.
    """
    out={};col={key:i for i,key in enumerate(d.ASSET_FIELDS)}
    for name,dates in parts.items():
        eligible=[day for day in dates if day in source and valid(source[day],minutes_for(identity,day)).any()]
        chosen=sorted({eligible[i] for i in (0,len(eligible)//2,len(eligible)-1)}) if eligible else []
        counts=np.zeros(len(FEATURE_NAMES),dtype=np.int64);failures=[];observed=0;checks=0
        for day in chosen:
            a=source[day];n=minutes_for(identity,day)
            prev=d.direction.prior_weekday(day);q=minutes_for(identity,prev);prior=source.get(prev)
            values=d.full_asset_features(a,prior,[],n=n,q=q)
            d.add_clock_context(values,a,day,None,n)
            vw=d.session_volume_features(a,n)
            packed=np.column_stack((values,vw))
            counts+=np.isfinite(packed).sum(axis=0);observed+=int(valid(a,n).sum())
            try:
                present=valid(a,n);np.testing.assert_array_equal(values[:n,0]>0,present)
                full_prior=valid(prior,q).all()
                # Compare recursive EMA to independently evaluated close path.
                ix=np.flatnonzero(present)
                for run in np.split(ix,np.flatnonzero(np.diff(ix)>1)+1):
                    if not len(run):continue
                    c=a[run,3]
                    for span in d.EMA:
                        history=np.r_[prior[:q,3],c] if run[0]==0 and full_prior else c
                        e=float(history[0]);series=[]
                        for p in history:
                            e=e+(float(p)-e)*2/(span+1);series.append(e)
                        np.testing.assert_allclose(values[run,col[f"ema{span}_distance_pct"]],
                                100*(c-np.array(series[-len(c):]))/c,rtol=2e-5,atol=2e-5)
                    if full_prior:
                        pivot=(prior[:q,1].max()+prior[:q,2].min()+prior[q-1,3])/3
                        np.testing.assert_allclose(values[run,col["cpr_pivot_distance_pct"]],
                                100*(c-pivot)/c,rtol=2e-5,atol=2e-5)
                for cut in (14,59,179):
                    if cut>=n:continue
                    truncated=a.copy();truncated[cut+1:]=np.nan
                    part=d.full_asset_features(truncated,prior,[],n=n,q=q)
                    d.add_clock_context(part,truncated,day,None,n)
                    pv=d.session_volume_features(truncated,n)
                    np.testing.assert_allclose(packed[:cut+1],np.column_stack((part,pv))[:cut+1],
                                               equal_nan=True,rtol=2e-5,atol=2e-5)
                    checks+=1
            except (AssertionError,ValueError,KeyError) as exc:
                failures.append({"session":day,"error":str(exc)[:240]})
        out[name]={"sampled_dates":chosen,"observed_sample_minutes":observed,"prefix_checks":checks,
                   "finite_feature_counts":dict(zip(FEATURE_NAMES,counts.tolist())),"failures":failures,
                   "state":"failed" if failures else "sample_pass" if chosen else "unsupported",
                   "note":"No full historical feature grid or daily-memory assembly; earlier-session summaries requiring longer history are not evaluated in this sample."}
    return out


def verify_gap_masks(identity,source,rows):
    """Test every observed partial regular session, not only sampled dates.

    Verify raw feature masks, contiguous lag returns, cumulative features,
    and delayed target support against an independent missing-minute oracle.
    This is not a certification of every economic feature or global input.
    """
    failures=[];checked=0;label_checks=0
    columns={key:i for i,key in enumerate(d.ASSET_FIELDS)}
    horizons=(1,5,10,15,30,60,"EOD")
    for row in rows:
        if row["state"]!="partial":continue
        day=row["session"];n=minutes_for(identity,day);raw=source.get(day)
        if raw is None:continue
        checked+=1
        try:
            a=raw.copy();present=np.zeros(MINUTES,bool);present[:n]=valid(a,n)
            a[~present]=np.nan
            prev=d.direction.prior_weekday(day);q=minutes_for(identity,prev);prior=source.get(prev)
            values=d.full_asset_features(a,prior,[],n=n,q=q)
            d.add_clock_context(values,a,day,None,n)
            vw=d.session_volume_features(a,n)
            np.testing.assert_array_equal(values[:,0]>0,present)
            if np.isfinite(values[~present]).any() or np.isfinite(vw[~present]).any():
                raise AssertionError("Finite features on absent or scheduled-closed minutes")
            first=int(np.flatnonzero(~present)[0])
            if np.isfinite(vw[first:]).any():
                raise AssertionError("Session volume proxy crosses missing minute")
            for lag in d.LAGS:
                eligible=np.zeros(MINUTES,bool)
                for m in range(lag,n):eligible[m]=present[m-lag:m+1].all()
                col=columns[f"return_{lag}m_pct"]
                np.testing.assert_array_equal(np.isfinite(values[:,col]),eligible)
            for name in ("today_running_high","today_running_low","today_developing_pivot"):
                if np.isfinite(values[first:,columns[name+"_distance_pct"]]).any():
                    raise AssertionError("Current-session extreme/pivot hides missing prefix")
            mins,_,_,mask,scheduled=d.labels_for_session(a,all_minutes=True,horizons=horizons)
            expected=np.zeros_like(mask)
            for k,horizon in enumerate(horizons):
                for i,m in enumerate(mins):
                    end=MINUTES-1 if horizon=="EOD" else m+1+d.DELAY+horizon
                    expected[i,k]=bool(scheduled[i,k] and end<MINUTES and present[m:end+1].all())
            np.testing.assert_array_equal(mask,expected)
            label_checks+=int(mask.size)
        except (AssertionError,ValueError,KeyError,TypeError) as exc:
            failures.append({"identity":identity,"session":day,"error":str(exc)[:240]})
    return {"checked_partial_sessions":checked,"label_mask_checks":label_checks,"failures":failures,
            "state":"failed" if failures else "pass" if checked else "no_observed_partial_sessions"}


def member_alignment(membership,weights,regular,target,stocks,parts):
    out={};daily={}
    for day in regular:
        active=set(membership.get(day,{}).values());mask=valid(target.get(day))
        expected=np.zeros(MINUTES,int);seen=np.zeros(MINUTES,int)
        for identity in active:
            n=minutes_for(identity,day);expected[:n]+=1;seen[:n]+=valid(stocks.get(identity,{}).get(day),n)
        w=weights.get(day,{})
        verified=bool(active and set(w)==active and np.isfinite(list(w.values())).all() and
                      min(w.values())>=0 and sum(w.values())>0)
        full=mask&(expected>0)&(seen==expected)
        sufficient=mask&(expected>0)&(seen>=.8*expected)&(seen>=3)
        record={"member_count":len(active),"membership_documented":bool(active),"weights_supported":verified,
                "target_observed_slots":int(mask.sum()),"scheduled_member_slots":int(expected.sum()),
                "observed_member_slots":int(seen.sum()),"all_members_synchronized_target_slots":int(full.sum()),
                "at_least_80pct_members_target_slots":int(sufficient.sum()),
                "weighted_all_member_target_slots":int((full&(expected==len(active))).sum()) if verified else 0}
        daily[day]=record
    for name,dates in parts.items():
        rows=[daily[day] for day in dates if day in daily];sums=Counter()
        for row in rows:sums.update(row)
        sums["regular_sessions"]=len(rows)
        den=sums["target_observed_slots"]
        sums["member_coverage_80pct_fraction"]=sums["at_least_80pct_members_target_slots"]/den if den else None
        sums["all_member_coverage_fraction"]=sums["all_members_synchronized_target_slots"]/den if den else None
        out[name]=dict(sums)
    return {"partitions":out,"by_session":daily}


def global_support(start,stop,target,parts,progress):
    try:
        archive=hist.load_global(start,stop,sorted(target),progress)
        out={}
        # Five-minute completed anchors + last observed minute, using exact
        # same available-at loader as V3. Not a full-minute coverage claim.
        for name,dates in parts.items():
            counts=np.zeros(len(archive.names),np.int64);overnight=0;total=0;sessions=0
            for day in dates:
                if day not in target:continue
                ix=np.flatnonzero(valid(target[day]))
                if not len(ix):continue
                sample=np.unique(np.r_[ix[(ix+1)%5==0],ix[-1]])
                block,_,_,known=archive.features(day,sample)
                counts+=np.isfinite(block[sample]).sum(axis=0);total+=len(sample);sessions+=1;overnight+=int(known)
            out[name]={"sampled_completed_anchors":total,"sessions":sessions,"overnight_supported_sessions":overnight,
                       "finite_feature_counts":dict(zip(archive.names,counts.tolist()))}
        return {"state":archive.evidence.get("state"),"partitions":out,
                "receipt_hashes":sorted(archive.receipts),"note":"Sampled archive availability, not historical live receipt proof."}
    except (ValueError,OSError,RuntimeError,KeyError,TypeError) as exc:
        return {"state":"unverified","reason":type(exc).__name__}


def repair_plan(rows,regular,target,indices,*,source_meta=None):
    # Only target/peers and dated BANKNIFTY members. No nonmember, unknown
    # session, corrupt source or option repairs. One exact session per job.
    result=[]
    for row in rows:
        if row["state"] not in ("partial","missing") or not row["expected"] or row["session"] not in regular:continue
        identity=row["identity"];day=row["session"]
        if IDENTITY.fullmatch(identity) and not valid(target.get(day)).all():continue
        evidence=next((key for key in INDICES if valid(indices.get(key,{}).get(day)).all()),None)
        if IDENTITY.fullmatch(identity):evidence=TARGET
        if date.fromisoformat(day).weekday()>=5:evidence=None
        # A valid subset of a source with rejected original receipts is
        # useful for coverage, but do not repair until the rejection is reviewed.
        if (source_meta or {}).get(identity,{}).get("rejected_receipts"):evidence=None
        result.append({"identity":identity,"session":day,"missing_slots":row["scheduled_slots"]-row["observed_slots"],
                       "evidence_identity":evidence,
                       "repair_eligibility":"observed_regular_evidence" if evidence else "calendar_only_review",
                       "missing_ranges_ist_end_exclusive":row["missing_ranges_ist_end_exclusive"]})
    return gap_registry.classify_worklist(sorted(result,key=lambda r:(0 if r["identity"]==TARGET else 1 if IDENTITY.fullmatch(r["identity"]) else 2,
                                     -date.fromisoformat(r["session"]).toordinal(),r["identity"])))


def run_audit(start,stop,calendar,calendar_meta,progress=print,*,include_global=True):
    indices={};meta={}
    for identity in INDICES:
        progress("AUDIT "+identity);indices[identity],meta[identity]=read_index(identity,start,stop)
    target=indices[TARGET];regular,cal=session_evidence(indices,start,stop,calendar)
    parts=partition_days(target);dates=sorted(set(regular)|set(target))
    if not dates:raise ValueError("No supported underlying session evidence")
    # Reuse verified point-in-time mappings, not current constituent list.
    stocks,membership,weights,bank_meta=f.load_membership(dates,start,stop,progress)
    all_rows=[];sources={}
    for identity in INDICES:
        stats,rows=summarize_rows(identity,indices[identity],regular,parts,meta[identity])
        sources[identity]={**meta[identity],**stats,"feature_sample":feature_sample(identity,indices[identity],parts),
                           "discontinuities":anomaly_flags(identity,indices[identity]),
                           "gap_mask_qa":verify_gap_masks(identity,indices[identity],rows)}
        all_rows.extend(rows)
    for identity in equity_ids(membership):
        progress("AUDIT "+identity)
        data,evidence=read_equity(identity,start,stop,stocks.get(identity),bank_meta.get("source_hashes",{}).get(identity))
        # Only dated constituent sessions are expected. Nonmember raw
        # histories are inventoried but never presumed incomplete.
        expected=[day for day in regular if identity in membership.get(day,{}).values()]
        stats,rows=summarize_rows(identity,data,expected,parts,evidence)
        sources[identity]={**evidence,**stats,"documented_member_sessions":len(expected),
                           "feature_sample":feature_sample(identity,data,parts),
                           "discontinuities":anomaly_flags(identity,data),
                           "gap_mask_qa":verify_gap_masks(identity,data,rows)}
        all_rows.extend(rows)
        if expected:stocks[identity]=data
    alignment=member_alignment(membership,weights,regular,target,stocks,parts)
    member_days=sorted(set(regular)&set(membership))
    report={"version":VERSION,"from_inclusive":start.isoformat(),"to_exclusive":stop.isoformat(),
            "calendar":{**calendar_meta,**cal},"partitions":parts,
            "sources":sources,"membership":bank_meta,
            "missing_membership_regular_dates":sorted(set(regular)-set(membership)),
            "missing_weights_member_dates":[day for day in member_days if not alignment["by_session"][day]["weights_supported"]],
            "member_alignment":alignment,"global":global_support(start,stop,target,parts,progress) if include_global else {"state":"not_requested"},
            "repair_plan":repair_plan(all_rows,set(regular),target,indices,source_meta=sources),
            "feature_sample_failures":sum(len(x["failures"]) for s in sources.values() for x in s["feature_sample"].values()),
            "feature_gap_failures":sum(len(s["gap_mask_qa"]["failures"]) for s in sources.values()),
            "feature_gap_sessions_checked":sum(s["gap_mask_qa"]["checked_partial_sessions"] for s in sources.values()),
            "feature_label_mask_checks":sum(s["gap_mask_qa"]["label_mask_checks"] for s in sources.values()),
            "training_ready":False,"options":"excluded_no_option_read_or_download","trade_qualified":False,
            "limitations":["No certified exchange calendar unless supplied and independently reviewed.",
                "No verified point-in-time corporate-action adjustment convention; flagged changes need review.",
                "Feature checks are deterministic sampled EMA/CPR and causal prefix tests, not exhaustive feature coverage.",
                "Only observed/index-supported regular comparison windows; other cash session policy/listing gaps remain review items.",
                "No futures or option inputs, no model fitting or order routing."]}
    return report,all_rows


def write_rows(path,rows):
    from scripts.run_banknifty_candle_forecast import write_atomic
    def write(fh):
        writer=csv.DictWriter(fh,fieldnames=list(rows[0]))
        writer.writeheader()
        for row in rows:writer.writerow({k:json.dumps(v) if isinstance(v,list) else v for k,v in row.items()})
    if rows:write_atomic(path,write)


def saved_v4_evidence(root):
    """Verify already saved research artifacts, without loading torch weights."""
    from scripts import benchmark_market_direction_v4 as v4
    folder=root/"results"/"market_direction_v4_20261127"
    if not folder.is_dir():return {"state":"not_found"}
    try:
        manifest=v4.load_json(folder/"manifest.json")
        report=v4.verified_frozen(folder,v4.digest(manifest))
        if report is None:return {"state":"freeze_manifest_missing"}
        seeds=[]
        for seed in report["seeds"]:
            name=seed["predictions"]
            if Path(name).name!=name or v4.file_digest(folder/name)!=seed["predictions_sha256"]:
                raise ValueError("Changed V4 seed probability artifact")
            train=seed["training"]
            seeds.append({k:train[k] for k in ("seed","parameters","selected_epoch","peak_cuda_allocated_bytes")})
        return {"state":"verified_frozen_artifacts","manifest_sha256":v4.digest(manifest),
                "seeds":seeds,"selected":report["selected"],
                "calibrated_sign_brier":report["evaluation"]["macro_sign_brier"],
                "raw_sign_brier":report["evaluation_raw"]["macro_sign_brier"],
                "trade_qualified":False}
    except (ValueError,OSError,TypeError,KeyError) as exc:
        return {"state":"unverified","reason":str(exc)[:200]}


def print_summary(report,path):
    summary={"state":report.get("state"),"regular_expected_sessions":len(report["calendar"]["regular_expected_dates"]),
             "unclassified_weekdays":len(report["calendar"]["unclassified_weekdays"]),
             "sources":len(report["sources"]),"target":report["sources"][TARGET]["partitions"],
             "missing_membership_dates":len(report["missing_membership_regular_dates"]),
             "missing_weights_dates":len(report["missing_weights_member_dates"]),
             "member_alignment":report["member_alignment"]["partitions"],
             "feature_sample_failures":report["feature_sample_failures"],"repair_candidates":len(report["repair_plan"]),
             "feature_gap_failures":report.get("feature_gap_failures"),"feature_gap_sessions_checked":report.get("feature_gap_sessions_checked"),
             "feature_label_mask_checks":report.get("feature_label_mask_checks"),
             "membership_bridge":report["membership"].get("membership_fallback",{}).get("reviewed_bridge",{}).get("state"),
             "research_weight_archive":report["membership"].get("research_weight_archive",{}).get("state"),
             "gap_classifications":dict(Counter(r.get("gap_review",{}).get("classification","not_classified") for r in report["repair_plan"])),
             "reviewed_persistent_gap_sessions":sum(r.get("gap_review",{}).get("automatic_dhan_retry_suppressed",False) for r in report["repair_plan"]),
             "global":report["global"]["state"],"saved_v4":report.get("saved_v4"),"training_ready":False}
    print("UNDERLYING AUDIT "+json.dumps(summary,sort_keys=True),flush=True)
    print("REPORT "+str(path),flush=True)


def repair_eligibility(report,attempts,now):
    """Explain every worklist row without provider IO or reading candles.

    Keep existing shared cooldowns, source-evidence requirements and retention
    bounds. A report is a historical snapshot, not authorization to execute.
    """
    from workstation_api import data_maintenance as dm
    cutoff=now.astimezone(h.IST).date()-timedelta(days=365*5)
    today=now.astimezone(h.IST).date()
    counts=Counter();by_identity={};eligible=[];examples={}
    for item in report["repair_plan"]:
        identity=item["identity"];day=date.fromisoformat(item["session"])
        key=identity+"|"+item["session"]
        rejected=report["sources"].get(identity,{}).get("rejected_receipts",{})
        if day<cutoff:reason="outside_current_retention"
        elif day>=today or day.weekday()>=5:reason="not_completed_regular_weekday"
        elif not item.get("evidence_identity"):
            reason="rejected_source_receipts_review" if rejected else "missing_regular_session_evidence"
        elif gap_registry.suppress_ranges(identity,item["session"],item.get("missing_ranges_ist_end_exclusive",[])):
            reason="reviewed_persistent_provider_gap"
        elif not dm._attempt_allowed(attempts,key,now):reason="shared_repair_cooldown"
        else:
            reason="eligible";eligible.append(item)
        counts[reason]+=1
        by_identity.setdefault(identity,Counter())[reason]+=1
        example=examples.setdefault(reason,[])
        if len(example)<6:
            row={"identity":identity,"session":item["session"],"missing_slots":item["missing_slots"]}
            if reason=="shared_repair_cooldown":
                row["last_attempt_utc"]=attempts.get(key)
                row["next_eligible_utc"]=(datetime.fromisoformat(attempts[key])+dm.REPAIR_COOLDOWN).isoformat()
            if reason=="rejected_source_receipts_review":
                row["rejected_receipts"]=len(rejected)
            example.append(row)
    return eligible,{"checked_at_utc":now.isoformat(),"current_retention_start":cutoff.isoformat(),
                    "offhours":dm.safe_window(now),"counts":dict(counts),
                    "by_identity":{k:dict(v) for k,v in sorted(by_identity.items())},
                    "examples":examples,
                    "note":"Eligibility from the saved plan and current shared cooldown; the backend still rechecks original session evidence, provider state and exact identity before requesting data."}


def inspect_report(report,attempts,now):
    """Read-only compact diagnosis of an already generated underlying audit."""
    if report.get("version")!=VERSION or "repair_plan" not in report:
        raise ValueError("Choose a completed underlying audit JSON")
    _,eligibility=repair_eligibility(report,attempts,now)
    banks=report["membership"]
    fallback=banks.get("membership_fallback",{})
    missing=report["missing_membership_regular_dates"]
    alignment={}
    for name,values in report["member_alignment"]["partitions"].items():
        days=values["regular_sessions"];documented=values.get("membership_documented",0)
        slots=values.get("scheduled_member_slots",0)
        alignment[name]={"regular_sessions":days,"membership_documented_sessions":documented,
             "membership_missing_sessions":days-documented,
             "member_minute_coverage_given_documented_membership":values.get("observed_member_slots",0)/slots if slots else None,
             "synchronized_target_minute_fraction":values.get("all_member_coverage_fraction"),
             "weights_supported_sessions":values.get("weights_supported",0)}
    repair_attempts=report.get("repair_attempts")
    return {"state":report.get("state"),"scope":[report["from_inclusive"],report["to_exclusive"]],
            "historical_repair_eligible_at_run":report.get("repair_plan_eligible_now"),
            "recorded_repair_attempts":len(repair_attempts) if repair_attempts is not None else None,
            "recorded_submitted_jobs":sum(bool(x.get("job_id")) for x in repair_attempts) if repair_attempts is not None else None,
            "recorded_attempt_states":dict(Counter(x.get("state","unknown") for x in repair_attempts or [])),
            "recorded_attempt_details":[{k:x[k] for k in ("identity","session","state","job_id","reason","result") if k in x}
                                        for x in (repair_attempts or [])[:30]],
            "repair_eligibility_now":eligibility,"missing_membership_dates":missing,
            "membership_archive":fallback.get("local_archive",{}),
            "reviewed_membership_bridge":fallback.get("reviewed_bridge",{}),
            "research_weight_archive":banks.get("research_weight_archive",{}),
            "weight_source_counts":dict(Counter(banks.get("weight_sources",{}).values())),
            "feature_gap_failures":report.get("feature_gap_failures"),
            "membership_source_counts":dict(Counter(fallback.get("source_by_date",{}).values())),
            "membership_conflicts":banks.get("conflicting_membership_dates",[]),
            "membership_source_failures":fallback.get("official_receipt_failures",{}),
            "missing_weight_dates_count":len(report["missing_weights_member_dates"]),
            "weight_supported_dates":banks.get("weighted_days"),
            "constituent_alignment":alignment,
            "source_failures":{k:{"state":v["state"],"rejected_receipts":v.get("rejected_receipts",{})}
                for k,v in report["sources"].items() if v["state"]=="unverified" or v.get("rejected_receipts")},
            "unclassified_weekdays":len(report["calendar"]["unclassified_weekdays"]),
            "training_ready":False,"options":"excluded"}


def repair(report,limit,root,flush,*,scope="all"):
    from scripts import prepare_banknifty_data as prep
    # Classify first. Do not even contact the workstation or credentials
    # endpoint when there are zero eligible candidates.
    from workstation_api import data_maintenance as dm
    attempts=[]
    report["repair_attempts"]=attempts
    eligible,diagnosis=repair_eligibility(report,dm._state().get("repairs",{}),datetime.now(timezone.utc))
    report["repair_plan_eligible_now"]=len(eligible)
    if scope=="banks":eligible=[r for r in eligible if r["identity"]==TARGET or IDENTITY.fullmatch(r["identity"])]
    elif scope!="all":raise ValueError("Invalid repair scope")
    report["repair_scope"]=scope
    report["repair_scope_eligible_now"]=len(eligible)
    report["repair_eligibility"]=diagnosis
    flush()
    print("REPAIR ELIGIBILITY "+json.dumps(diagnosis,sort_keys=True),flush=True)
    if not eligible:return attempts
    prep.require_offhours()
    health=prep.api("/api/health")
    if not health.get("ok") or health.get("mode")!="local" or health.get("read_only_market_data") is not True or health.get("broker_orders_enabled") is not False:
        raise prep.Pause("Expected local read-only workstation")
    # Pulling code does not reload a running backend.
    routes=prep.api("/api/openapi.json").get("paths",{})
    if "post" not in routes.get("/api/dhan/underlying-session-repair",{}):
        raise prep.Pause("Running backend lacks the underlying repair endpoint. Restart the updated workstation with bash run.sh, then retry the saved plan.")
    status=prep.api("/api/dhan/credentials/check")
    if not status.get("ok"):raise prep.Pause("Renew Dhan credentials locally first")
    for number,item in enumerate(eligible[:limit],1):
        prep.require_offhours()
        record={**item};attempts.append(record);flush()
        print(f"UNDERLYING REPAIR {number}/{min(len(eligible),limit)} {item['identity']} {item['session']}",flush=True)
        try:
            outcome=prep.job("/api/dhan/underlying-session-repair",
                     {"identity":item["identity"],"session":item["session"],"evidence_identity":item["evidence_identity"],"confirm_readonly":True},
                     record,flush,parallel_live=False)
            if outcome.get("status") in ("paused","failed","provider_error"):
                raise prep.Pause("Underlying repair stopped; inspect the saved job before retrying")
        except prep.Failed as exc:
            record.update(state="failed_review_required",reason=str(exc));flush()
            print("REPAIR FAILED "+str(exc),flush=True)
            break
        except prep.Pause as exc:
            record.update(state="paused_review_required",reason=str(exc));flush()
            raise
    return attempts


def read_saved_report(path):
    if path.is_symlink() or not path.is_file() or path.stat().st_size>64*1024*1024:
        raise ValueError("Choose an existing bounded underlying audit JSON")
    report=json.loads(path.read_text(encoding="utf-8"))
    if report.get("version")!=VERSION or "repair_plan" not in report:
        raise ValueError("Choose a completed underlying audit JSON")
    return report


def repair_saved_report(source,root,limit,scope):
    """Replay a reviewed saved worklist, preserving the original audit.

    Backend verifies each session against current original receipts.
    Other data and model acceptance are not refreshed.
    """
    original=read_saved_report(source)
    if original.get("feature_sample_failures")!=0 or original.get("feature_gap_failures",0)!=0:
        raise ValueError("Source report must have zero sampled feature failures")
    pending=[x for x in original.get("repair_attempts",[]) if x.get("job_id") and
             x.get("state") not in ("job_complete","failed_review_required")]
    if pending:raise ValueError("Previous submitted jobs require review in Jobs before retrying")
    path=root/"results"/("banknifty_underlying_repair_"+uuid.uuid4().hex+".json")
    record={**original,"source_report":source.name,
            "source_report_sha256":sha256(source.read_bytes()).hexdigest(),
            "previous_repair_attempts":original.get("repair_attempts",[]),
            "state":"saved_plan_repair_running"}
    flush=lambda:save(path,record)
    flush()
    try:
        attempts=repair(record,limit,root,flush,scope=scope)
        failed=any(x.get("state")=="failed_review_required" for x in attempts)
        record["state"]="saved_plan_repair_failed_review_required" if failed else (
            "saved_plan_repair_finished_reaudit_required" if any(x.get("job_id") for x in attempts)
            else "saved_plan_no_jobs_submitted")
        print("REPAIR SUMMARY "+json.dumps({
            "state":record["state"],"scope":scope,
            "eligible":record.get("repair_scope_eligible_now"),
            "attempts":len(attempts),"submitted_jobs":sum(bool(x.get("job_id")) for x in attempts),
            "results":[{k:x[k] for k in ("identity","session","state","reason","result") if k in x} for x in attempts],
            "training_ready":False},sort_keys=True),flush=True)
        return 2 if failed else 0
    except (ValueError,OSError,RuntimeError,KeyError,TypeError) as exc:
        record.update(state="saved_plan_repair_paused",blocker=str(exc)[:200])
        print("REPAIR BLOCKED "+str(exc)[:200],flush=True);return 2
    finally:
        flush();print("REPORT "+str(path),flush=True)


def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--shared-root",type=Path,default=service.ROOT)
    ap.add_argument("--inspect-report",type=Path,help="Diagnose an existing JSON; no candle scan or provider calls")
    ap.add_argument("--repair-from-report",type=Path,help="Run a reviewed saved repair plan without rescanning all candles")
    ap.add_argument("--repair-scope",choices=("banks","all"),default="banks",help="Prioritize spot and bank constituents; peers only with explicit all")
    ap.add_argument("--from-date");ap.add_argument("--to-date")
    ap.add_argument("--years",type=int,choices=(1,2,3,4,5),default=5)
    ap.add_argument("--calendar-csv",type=Path);ap.add_argument("--calendar-source")
    ap.add_argument("--skip-global",action="store_true")
    ap.add_argument("--repair",action="store_true");ap.add_argument("--confirm-reviewed",action="store_true")
    ap.add_argument("--max-repair-sessions",type=int,default=12)
    args=ap.parse_args()
    if (args.repair or args.repair_from_report) and not args.confirm_reviewed:ap.error("Repair requires --confirm-reviewed")
    if args.repair_from_report and (args.repair or args.inspect_report or args.calendar_csv or args.from_date or args.to_date):
        ap.error("--repair-from-report is a separate operation using the saved date scope")
    if not 1<=args.max_repair_sessions<=30:ap.error("Repair limit is 1–30 exact session jobs")
    root=args.shared_root.resolve();service.DATA=root/"data"
    if not service.DATA.is_dir():ap.error("Original shared data directory unavailable")
    if args.repair_from_report is not None:
        try:return repair_saved_report(args.repair_from_report,root,args.max_repair_sessions,args.repair_scope)
        except (ValueError,OSError,TypeError,KeyError) as exc:
            print("REPAIR BLOCKED "+str(exc)[:200],flush=True);return 2
    if args.inspect_report is not None:
        if args.repair or args.calendar_csv or args.from_date or args.to_date:
            ap.error("--inspect-report is a separate read-only operation")
        from workstation_api import data_maintenance as dm
        try:
            path=args.inspect_report
            report=read_saved_report(path)
            result=inspect_report(report,dm._state().get("repairs",{}),datetime.now(timezone.utc))
            print(json.dumps(result,indent=2,sort_keys=True),flush=True);return 0
        except (ValueError,OSError,TypeError,KeyError) as exc:
            print("REPORT INSPECTION BLOCKED "+str(exc)[:200],flush=True);return 2
    today=datetime.now(h.IST).date();stop=date.fromisoformat(args.to_date) if args.to_date else today
    start=date.fromisoformat(args.from_date) if args.from_date else stop-timedelta(days=365*args.years)
    if not 0<(stop-start).days<=hist.MAX_HISTORY_DAYS or stop>today:ap.error("Use completed bounded date range")
    if args.calendar_csv and not args.confirm_reviewed:ap.error("Reviewed calendar requires --confirm-reviewed")
    calendar,meta=reviewed_calendar(args.calendar_csv,start,stop,args.calendar_source)
    path=root/"results"/("banknifty_underlying_audit_"+uuid.uuid4().hex+".json")
    progress=lambda s:print(s,flush=True);started=time.monotonic()
    report={"version":VERSION,"state":"running","from_inclusive":str(start),"to_exclusive":str(stop)}
    try:
        report,rows=run_audit(start,stop,calendar,meta,progress,include_global=not args.skip_global)
        report["state"]="audit_complete_review_gaps"
        report["saved_v4"]=saved_v4_evidence(root)
        report["peak_process_rss_kib_linux"]=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        report["elapsed_seconds"]=time.monotonic()-started
        csv_path=path.with_name(path.stem+"_sessions.csv");write_rows(csv_path,rows)
        report["session_csv"]=csv_path.name;save(path,report);print_summary(report,path)
        if args.repair:
            if report["feature_sample_failures"] or report["feature_gap_failures"]:raise ValueError("Fix causal feature QA failures before automated repairs")
            attempts=repair(report,args.max_repair_sessions,root,lambda:save(path,report),scope=args.repair_scope)
            if not any(row.get("job_id") for row in attempts):
                report["state"]="repair_not_submitted_review_eligibility"
                save(path,report)
                print("No repair jobs submitted; original audit retained without repeating full scan.",flush=True)
                print_summary(report,path);return 2 if any(row.get("state")=="failed_review_required" for row in attempts) else 0
            # Re-read original receipts, never count a provider job as proof
            # of complete data. Preserve pre-repair JSON separately.
            report["repair_attempts"]=attempts;report["state"]="repair_attempted_reaudit_required";save(path,report)
            post,postrows=run_audit(start,stop,calendar,meta,progress,include_global=not args.skip_global)
            after=path.with_name(path.stem+"_after_repair.json")
            aftercsv=after.with_name(after.stem+"_sessions.csv");write_rows(aftercsv,postrows)
            post.update(state="post_repair_audit_complete_review_gaps",before_report=path.name,saved_v4=report["saved_v4"],
                        repair_attempts=attempts,repair_plan_eligible_now=report["repair_plan_eligible_now"],
                        repair_eligibility_before=report["repair_eligibility"],session_csv=aftercsv.name,
                        peak_process_rss_kib_linux=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
                        elapsed_seconds=time.monotonic()-started)
            save(after,post);print_summary(post,after)
        return 0
    except (ValueError,OSError,RuntimeError,KeyError,TypeError) as exc:
        report.update(state="paused_or_unverified",blocker=str(exc)[:200]);save(path,report)
        print("AUDIT BLOCKED "+str(exc)[:200],flush=True);print("REPORT "+str(path),flush=True);return 2


if __name__=="__main__":raise SystemExit(main())
