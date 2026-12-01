"""Prioritized, bounded same-session candle recovery (read-only history).

The launch target is completed regular-session minutes at launch, not a
claim that a weekday is an exchange session. Reuse original receipt writers
and the serialized maintenance job lane. Never reconstruct missed ticks,
option books, or unknown membership.
"""
from datetime import date, datetime, timedelta, timezone
import logging
from threading import Lock

from . import (data_maintenance as dm, cockpit_sources, market_patterns as mp,
               dhan_workspace as dw, banknifty_constituents as members,
               dhan_auth, recorder_storage, nse_session_policy as policy)
from index_research import dhan_history_budget as history_budget

LOG=logging.getLogger("quantlab.session_catchup")
MAX_BANKS_PER_PASS=4
MAX_ATTEMPTS=3
RETRY=timedelta(minutes=5)
NAME="current_session"
RUN_LOCK=Lock()


def target(now):
    local=now.astimezone(dm.IST)
    # One full minute of settlement margin, matching the index receipt rule.
    elapsed=local.hour*60+local.minute-555-1
    if local.weekday()>=5 or elapsed<=0 or dm.safe_window(now):
        return None
    cutoff=local.replace(second=0,microsecond=0)-timedelta(minutes=1)
    return {"session_ist":local.date().isoformat(),"cutoff_utc":cutoff.astimezone(timezone.utc).isoformat(),
            "index_expected":min(mp.MINUTES,elapsed)}


def status():
    try:
        with dm.LOCK:
            return dm._read(NAME,{})
    except (OSError,ValueError,TypeError):
        return {"state":"checkpoint_unavailable"}


def _save(report):
    with dm.LOCK:
        dm._write(NAME,report)


def begin(cfg,now):
    if not RUN_LOCK.acquire(blocking=False):
        return False
    try:
        return _begin(cfg,now)
    finally:
        RUN_LOCK.release()


def _begin(cfg,now):
    wanted=target(now)
    if not cfg["enabled"] or not cfg["index"] or wanted is None:
        return False
    scope={k:cfg[k] for k in ("index","constituents","bank_panel")}
    with dm.LOCK:
        old=status()
        if (old.get("session_ist")==wanted["session_ist"] and old.get("scope")==scope
                and old.get("cutoff_utc","")>=wanted["cutoff_utc"]):
            if old.get("state")=="running":
                old.update(state="pending",next_due_utc=now.isoformat())
                _save(old)
            return True
        report={**wanted,"scope":scope,"state":"pending","sources":{},
                "attempts":{},"next_due_utc":now.isoformat(),"reason":"launch_catchup",
                "note":"Original completed minute candles only; no missed ticks, depth, or active option history."}
        if (old.get("reason")=="provider_rate_limit" and old.get("next_due_utc","")>now.isoformat()):
            report.update(reason="provider_rate_limit",next_due_utc=old["next_due_utc"])
        _save(report)
    return True


def due(cfg,now):
    if not cfg["enabled"] or not cfg["index"] or target(now) is None:
        return False
    report=status()
    scope={k:cfg[k] for k in ("index","constituents","bank_panel")}
    if report.get("session_ist")!=now.astimezone(dm.IST).date().isoformat() or report.get("scope")!=scope:
        return False
    if report.get("state") not in ("pending","partial","paused","blocked"):
        return False
    try:
        if report.get("next_due_utc") and datetime.fromisoformat(report["next_due_utc"])>now:
            return False
        # Existing persistent historical cooldown applies across both lanes.
        with dm.LOCK:
            when,reason=dm._effective_schedule(dm._state())
        if reason=="provider_rate_limit" and when and datetime.fromisoformat(when)>now:
            return False
        return not history_budget.BUDGET.remaining_cooldown()
    except (ValueError,TypeError,OSError):
        return False


def _index_slots(identity,day,expected):
    """Read only date-overlapping original receipts, never the 365-day baseline."""
    seen=set()
    candidates=[]
    for path,_,meta in cockpit_sources._candidates(identity):
        try:
            if date.fromisoformat(meta["from_inclusive"])<=day<date.fromisoformat(meta["to_exclusive"]):
                candidates.append((path,meta))
        except (KeyError,ValueError,TypeError):
            continue
    size=0
    for path,meta in sorted(candidates,key=lambda x:str(x[1].get("retrieved_utc","")),reverse=True)[:512]:
        if len(seen)>=expected:break
        try:
            size+=path.stat().st_size
            if size>300*1024*1024:break
            bars=mp._receipt(path,meta).get(day.isoformat(),{})
            seen.update(k for k in bars if 0<=k<expected)
        except (OSError,ValueError,KeyError,TypeError):
            continue
    return len(seen)


