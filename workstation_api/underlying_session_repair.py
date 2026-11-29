"""Single-session, source-verified underlying repairs in the backend job lane.

No option sources, synthetic bars, second provider writer, or model fitting.
Recheck local evidence and the shared maintenance cooldown at execution time.
"""
from dataclasses import asdict
from datetime import date,datetime,timedelta,timezone
from pathlib import Path
import csv
import os
import re
import uuid

from index_research.dhan_data import download_candles,save_download
from . import (service, data_maintenance as dm, historical_alpha as h,
    banknifty_forecast_features as f, cockpit_sources as cs, index_spot,
    dhan_workspace as dw, dhan_checkpoint, intraday_parquet as pq,
    nse_session_policy as policy)

from . import historical_gap_registry as gap_registry

TARGET="INDEX:BANKNIFTY"
INDICES=(TARGET,*f.PEERS)
EQUITY=re.compile(r"(?:NSE_EQ|BSE_EQ):[0-9]{1,12}")


def validate(identity,session,evidence,confirm,*,now=None):
    now=now or datetime.now(timezone.utc)
    day=date.fromisoformat(session)
    today=now.astimezone(h.IST).date()
    if confirm is not True:raise ValueError("Confirm read-only history repair")
    if identity not in INDICES and not EQUITY.fullmatch(identity):
        raise ValueError("Only exact underlying index/equity identities")
    if evidence not in INDICES or (EQUITY.fullmatch(identity) and evidence!=TARGET):
        raise ValueError("Require an observed complete regular underlying index session")
    if not today-timedelta(days=365*5)<=day<today or day.weekday()>=5:
        raise ValueError("Use a completed weekday within the bounded provider retention range")
    if not dm.safe_window(now):raise ValueError("Underlying session repair is off-hours only")
    return day,day+timedelta(days=1)


def index_minutes(identity,start,stop):
    """Distinguish no observed bars from invalid original receipt evidence."""
    try:
        values,_,failures=h.shared_index_sources(start,stop,[h.MAX_TOTAL],identity=identity)
        if failures:raise ValueError("Rejected overlapping index receipts require review")
        return set(values.get(start.isoformat(),{}))
    except ValueError as exc:
        # shared_index_sources raises if all verified candidates have no
        # bars. Verify original overlapping bytes independently before
        # treating a missing day as clean. Never ignore bad receipts.
        if not str(exc).startswith("No usable original "):raise
        budget=[h.MAX_TOTAL]
        overlaps=0
        for path,_,meta in cs._candidates(identity):
            if date.fromisoformat(meta["from_inclusive"])>=stop or date.fromisoformat(meta["to_exclusive"])<=start:continue
            overlaps+=1
            if overlaps>512:raise ValueError("Index receipt bound exceeded")
            h._read_file(path,meta["sha256"],start,stop,budget,meta["row_count"])
        return set()


def index_count(identity,start,stop):
    return len(index_minutes(identity,start,stop))


def equity_minutes(identity,start,stop):
    path,sidecar=pq._raw(identity)
    if not path.exists() and not sidecar.exists():return set()
    receipt=dhan_checkpoint._read_receipt(sidecar,identity=identity,interval=1)
    bars=h._read_file(path,receipt["sha256"],start,stop,[h.MAX_TOTAL],receipt["rows"])
    n=policy.cash_bank_minutes(start,identity)
    return {m for m in bars.get(start.isoformat(),{}) if 0<=m<n}


def equity_count(identity,start,stop):
    return len(equity_minutes(identity,start,stop))


def catalog_identity(identity):
    rows=[r for r in dw.catalog() if r.get("id")==identity and r.get("regular_eq")
          and r.get("trading_symbol_verified") and r.get("exchange_segment")==identity.split(":")[0]]
    if len(rows)!=1:raise ValueError("No unambiguous current regular equity Security ID; manual review")
    return rows[0]


def provider_guard(now):
    if not dm.safe_window(now):raise ValueError("Outside the off-hours repair window")
    state=dm._state()
    due,reason=dm._effective_schedule(state)
    if reason=="provider_rate_limit" and due and datetime.fromisoformat(due)>now:
        raise ValueError("Existing Dhan provider cooldown is active")
    return state


def mark_request(key):
    now=datetime.now(timezone.utc)
    with dm.LOCK:
        state=provider_guard(now)
        if not dm._attempt_allowed(state.get("repairs",{}),key,now):
            raise InterruptedError("Underlying session already has a shared repair cooldown")
        dm._mark(state,key,now)


