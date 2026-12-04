"""Supplement stale pinned membership and maintain recent daily prices.

Only observed full regular index sessions with dated, resolved membership
are eligible. The selected repair batches are not historical-index
certificates. Never extend the original pinned archive's coverage field.
One serialized maintenance writer; no official exchange report claims.
"""
from collections import defaultdict
from datetime import date,datetime,time,timedelta
from . import (data_maintenance as dm, banknifty_forecast_features as features,
               dhan_workspace as dw, dhan_checkpoint as checkpoint,
               historical_alpha as ha, intraday_parquet as pq,
               market_patterns as mp, nse_session_policy as policy,
               shared_market_data as shared, job_safety)

DAILY_LOOKBACK=45
MAX_ATTEMPTS=24
DAILY_PUBLICATION_HOUR=2  # Conservative local policy, not a Dhan SLA.


def session_plan(index_days,membership,start,stop,pinned_stop,daily_start):
    minute=defaultdict(list);daily=defaultdict(list);unknown=[]
    regular=sorted(d for d,bars in index_days.items()
                   if start.isoformat()<=d<stop.isoformat() and len(bars)==mp.MINUTES
                   and date.fromisoformat(d).weekday()<5)
    for day in regular:
        if day<pinned_stop.isoformat() and day<daily_start.isoformat():continue
        active=membership.get(day)
        if not active:
            unknown.append(day);continue
        for identity in set(active.values()):
            if day>=pinned_stop.isoformat():minute[identity].append(day)
            if day>=daily_start.isoformat():daily[identity].append(day)
    return dict(minute),dict(daily),unknown


def minute_evidence(identity,days,budget):
    path,sidecar=pq._raw(identity)
    if not path.exists() and not sidecar.exists() and not path.is_symlink() and not sidecar.is_symlink():
        return {}
    receipt=checkpoint._read_receipt(sidecar,identity=identity,interval=1)
    return ha._read_file(path,receipt["sha256"],date.fromisoformat(days[0]),
                         date.fromisoformat(days[-1])+timedelta(days=1),budget,receipt["rows"])


def daily_evidence(row,days):
    path=dw._history_file(row,None);sidecar=path.with_suffix(".json")
    if not path.exists() and not sidecar.exists() and not path.is_symlink() and not sidecar.is_symlink():
        return set()
    checkpoint._read_receipt(sidecar,identity=row["id"],interval=None)
    try:
        bars,_=dw._batch_daily_ohlcv(row,None,date.fromisoformat(days[0]),
                                    date.fromisoformat(days[-1])+timedelta(days=1))
    except ValueError as exc:
        if str(exc).startswith("No cached candles inside batch dates:"):return set()
        raise
    if not (bars["bars"]==1).all():raise ValueError("Duplicate daily observations")
    return {d.date().isoformat() for d in bars.index}


def daily_publication_due(day,now):
    # A same-day daily request has a future exclusive end date, and the
    # finalized EOD series may not be published until around midnight.
    # Intraday candle recovery is completely independent of this guard.
    earliest=datetime.combine(date.fromisoformat(day)+timedelta(days=1),
                              time(DAILY_PUBLICATION_HOUR),tzinfo=dm.IST)
    return now>=earliest


def daily_attempt_allowed(state,identity,day,now):
    if not daily_publication_due(day,now):
        return False
    key="daily:"+identity+"|"+day
    attempts=state.get("repairs",{})
    if dm._attempt_allowed(attempts,key,now):
        return True
    # One migration opportunity for an old same-session attempt which
    # consumed a seven-day retry marker before finalized data was available.
    # Once actually attempted again, the marker moves forward normally.
    try:
        prior=datetime.fromisoformat(attempts[key]).astimezone(dm.IST)
        return prior.date()==date.fromisoformat(day)
    except (KeyError,ValueError,TypeError):
        return False


def attempt(identity,day,interval,state,progress,should_stop):
    # Exact selected window: no requests for undocumented dates. The
    # explicit repair bypasses a previously checked but incomplete window.
    stop=(date.fromisoformat(day)+timedelta(days=1)).isoformat()
    key=("daily:" if interval is None else "")+identity+"|"+day
    if should_stop():return {"status":"paused"},False
    if interval is None and not daily_attempt_allowed(state,identity,day,dm._now()):
        return {"status":"deferred_daily_publication_or_cooldown"},False
    batch=dw.create_batch("selected",[identity],[],day,stop,interval,False,False,False)
    raw=dw._load_batch(batch["id"]);raw["maintenance_owned"]=True;dw._save_batch(raw)
    marked=[]
    def on_request(*_):
        now=dm._now()
        allowed=(daily_attempt_allowed(state,identity,day,now) if interval is None else
                 dm._attempt_allowed(state.get("repairs",{}),key,now))
        if not allowed:
            raise InterruptedError("Shared repair cooldown")
        dm._mark(state,key,dm._now());marked.append(True)
    result=dw.run_batch(batch["id"],cancel_event=dm._Stop(should_stop,progress),
                        repair_dates_by_identity={identity:[day]},on_request=on_request)
    return result,bool(marked)


