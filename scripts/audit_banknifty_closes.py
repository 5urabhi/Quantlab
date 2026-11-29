"""Read-only comparison of saved Dhan daily, minute and shared-library closes.

Does not fetch NSE reports, declare vendor corrections, alter prices, or train.
A normal-session minute grid is not a certified exchange calendar.
"""
import argparse
from collections import Counter
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
import json
import math
from pathlib import Path
import sqlite3
import uuid

import numpy as np
import pandas as pd

from workstation_api import dhan_checkpoint as checkpoint, nse_session_policy as policy
from workstation_api import service

MAX_FILE_BYTES=512*1024*1024
IST="Asia/Kolkata"
SPECIAL_SESSIONS={
    "2026-11-08":{"kind":"muhurat","cash_cas_continuous_start":"14:20",
                  "cash_cas_continuous_end":"15:15","expected_cash_cas_continuous_minutes":55,
                  "source_reference":"NSE/CMTR/76941 dated 2026-10-19",
                  "source_url":"https://zerodha.com/marketintel/bulletin/461711/muhurat-trading-session-on-account-of-diwali-november-2026/"}
}


def read_source(root,identity,interval,start,stop):
    sid=identity.split(":")[1]
    p=root/"dhan"/"history"/"NSE_EQ"/sid/("daily.csv" if interval is None else "1m.csv")
    if not p.exists() and not p.with_suffix(".json").exists():
        return {},{"state":"missing"}
    if not checkpoint._regular(p) or p.stat().st_size>MAX_FILE_BYTES:
        raise ValueError("Unsafe or oversized original price file")
    receipt=checkpoint._read_receipt(p.with_suffix(".json"),identity=identity,interval=interval)
    digest=receipt["sha256"]
    if checkpoint.digest(p)!=digest:
        raise ValueError("Original source checksum mismatch")
    selected=[];count=0
    for chunk in pd.read_csv(p,usecols=["datetime","close","volume"],chunksize=100000):
        count+=len(chunk)
        stamps=pd.to_datetime(chunk["datetime"],utc=True,errors="raise").dt.tz_convert(IST)
        days=stamps.dt.strftime("%Y-%m-%d")
        take=(days>=start.isoformat())&(days<stop.isoformat())
        if take.any():
            part=chunk.loc[take,["close","volume"]].copy()
            part["stamp"]=stamps[take]
            part["day"]=days[take]
            selected.append(part)
    after=checkpoint._read_receipt(p.with_suffix(".json"),identity=identity,interval=interval)
    if count!=receipt["rows"] or after!=receipt or checkpoint.digest(p)!=digest:
        raise ValueError("Original source changed during audit or row count differs")
    evidence={"state":"verified","source_sha256":digest,"source_rows":count,
              "cumulative_rejected_provider_bars":receipt.get("rejected_provider_bars",0)}
    if not selected:return {},evidence
    raw=pd.concat(selected,ignore_index=True)
    for col in ("close","volume"):raw[col]=pd.to_numeric(raw[col],errors="raise")
    if raw["stamp"].isna().any() or raw["stamp"].duplicated().any() or not np.isfinite(raw[["close","volume"]]).all().all() or (raw["close"]<=0).any() or (raw["volume"]<0).any():
        raise ValueError("Invalid or duplicate original observations in selected interval")
    out={}
    for day,frame in raw.groupby("day"):
        frame=frame.sort_values("stamp")
        if interval is None:
            if len(frame)!=1:raise ValueError("More than one daily observation on "+day)
            row=frame.iloc[0]
            out[day]={"close":float(row["close"]),"volume":float(row["volume"])}
            continue
        n=policy.cash_bank_minutes(day,identity)
        slots=frame["stamp"].dt.hour*60+frame["stamp"].dt.minute-policy.OPEN_MINUTE
        mask=(slots>=0)&(slots<n)&(frame["stamp"].dt.second==0)&(frame["stamp"].dt.microsecond==0)
        continuous=frame.loc[mask]
        seen=set(slots[mask].tolist())
        complete=seen==set(range(n)) and len(continuous)==n
        out[day]={"close":float(continuous.iloc[-1]["close"]) if complete else None,
                  "last_observed_continuous_close":float(continuous.iloc[-1]["close"]) if len(continuous) else None,
                  "observed_normal_grid_minutes":len(seen),"expected_normal_grid_minutes":n,
                  "complete_normal_grid":bool(complete),"outside_normal_grid_rows":int((~mask).sum()),
                  "continuous_volume":float(continuous["volume"].sum()) if complete else None}
    return out,evidence


def same(a,b):
    return a is not None and b is not None and math.isclose(a,b,rel_tol=1e-7,abs_tol=1e-5)