def run(identity,session,evidence,confirm,*,progress=None):
    start,stop=validate(identity,session,evidence,confirm)
    if not os.getenv("DHAN_ACCESS_TOKEN"):raise ValueError("Connect Dhan locally first")
    key=identity+"|"+session
    now=datetime.now(timezone.utc)
    state=provider_guard(now)
    if not dm._attempt_allowed(state.get("repairs",{}),key,now):
        return {"status":"skipped_cooldown","identity":identity,"session":session}
    if progress:progress(5,"Rechecking original underlying session evidence")
    if index_count(evidence,start,stop)!=375:
        raise ValueError("Regular session evidence is incomplete or changed; rerun audit")
    is_equity=bool(EQUITY.fullmatch(identity))
    count=equity_count if is_equity else index_count
    expected=policy.cash_bank_minutes(start,identity) if is_equity else 375
    before=count(identity,start,stop)
    if before==expected:
        return {"status":"skipped_already_complete","identity":identity,"session":session,"observed_slots":before}
    if gap_registry.known_session(identity,session):
        present=(equity_minutes if is_equity else index_minutes)(identity,start,stop)
        if gap_registry.suppress_slots(identity,session,set(range(expected))-present):
            return {"status":"skipped_reviewed_persistent_provider_gap","identity":identity,
                    "session":session,"observed_slots":len(present),
                    "missing_slots_after":expected-len(present),"expected_slots":expected,
                    "provider_attempt_is_not_completeness":True}
    batch=None
    if is_equity:
        catalog_identity(identity)
        created=dw.create_batch("selected",[identity],[],start.isoformat(),stop.isoformat(),1,
                                False,False,False)
        batch=created["id"]
        if progress:progress(15,"Requesting one original equity session through the canonical checkpoint writer")
        result=dw.run_batch(batch,repair_dates_by_identity={identity:[session]},
                            on_request=lambda *_:mark_request(key))
        if result.get("status")!="completed" or result.get("errors") or result.get("counts",{}).get("failed",0):
            return {"status":"paused","identity":identity,"session":session,"batch_id":batch,
                    "observed_slots_before":before,"batch_status":result.get("status")}
    else:
        mode=index_spot.CORE_RESEARCH_MODES.get(identity,identity)
        inst=index_spot.resolve(mode)
        if inst is None:raise ValueError("Exact current index identity unavailable")
        if progress:progress(15,"Requesting one original index session")
        mark_request(key)
        if identity in index_spot.CORE_RESEARCH_MODES:
            cs.download_spot(identity,start.isoformat(),stop.isoformat())
        else:
            folder=service.DATA/"dhan"/"raw"/("download_"+uuid.uuid4().hex[:12])
            folder.mkdir(parents=True,exist_ok=False)
            frame=download_candles(inst,start.isoformat(),stop.isoformat(),interval=1)
            save_download(frame,inst,folder,start.isoformat(),stop.isoformat(),1)
    if progress:progress(90,"Verifying original receipts after repair")
    after=count(identity,start,stop)
    return {"status":"complete" if after==expected else "partial_after_attempt",
            "identity":identity,"session":session,"batch_id":batch,
            "expected_slots":expected,"observed_slots_before":before,"observed_slots_after":after,
            "missing_slots_after":expected-after,"provider_attempt_is_not_completeness":True}


def validate_daily(identity,session,evidence,confirm,*,now=None):
    """Bounded daily repair uses the same regular-session and provider guards."""
    if identity not in policy.BANK_CAS_IDENTITIES:
        raise ValueError("Only reviewed BANKNIFTY equity identities for daily repair")
    return validate(identity,session,evidence,confirm,now=now)


def daily_count(row,start,stop):
    path=dw._history_file(row,None)
    sidecar=path.with_suffix(".json")
    if not path.exists() and not sidecar.exists() and not path.is_symlink() and not sidecar.is_symlink():
        return 0
    dhan_checkpoint._read_receipt(sidecar,identity=row["id"],interval=None)
    try:
        bars,_=dw._batch_daily_ohlcv(row,None,start,stop)
    except ValueError as exc:
        if str(exc).startswith("No cached candles inside batch dates:"):
            return 0
        raise
    if len(bars)!=1 or int(bars["bars"].iloc[0])!=1:
        raise ValueError("Daily source must contain exactly one observation per session")
    return 1


def run_daily(identity,session,evidence,confirm,*,progress=None):
    """Retry one absent daily candle, even if its request window is cached.

    The download remains in the canonical history lane. A daily repair has
    a distinct cooldown key and never changes original minute data.
    """
    start,stop=validate_daily(identity,session,evidence,confirm)
    if not os.getenv("DHAN_ACCESS_TOKEN"):raise ValueError("Connect Dhan locally first")
    if progress:progress(5,"Verifying regular index session and original daily source")
    if index_count(evidence,start,stop)!=375:
        raise ValueError("Regular session evidence is incomplete or changed; rerun audit")
    row=catalog_identity(identity)
    before=daily_count(row,start,stop)
    if before==1:
        return {"status":"skipped_already_complete","identity":identity,"session":session,"observed_slots":1}
    key="daily:"+identity+"|"+session
    now=datetime.now(timezone.utc)
    state=provider_guard(now)
    if not dm._attempt_allowed(state.get("repairs",{}),key,now):
        return {"status":"skipped_cooldown","identity":identity,"session":session}
    created=dw.create_batch("selected",[identity],[],start.isoformat(),stop.isoformat(),None,False,False,False)
    batch=created["id"]
    if progress:progress(15,"Requesting one original daily candle")
    result=dw.run_batch(batch,repair_dates_by_identity={identity:[session]},
                        on_request=lambda *_:mark_request(key))
    if result.get("status")!="completed" or result.get("errors") or result.get("counts",{}).get("failed",0):
        return {"status":"paused","identity":identity,"session":session,"batch_id":batch,
                "batch_status":result.get("status")}
    if progress:progress(90,"Verifying saved daily observation")
    after=daily_count(row,start,stop)
    outcome={"status":"complete" if after==1 else "partial_after_attempt",
             "identity":identity,"session":session,"batch_id":batch,"expected_slots":1,
             "observed_slots_before":before,"observed_slots_after":after,
             "missing_slots_after":1-after,"provider_attempt_is_not_completeness":True}
    if after==1:
        from . import shared_market_data as shared
        import sqlite3
        try:
            outcome["market_library"]=shared.ingest_cached(row,None,start,stop)
        except (ValueError,OSError,sqlite3.Error):
            outcome["market_library"]={"status":"needs_review","original_daily_source_preserved":True}
    return outcome
