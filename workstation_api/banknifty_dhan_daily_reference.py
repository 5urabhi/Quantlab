"""Resumable broker daily index reference, separate from minute/model inputs.

Use the documented Dhan historical endpoint, not NSE website scraping.
Retain the API response object and request scope with a checksum; this is
broker evidence, never an independent exchange reference. No orders.
"""
from dataclasses import asdict
from datetime import date,datetime,timezone
from pathlib import Path
import json
import math
import os
import uuid
from collections import Counter
from index_research import dhan_data as dhan
from . import service,index_spot,banknifty_research_weights as w,banknifty_eod_reference as eod,job_safety

VERSION="banknifty_dhan_daily_reference_v1"
MAX_BYTES=4*1024*1024

def folder():
    p=service.DATA/"dhan"/"banknifty_daily_reference"
    if any(x.is_symlink() for x in (service.DATA,p.parent,p)):
        raise ValueError("Unsafe broker reference path")
    return p

def _body(instrument,start,stop):
    if instrument.label!="BANKNIFTY_INDEX" or instrument.exchange_segment!="IDX_I" or instrument.instrument!="INDEX":
        raise ValueError("Require exact resolved BankNIFTY price index")
    return {"securityId":instrument.security_id,"exchangeSegment":"IDX_I","instrument":"INDEX",
            "expiryCode":instrument.expiry_code,"oi":False,
            "fromDate":start.isoformat(),"toDate":stop.isoformat()}

def _normalize(payload,instrument,start,stop):
    frame=dhan.candles_to_frame(payload,instrument)
    if frame.empty or len(frame)>366 or frame.attrs.get("rejected_provider_bars",0):
        raise ValueError("Empty, oversized or rejected daily source bars")
    rows={}
    for row in frame.itertuples(index=False):
        day=row.datetime.date()
        if not start<=day<stop or day.isoformat() in rows:
            raise ValueError("Daily source has duplicate dates or rows outside request scope")
        vals={k:float(getattr(row,k)) for k in ("open","high","low","close","volume")}
        if (not all(math.isfinite(x) for x in vals.values())
                or min(vals[k] for k in ("open","high","low","close"))<=0 or vals["volume"]<0
                or vals["low"]>min(vals["open"],vals["close"])
                or vals["high"]<max(vals["open"],vals["close"],vals["low"])):
            raise ValueError("Invalid daily broker OHLCV")
        rows[day.isoformat()]=vals
    return rows

def _read(path,instrument,start,stop,now):
    if path.is_symlink() or not path.is_file() or not 0<path.stat().st_size<=MAX_BYTES:
        raise ValueError("Unsafe daily broker receipt")
    receipt=json.loads(path.read_text(encoding="utf-8"))
    key=receipt.pop("receipt_sha256")
    observed=datetime.fromisoformat(receipt["observed_utc"])
    if (key!=w.digest(w.canonical(receipt)) or receipt["version"]!=VERSION
        or receipt["request"]!=_body(instrument,start,stop)
        or receipt["instrument"]!=asdict(instrument)
        or observed.tzinfo is None or observed>now or stop>eod.completed_stop(observed)):
        raise ValueError("Broker daily receipt integrity or time failure")
    rows=_normalize(receipt["response"],instrument,start,stop)
    return rows,key

def _save(path,instrument,source,start,stop,response,observed):
    _normalize(response,instrument,start,stop)
    receipt={"version":VERSION,"source":"DhanHQ REST API v2 /charts/historical",
             "instrument":asdict(instrument),"identity_source":source,
             "request":_body(instrument,start,stop),"observed_utc":observed.isoformat(),
             "response":response,"independent_exchange_reference":False,
             "historical_publication_verified":False}
    data=w.canonical({**receipt,"receipt_sha256":w.digest(w.canonical(receipt))})
    if len(data)>MAX_BYTES:raise ValueError("Daily response exceeds receipt bound")
    tmp=path.parent/("."+uuid.uuid4().hex+".tmp")
    try:
        with tmp.open("xb") as f:
            os.fchmod(f.fileno(),0o600);f.write(data);f.flush();os.fsync(f.fileno())
        try:os.link(tmp,path)
        except FileExistsError:pass
    finally:tmp.unlink(missing_ok=True)