def _bank_rows(cfg,day,now):
    catalog=dw.catalog()
    by_id={r["id"]:r for r in catalog if r.get("exchange_segment")=="NSE_EQ"
           and r.get("regular_eq") and r.get("trading_symbol_verified")}
    rows={}
    unresolved=[]
    if cfg["constituents"]:
        # Same-day membership is captured and dated at actual retrieval;
        # never assign today's list to a past trading date.
        try:
            info=members.membership(day,catalog,as_of=now)
            if info.get("covered_through","")<day.isoformat():
                raise ValueError("Dated membership does not cover today")
        except (OSError,ValueError,TypeError,KeyError):
            members.maybe_refresh_current_membership(maintenance=True,allow_intraday=True)
            info=members.membership(day,catalog,as_of=dm._now())
        if info.get("covered_through","")<day.isoformat():
            raise ValueError("Dated membership does not cover today")
        for symbol in info["symbols"]:
            identity=info["resolved"].get(symbol)
            if identity not in by_id:unresolved.append(symbol)
            else:rows[identity]=by_id[identity]
    if cfg["bank_panel"]:
        from .cpr_context_features import PANEL_SYMBOLS
        for row in dw._choose("watchlist",[],list(PANEL_SYMBOLS)):
            if row["id"] in by_id:rows[row["id"]]=by_id[row["id"]]
        unresolved.extend(s for s in PANEL_SYMBOLS if not any(r["symbol"]==s for r in rows.values()))
    return rows,sorted(set(unresolved))


def run(*,progress=None,now=None):
    with RUN_LOCK:
        return _run(progress=progress,now=now)