def classify(identity,day,daily,minute,shared,derived):
    d=daily.get("close");m=minute.get("close")
    canonical=shared.get("close");stored=derived.get("close")
    if stored is not None and m is not None and not same(stored,m):
        state="stored_intraday_conflict_review"
    elif canonical is not None and d is not None and not same(canonical,d):
        state="canonical_daily_conflict_review"
    elif day in SPECIAL_SESSIONS and policy.bank_cas_eligible(day,identity):
        state="known_special_session_excluded_from_regular_grid"
    elif d is None or m is None:
        state="missing_daily_or_complete_minute_evidence"
    elif same(d,m):
        state="daily_and_continuous_match"
    elif policy.bank_cas_eligible(day,identity):
        state="different_close_conventions_possible"
    else:
        state="daily_vs_last_minute_difference_review"
    return {"classification":state,"daily":daily,"continuous":minute,"shared_daily":shared,
            "shared_intraday_1m":derived,
            "daily_minus_continuous":d-m if d is not None and m is not None else None,
            "official_exchange_close_verified":False,
            "special_session":SPECIAL_SESSIONS.get(day)}


def library_rows(root,start,stop):
    path=root/"dhan"/"shared_market.sqlite3"
    if not path.is_file():return {},{}
    if path.is_symlink() or path.parent.is_symlink():raise ValueError("Unsafe shared database")
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=5)) as conn:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        args=(start.isoformat(),stop.isoformat())
        def load(table,extra=""):
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(table,)).fetchone():
                return {}
            return {(identity,day):{"close":close,"source_sha256":digest}
                    for identity,day,close,digest in conn.execute(
                        "SELECT identity,session_date,close,source_sha256 FROM "+table+
                        " WHERE session_date>=? AND session_date<?"+extra,args)
                    if identity in policy.BANK_CAS_IDENTITIES}
        return load("daily_closes"),load("intraday_derived_closes"," AND interval_minutes=1")


def audit(root,start,stop,progress=print):
    shared,derived=library_rows(root,start,stop)
    report={"version":"banknifty_close_reconciliation_audit_v1","audited_at_utc":datetime.now(timezone.utc).isoformat(),
            "from_inclusive":start.isoformat(),"to_exclusive":stop.isoformat(),
            "source_policy":policy.BANK_POLICY,"official_exchange_reports":"not_acquired",
            "provider_requests":0,"price_mutations":0,"sources":{},"rows":[],
            "warning":"Observed research-universe sources, not dated membership or official session calendar. Different daily/last-minute closes do not establish an exchange correction. Audit time is not historical publication time. No model eligibility or trade qualification."}
    for identity,symbol in sorted(policy.BANK_CAS_IDENTITIES.items()):
        progress("RECONCILE "+symbol+" "+identity)
        sources={};values={}
        for period,interval in (("daily",None),("1m",1)):
            try:values[period],sources[period]=read_source(root,identity,interval,start,stop)
            except (OSError,ValueError,TypeError,KeyError,OverflowError) as exc:
                values[period]={};sources[period]={"state":"unverified","reason":str(exc)[:240]}
        report["sources"][identity]={"symbol":symbol,**sources}
        days=set(values["daily"])|set(values["1m"])|{d for key,d in shared if key==identity}|{d for key,d in derived if key==identity}
        for day in sorted(days):
            result=classify(identity,day,values["daily"].get(day,{}),values["1m"].get(day,{}),
                            shared.get((identity,day),{}),derived.get((identity,day),{}))
            report["rows"].append({"identity":identity,"symbol":symbol,"session":day,**result})
    report["summary"]={"source_states":dict(Counter(s[k]["state"] for s in report["sources"].values() for k in ("daily","1m"))),
                       "classifications":dict(Counter(r["classification"] for r in report["rows"])),
                       "observed_instrument_sessions":len(report["rows"])}
    return report


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--shared-root",type=Path,default=service.ROOT)
    p.add_argument("--from-date",required=True)
    p.add_argument("--to-date",required=True,help="End exclusive")
    a=p.parse_args();start=date.fromisoformat(a.from_date);stop=date.fromisoformat(a.to_date)
    if not 0<(stop-start).days<=366 or stop>datetime.now(timezone(timedelta(hours=5,minutes=30))).date():
        p.error("Use completed date interval, at most 366 calendar days")
    root=a.shared_root.resolve()
    if not (root/"data").is_dir():p.error("Shared data directory missing")
    report=audit(root/"data",start,stop,lambda s:print(s,flush=True))
    dest=root/"results"/("banknifty_close_reconciliation_"+uuid.uuid4().hex+".json")
    dest.parent.mkdir(exist_ok=True)
    with dest.open("x",encoding="utf-8") as f:json.dump(report,f,indent=2,allow_nan=False)
    print("CLOSE RECONCILIATION "+json.dumps(report["summary"],sort_keys=True),flush=True)
    for row in report["rows"]:
        if row["identity"]=="NSE_EQ:1023" and row["session"]=="2026-10-15":
            print("FEDERAL BANK "+json.dumps(row),flush=True)
    print("REPORT "+str(dest),flush=True)

if __name__=="__main__":main()