def sync(start,stop,*,download=False,progress=print,fetcher=None,now=None):
    now=now or datetime.now(timezone.utc)
    if not 0<(stop-start).days<=1830 or stop>eod.completed_stop(now):
        raise ValueError("Choose completed daily dates within five years")
    instrument,source=index_spot.resolve_with_evidence("banknifty_pit")
    if instrument is None:raise ValueError("Unambiguous broker index identity unavailable: "+source)
    root=folder()
    if download:root.mkdir(parents=True,exist_ok=True)
    rows={};windows=[];requests=0
    for first,last in dhan.date_windows(start,stop,365):
        body=_body(instrument,first,last)
        key=w.digest(w.canonical(body))
        path=root/(key+".json")
        try:
            if path.exists() or path.is_symlink():
                found,digest=_read(path,instrument,first,last,now)
                state="reused"
            elif not download:
                windows.append({"from":first.isoformat(),"to_exclusive":last.isoformat(),"state":"not_acquired"})
                continue
            else:
                if fetcher is None:
                    from .underlying_session_repair import provider_guard
                    provider_guard(datetime.now(timezone.utc))
                progress(f"DHAN DAILY {first} .. {last} (exclusive)")
                requests+=1
                response=fetcher("/charts/historical",body) if fetcher else dhan._post_json("/charts/historical",body,os.environ.get("DHAN_ACCESS_TOKEN",""))
                observed=now if fetcher else datetime.now(timezone.utc)
                _save(path,instrument,source,first,last,response,observed)
                found,digest=_read(path,instrument,first,last,observed)
                state="downloaded"
            if set(found)&set(rows):raise ValueError("Conflicting broker daily windows")
            rows.update(found)
            windows.append({"from":first.isoformat(),"to_exclusive":last.isoformat(),"state":state,
                            "observations":len(found),"receipt_sha256":digest})
        except (ValueError,OSError,RuntimeError,TypeError,KeyError,OverflowError) as exc:
            windows.append({"from":first.isoformat(),"to_exclusive":last.isoformat(),"state":"blocked",
                            "reason":job_safety.scrub(exc)[:180]})
            # Never continue provider calls after an access, rate or data error.
            break
    return {"state":"complete_requested_windows" if len(windows)==len(list(dhan.date_windows(start,stop,365))) and all(v["state"] in ("downloaded","reused") for v in windows) else "partial",
            "from_inclusive":start.isoformat(),"to_exclusive":stop.isoformat(),
            "index_identity":asdict(instrument),"identity_source":source,
            "source":"Dhan broker daily index","windows":windows,"provider_requests":requests,
            "observed_dates":len(rows),"rows":dict(sorted(rows.items())),
            "independent_exchange_reference":False,"calendar_certified":False,
            "price_mutations":0,"trade_qualified":False}

def compare_audit(result,audit):
    if (result["from_inclusive"]!=audit["from_inclusive"] or result["to_exclusive"]!=audit["to_exclusive"]):
        raise ValueError("Daily reference and underlying audit dates must align")
    rows=result["rows"];cal=audit["calendar"]
    pending=sorted(set(cal["unclassified_weekdays"]))
    regular=set(cal["regular_expected_dates"])
    return {"unclassified_weekdays":len(pending),
            "unclassified_with_broker_daily_activity":[d for d in pending if d in rows],
            "unclassified_without_broker_daily_activity":[d for d in pending if d not in rows],
            "audited_regular_dates_without_broker_daily":[d for d in sorted(regular) if d not in rows],
            "broker_daily_dates_outside_saved_regular":[d for d in rows if d not in regular],
            "note":"Positive daily activity is corroborating vendor evidence only; absent dates are not certified closures. No minute gaps filled."}