def run(cfg,state,now,stop,pinned_end,*,progress,should_stop):
    start=max(dm._local(now).date()-timedelta(days=cfg["constituent_days"]),stop-timedelta(days=ha.MAX_DAYS))
    if start>=stop:return {"state":"checked","repair_dates_attempted":0}
    pinned_stop=min(stop,max(start,date.fromisoformat(pinned_end))) if pinned_end else start
    daily_start=max(start,stop-timedelta(days=DAILY_LOOKBACK))
    offhours=dm.safe_window(now)
    # Daily acquisition is deliberately off-hours; minute repair can use
    # the existing limited live-priority lane.
    scan_start=min(pinned_stop,daily_start) if offhours else pinned_stop
    if scan_start>=stop:return {"state":"deferred_market_priority","repair_dates_attempted":0}
    index=mp._history("INDEX:BANKNIFTY",dm._local(now).date())["days"]
    dates=sorted(d for d,b in index.items() if scan_start.isoformat()<=d<stop.isoformat()
                 and len(b)==mp.MINUTES and date.fromisoformat(d).weekday()<5)
    if not dates:
        return {"state":"partial","reason":"No observed complete regular index sessions in supplemental scope",
                "repair_dates_attempted":0}
    membership,_,_,conflicts,receipt=features.resolve_membership(dates,scan_start,stop)
    minute,daily,unknown=session_plan(index,membership,scan_start,stop,pinned_stop,daily_start if offhours else stop)
    ids=set(minute)|set(daily)
    if len(ids)>ha.MAX_INSTRUMENTS:raise ValueError("Supplemental universe exceeds bound")
    catalog={r["id"]:r for r in dw.catalog() if r.get("regular_eq") and r.get("trading_symbol_verified") and r.get("exchange_segment")=="NSE_EQ"}
    budget=[ha.MAX_TOTAL];post_budget=[ha.MAX_TOTAL]
    report={"state":"checked","membership_sources":receipt["source_by_date"],
            "missing_membership_dates":unknown,"conflicting_membership_dates":conflicts,
            "minute_expected_sessions":sum(map(len,minute.values())),
            "daily_expected_sessions":sum(map(len,daily.values())),
            "repair_dates_attempted":0,"retryable_member_session_gaps":0,
            "minute_missing_before":0,"daily_missing_before":0,"recovered_daily":0,"recovered_minute":0,
            "unverified_sources":{},"repaired_sessions":[],"provider_rate_limited":False,
            "daily_deferred_market_priority":not offhours,
            "daily_deferred_publication_sessions":0,
            "daily_publication_not_before_ist":"02:00 following calendar day",
            "official_exchange_close_verified":False}
    remaining=MAX_ATTEMPTS if offhours else dm.LIVE_EQUITY_REPAIRS
    for interval,scope in ((1,minute),(None,daily)):
        for identity,days in sorted(scope.items()):
            if should_stop():
                report["state"]="paused";return report
            row=catalog.get(identity)
            if row is None or identity not in policy.BANK_CAS_IDENTITIES:
                report["unverified_sources"][str(interval)+":"+identity]="Unsupported reviewed bank identity"
                continue
            try:
                if interval is None:
                    seen=daily_evidence(row,days);missing=[d for d in days if d not in seen]
                    report["daily_deferred_publication_sessions"]+=sum(not daily_publication_due(d,now) for d in missing)
                    eligible=[d for d in missing if daily_attempt_allowed(state,identity,d,now)]
                else:
                    bars=minute_evidence(identity,days,budget)
                    evidence,eligible=dm._bank_minute_evidence(days,bars,identity,state,now,symbol=row["symbol"])
                    missing=evidence["missing_or_partial_sessions"]
                count=len(missing) if isinstance(missing,list) else missing
                report["daily_missing_before" if interval is None else "minute_missing_before"]+=count
                limit=min(remaining,dm.MAX_EQUITY_REPAIRS if offhours else dm.LIVE_EQUITY_REPAIRS)
                report["retryable_member_session_gaps"]+=max(0,len(eligible)-limit)
                completed=[]
                for day in eligible[:limit]:
                    remaining-=1
                    result,marked=attempt(identity,day,interval,state,progress,should_stop)
                    if marked:report["repair_dates_attempted"]+=1
                    if result.get("status")!="completed" or result.get("errors"):
                        report["state"]="partial"
                        report["provider_rate_limited"]=any(dm._rate_limit_message(x.get("code")) or dm._rate_limit_message(x.get("summary")) for x in result.get("failure_examples",[]))
                        if report["provider_rate_limited"] or should_stop():return report
                        continue
                    completed.append(day)
                # Reverify once per security, not once per repaired date.
                # A completed batch alone is not completeness evidence.
                if completed:
                    if interval is None:after=daily_evidence(row,completed)
                    else:after=minute_evidence(identity,completed,post_budget)
                for day in completed:
                    if interval is None:recovered=day in after
                    else:
                        expected=policy.cash_bank_minutes(day,identity,row["symbol"])
                        recovered=len(set(after.get(day,{})) & set(range(expected)))==expected
                    if recovered:
                        report["recovered_daily" if interval is None else "recovered_minute"]+=1
                        report["repaired_sessions"].append({"identity":identity,"session":day,"interval":interval})
                        if interval is None:
                            try:shared.ingest_cached(row,None,date.fromisoformat(day),date.fromisoformat(day)+timedelta(days=1))
                            except (OSError,ValueError) as exc:
                                report["unverified_sources"]["library:"+identity+"|"+day]=job_safety.scrub(exc)[:160]
            except (OSError,ValueError,TypeError,KeyError,RuntimeError) as exc:
                report["unverified_sources"][str(interval)+":"+identity]=job_safety.scrub(exc)[:160]
    if (report["minute_missing_before"]>report["recovered_minute"] or report["daily_missing_before"]>report["recovered_daily"] or unknown or report["unverified_sources"]):
        report["state"]="partial"
    return report