def _run(*,progress=None,now=None):
    now=now or dm._now()
    cfg=dm.config()
    report=status()
    if not due(cfg,now):
        return {**report,"state":"not_due"}
    day=date.fromisoformat(report["session_ist"])
    start,stop=day.isoformat(),(day+timedelta(days=1)).isoformat()
    cutoff=report["cutoff_utc"];expected=report["index_expected"]
    report.update(state="running",reason="checking_completed_minutes",started_utc=now.isoformat())
    _save(report)
    sources=report["sources"]
    attempts=report["attempts"]
    reason=None
    expected_ids=set(dm.INDEX_IDENTITIES)
    def guard():
        if dm.STOP.is_set() or dm.config()!=cfg:return "disabled_or_reconfigured"
        if dm._local(dm._now()).date()!=day:return "session_changed"
        if not recorder_storage.allow("market_maintenance"):return "storage_reserve"
        if history_budget.BUDGET.remaining_cooldown():return "provider_rate_limit"
        return dm.live_pressure(dm._now())
    def complete(identity):
        return sources.get(identity,{}).get("state")=="checked"
    def eligible(identity):
        return attempts.get(identity,0)<MAX_ATTEMPTS and not complete(identity)
    def record(identity,observed,count,requested):
        sources[identity]={"state":"checked" if observed==count else "partial",
                           "observed":observed,"expected":count,"missing":count-observed,
                           "requested":requested}
        _save(report)
    def fail(identity,exc):
        # No provider message/credential text in this compact public report.
        sources[identity]={"state":"blocked","reason":"source_unavailable"}
        return "provider_rate_limit" if dm._rate_limit_message(exc) else None
    try:
        reason=guard()
        if reason:return report
        if progress:progress(2,"Prioritizing today's completed one-minute candles")
        profile=dhan_auth.check_profile()
        if not profile.get("ok"):
            reason="provider_rate_limit" if profile.get("code")=="profile_rate_limited" else "dhan_connection_unverified"
            if reason=="provider_rate_limit":
                report["provider_retry_after_seconds"]=profile.get("provider_retry_after_seconds") or 0
            return report
        # Index evidence first; a weekday alone is not proof of a session.
        with mp.HISTORY_WRITE_LOCK:
            for identity in dm.INDEX_IDENTITIES:
                reason=guard()
                if reason:return report
                if not eligible(identity):continue
                observed=_index_slots(identity,day,expected)
                requested=False
                if observed<expected:
                    attempts[identity]=attempts.get(identity,0)+1
                    _save(report)
                    try:
                        cockpit_sources.download_spot(identity,start,stop,completed_before_utc=cutoff)
                        requested=True
                        with mp.LOCK:mp.CACHE.pop(identity,None)
                        observed=_index_slots(identity,day,expected)
                    except (OSError,ValueError,RuntimeError,TypeError) as exc:
                        reason=fail(identity,exc)
                        _save(report)
                        if reason:return report
                if sources.get(identity,{}).get("state")!="blocked" or requested or observed>0:
                    record(identity,observed,expected,requested)
                else:
                    sources[identity].update(observed=observed,expected=expected,missing=expected-observed,requested=False)
                    _save(report)
        if not any(sources.get(k,{}).get("observed",0)>0 for k in dm.INDEX_IDENTITIES):
            reason="no_observed_session_yet"
            return report
        if cfg["constituents"] or cfg["bank_panel"]:
            reason=guard()
            if reason:return report
            try:
                rows,unresolved=_bank_rows(cfg,day,dm._now())
                report["unresolved_members"]=unresolved
            except (OSError,ValueError,RuntimeError,KeyError,TypeError):
                report["membership_unavailable"]=True
                reason="dated_membership_unavailable"
                return report
            report["membership_unavailable"]=False
            expected_ids.update(rows)
            bank_count=0
            for identity,row in sorted(rows.items(),key=lambda item:(attempts.get(item[0],0),item[0])):
                if not eligible(identity):continue
                if bank_count>=MAX_BANKS_PER_PASS:
                    reason="more_current_session_banks";break
                reason=guard()
                if reason:return report
                bank_count+=1
                attempts[identity]=attempts.get(identity,0)+1
                _save(report)
                if progress:progress(min(95,25+10*bank_count),"Today's completed candles: "+row["symbol"])
                try:
                    result=dw._fetch_history(row,start,stop,1,catchup_cutoff=cutoff,
                                             should_stop=lambda:bool(guard()))
                    evidence=result["current_session"]
                    record(identity,evidence["observed"],evidence["expected"],evidence["requested"])
                except InterruptedError:
                    attempts[identity]-=1
                    reason=guard() or "paused"
                    return report
                except (OSError,ValueError,RuntimeError,TypeError,KeyError) as exc:
                    reason=fail(identity,exc);_save(report)
                    if reason:return report
            expected_ids=set(dm.INDEX_IDENTITIES)|set(rows)
        else:
            expected_ids=set(dm.INDEX_IDENTITIES)
        if all(complete(k) for k in expected_ids) and not report.get("unresolved_members"):
            report["state"]="checked"
            reason="launch_minutes_checked"
        elif not reason:
            reason="missing_completed_minutes"
    finally:
        finished=dm._now()
        report["finished_utc"]=finished.isoformat()
        report["reason"]=reason or "interrupted"
        if report["state"]!="checked":
            if reason=="provider_rate_limit":
                delay=max(dm.RATE_LIMIT_RETRY.total_seconds(),history_budget.BUDGET.remaining_cooldown(),
                          report.get("provider_retry_after_seconds",0))
            elif reason=="more_current_session_banks":
                delay=30
            elif reason and reason.startswith(("live_","recent_live_")):
                delay=120
            else:
                delay=RETRY.total_seconds()
            report.update(state="partial",next_due_utc=(finished+timedelta(seconds=delay)).isoformat())
            # A bounded no-data/partial source is not re-requested forever.
            if reason in ("missing_completed_minutes","no_observed_session_yet") and not report.get("unresolved_members") and not any(
                    not complete(k) and attempts.get(k,0)<MAX_ATTEMPTS
                    for k in expected_ids):
                report.update(state="unresolved",next_due_utc=None)
        else:
            report["next_due_utc"]=None
        # A new authorization/session snapshot may have replaced this one
        # while a request was in flight. Never overwrite that newer checkpoint.
        with dm.LOCK:
            current=status()
            if (current.get("session_ist"),current.get("cutoff_utc"),current.get("scope"))==(
                    report["session_ist"],report["cutoff_utc"],report["scope"]):
                _save(report)
        LOG.info("Current session catch-up: session=%s state=%s reason=%s sources=%d",
                 start,report["state"],report["reason"],len(sources))
    return report
