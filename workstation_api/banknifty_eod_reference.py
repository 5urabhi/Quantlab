"""Reviewed local NSE final cash bhavcopy references and observed revisions.

No website requests, synthetic data, automatic canonical-price promotion,
or historical publication-time guesses. Source authentication and research
rights are user-reviewed, not independently certified by this module.
"""
import base64
import csv
from collections import Counter,defaultdict
from contextlib import closing
from datetime import date,datetime,time,timedelta,timezone
from decimal import Decimal,InvalidOperation
from hashlib import sha256
import io
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import uuid
from zoneinfo import ZoneInfo

from . import (service,nse_source_automation as intake,banknifty_research_weights as weights,
               nse_session_policy as policy,dhan_workspace as dw,dhan_checkpoint as checkpoint,
               shared_market_data as shared,job_safety,banknifty_identity_reference as identities)

IST=ZoneInfo("Asia/Kolkata")
VERSION="reviewed_nse_cm_udiff_v1"
BANKS=set(policy.BANK_CAS_IDENTITIES.values())
MAX_RAW=12*1024*1024
MAX_JSON=20*1024*1024
MAX_ROWS=30000
MAX_VERSIONS=180
MAX_SCAN=5000
PRICE_FIELDS={"open":"OpnPric","high":"HghPric","low":"LwPric","close":"ClsPric"}
REQUIRED={"TradDt","Sgmt","Src","ISIN","TckrSymb","SctySrs","TtlTradgVol","LastPric",*PRICE_FIELDS.values()}
ISIN=re.compile(r"INE[A-Z0-9]{9}")
RECEIPT_NAME=re.compile(r"(\d{4}-\d{2}-\d{2})_([0-9a-f]{64})[.]json")


def _digest(raw):
    return sha256(raw).hexdigest()


def _canonical(obj):
    return json.dumps(obj,sort_keys=True,separators=(",",":"),allow_nan=False).encode("utf-8")


def _day(value):
    d=date.fromisoformat(value)
    if d.isoformat()!=value:raise ValueError("Require exact ISO session date")
    return d


def _folder():
    p=service.DATA/"nse"/"banknifty_eod"
    if any(x.is_symlink() for x in (service.DATA,p.parent,p)):
        raise ValueError("Unsafe NSE end-of-day archive path")
    return p


# Operational local intake threshold; not an exchange publication guarantee.
def completed_stop(now):
    if now.tzinfo is None:raise ValueError("Need timezone-aware observation time")
    local=now.astimezone(IST)
    return local.date()+timedelta(days=1) if local.time()>=time(16,30) else local.date()


def _filename(day):
    return "BhavCopy_NSE_CM_0_0_0_"+day.strftime("%Y%m%d")+"_F_0000.csv"


def _number(text,*,integer=False,positive=True):
    try:
        n=Decimal(text.strip())
    except (InvalidOperation,AttributeError,ValueError):
        raise ValueError("Malformed exchange numeric field") from None
    if not n.is_finite() or n<0 or (positive and n==0) or n>Decimal("1000000000000000"):
        raise ValueError("Invalid exchange numeric field")
    if integer:
        if n!=n.to_integral_value():raise ValueError("Trade volume must be integral")
        return int(n)
    return float(n)


def parse_report(raw,name,session):
    day=_day(session)
    if not 0<len(raw)<=MAX_RAW:raise ValueError("Empty or oversized original bhavcopy")
    expected=_filename(day)
    if name==expected+".zip":
        entries=intake._entries_in_zip(raw)
        if len(entries)!=1 or entries[0][0]!=expected:
            raise ValueError("Expected one exact final CM UDiFF CSV inside the ZIP")
        csv_raw=entries[0][1]
    elif name==expected:
        csv_raw=raw
    else:
        raise ValueError("Require exact final NSE CM UDiFF filename for requested session")
    if len(csv_raw)>MAX_RAW:raise ValueError("Extracted report exceeds safe bound")
    reader=csv.DictReader(io.StringIO(csv_raw.decode("utf-8-sig"),newline=""))
    fields=reader.fieldnames or []
    if len(fields)!=len(set(fields)) or not REQUIRED.issubset(fields):
        raise ValueError("Final CM UDiFF headers not recognized")
    result={}
    for i,row in enumerate(reader,1):
        if i>MAX_ROWS:raise ValueError("Bhavcopy row bound exceeded")
        if None in row or any(row.get(k) is None for k in REQUIRED):
            raise ValueError("Malformed exchange CSV row")
        if row["TradDt"].strip()!=session or row["Sgmt"].strip()!="CM" or row["Src"].strip()!="NSE":
            raise ValueError("Wrong report trade date, segment, or source")
        symbol=row["TckrSymb"].strip()
        if symbol not in BANKS or row["SctySrs"].strip()!="EQ":
            continue
        isin=row["ISIN"].strip()
        if not ISIN.fullmatch(isin) or symbol in result:
            raise ValueError("Missing/ambiguous bank equity identity in exchange report")
        values={k:_number(row[v]) for k,v in PRICE_FIELDS.items()}
        if values["low"]>min(values["open"],values["close"]) or values["high"]<max(values["open"],values["close"],values["low"]):
            raise ValueError("Inconsistent exchange OHLC")
        values.update(symbol=symbol,isin=isin,series="EQ",
                      volume=_number(row["TtlTradgVol"],integer=True,positive=False),
                      last_price=_number(row["LastPric"]) if row["LastPric"].strip() else None)
        result[symbol]=values
    if not result:raise ValueError("No reviewed bank equity rows in exchange report")
    return result


def _identity(session,source_sha):
    return _digest(_canonical({"session":session,"original_sha256":source_sha,"version":VERSION}))


def _read_receipt(path,*,now=None):
    now=now or datetime.now(timezone.utc)
    match=RECEIPT_NAME.fullmatch(path.name)
    if not match or path.is_symlink() or not path.is_file() or not 0<path.stat().st_size<=MAX_JSON:
        raise ValueError("Unsafe NSE reference receipt")
    record=json.loads(path.read_text(encoding="utf-8"))
    digest=record.pop("receipt_sha256")
    if digest!=_digest(_canonical(record)):
        raise ValueError("NSE reference receipt checksum mismatch")
    raw=base64.b64decode(record["original_b64"],validate=True)
    session=record["session"]
    observed=datetime.fromisoformat(record["first_observed_utc"])
    if (record["version"]!=VERSION or record["user_reviewed_authorized"] is not True
            or record["original_sha256"]!=_digest(raw) or session!=match[1]
            or _identity(session,record["original_sha256"])!=match[2]
            or observed.tzinfo is None or observed>now
            or _day(session)>=completed_stop(observed)):
        raise ValueError("NSE reference identity or availability mismatch")
    weights.official_url(record["source_url"])
    if parse_report(raw,record["original_filename"],session)!=record["rows"]:
        raise ValueError("NSE reference normalization mismatch")
    record.pop("original_b64")
    return {**record,"receipt_id":match[2],"receipt_sha256":digest}


def import_file(path,session,source_url,*,confirmed=False,now=None):
    if confirmed is not True:
        raise ValueError("Review original exchange source and confirm authorized local research use")
    now=now or datetime.now(timezone.utc)
    day=_day(session)
    # Accept same-day final reports only after the conservative operational
    # cutoff. No invented first-publication or finality timestamp.
    if day>=completed_stop(now):
        raise ValueError("Import completed sessions only; same-day final report intake opens at 16:30 IST")
    weights.official_url(source_url)
    path=Path(path).expanduser().absolute()
    if path.is_symlink() or path.parent.is_symlink() or not path.is_file() or not 0<path.stat().st_size<=MAX_RAW:
        raise ValueError("Choose a safe local original bhavcopy")
    raw=path.read_bytes()
    rows=parse_report(raw,path.name,session)
    digest=_digest(raw)
    root=_folder();root.mkdir(parents=True,exist_ok=True)
    target=root/(session+"_"+_identity(session,digest)+".json")
    if target.exists() or target.is_symlink():return _read_receipt(target,now=now)
    record={"version":VERSION,"session":session,"original_filename":path.name,
            "source_url":source_url,"original_sha256":digest,
            "first_observed_utc":now.astimezone(timezone.utc).isoformat(),
            "user_reviewed_authorized":True,"independent_authenticity_certified":False,
            "historical_publication_time_verified":False,"rows":rows,
            "original_b64":base64.b64encode(raw).decode("ascii")}
    record["receipt_sha256"]=_digest(_canonical(record))
    tmp=root/("."+uuid.uuid4().hex+".tmp")
    try:
        with tmp.open("x",encoding="utf-8") as f:
            os.fchmod(f.fileno(),0o600)
            json.dump(record,f,separators=(",",":"),allow_nan=False)
            f.flush();os.fsync(f.fileno())
        try:os.link(tmp,target)
        except FileExistsError:pass
    finally:
        tmp.unlink(missing_ok=True)
    return _read_receipt(target,now=now)


def load(start,stop,*,now=None):
    root=_folder()
    if not root.exists():return [],{}
    if not root.is_dir():raise ValueError("Invalid NSE reference folder")
    paths=[]
    count=0
    for path in root.iterdir():
        m=RECEIPT_NAME.fullmatch(path.name)
        if not m:continue
        count+=1
        if count>MAX_SCAN:raise ValueError("NSE reference archive scan bound exceeded")
        if start.isoformat()<=m[1]<stop.isoformat():paths.append(path)
    if len(paths)>MAX_VERSIONS:raise ValueError("Too many reference versions in scope; shorten date range")
    records=[];rejected={}
    for path in sorted(paths):
        try:records.append(_read_receipt(path,now=now))
        except (OSError,ValueError,TypeError,KeyError,OverflowError,AttributeError) as exc:
            rejected[path.name]=job_safety.scrub(exc)[:160]
    return sorted(records,key=lambda r:(r["session"],datetime.fromisoformat(r["first_observed_utc"]),r["receipt_id"])),rejected


def versions(records):
    """Order by local observation, NOT verified exchange revision order."""
    groups=defaultdict(list)
    for item in records:groups[item["session"]].append(item)
    result={}
    for day,items in groups.items():
        items=sorted(items,key=lambda r:(datetime.fromisoformat(r["first_observed_utc"]),r["receipt_id"]))
        changes=[]
        for old,new in zip(items,items[1:]):
            different=sorted(s for s in set(old["rows"])|set(new["rows"]) if old["rows"].get(s)!=new["rows"].get(s))
            if different:
                changes.append({"earlier_receipt":old["receipt_id"],"later_receipt":new["receipt_id"],
                                "changed_symbols":different,"verified_exchange_correction":False})
        result[day]={"versions":items,"observed_version_differences":changes}
    return result


def _matches(a,b):
    return a is not None and b is not None and math.isclose(a,b,rel_tol=0,abs_tol=1e-5)


def compare_row(reference,dhan,canonical,continuous):
    diffs={}
    if dhan is not None:
        diffs={k:{"exchange":reference[k],"dhan":dhan[k]} for k in (*PRICE_FIELDS,"volume")
               if not (reference[k]==dhan[k] if k=="volume" else _matches(reference[k],dhan[k]))}
    state="missing_dhan_daily" if dhan is None else "daily_ohlcv_difference_review" if diffs else "daily_ohlcv_matches_reviewed_report"
    if canonical is not None and not _matches(reference["close"],canonical):
        library_state="shared_daily_difference_review"
    elif canonical is None:library_state="shared_daily_missing"
    else:library_state="shared_daily_matches_reviewed_report"
    return {"state":state,"ohlcv_differences":diffs,"shared_daily_state":library_state,
            "reference":reference,"dhan_daily":dhan,"shared_daily_close":canonical,
            "continuous_close":continuous,
            "exchange_close_minus_continuous":reference["close"]-continuous if continuous is not None else None,
            "price_promotion_authorized":False}


def _library(start,stop):
    path=shared.database_path()
    if not path.exists():return {},{}
    if path.is_symlink() or path.parent.is_symlink() or not path.is_file():raise ValueError("Unsafe shared database")
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=5)) as c:
        c.execute("PRAGMA query_only=ON");c.execute("BEGIN")
        args=(start.isoformat(),stop.isoformat())
        def read(table,extra=""):
            if not c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(table,)).fetchone():return {}
            return {(i,d):float(v) for i,d,v in c.execute("SELECT identity,session_date,close FROM "+table+
                     " WHERE session_date>=? AND session_date<?"+extra,args) if i in policy.BANK_CAS_IDENTITIES}
        return read("daily_closes"),read("intraday_derived_closes"," AND interval_minutes=1")


def reconcile(start,stop,*,now=None):
    if not 0<(stop-start).days<=92:raise ValueError("Reconcile at most 92 calendar days")
    records,rejected=load(start,stop,now=now)
    result={"state":"not_available" if not records and not rejected else "partial" if rejected else "reviewed_references_available",
            "version":VERSION,"from_inclusive":start.isoformat(),"to_exclusive":stop.isoformat(),
            "valid_reference_versions":len(records),"rejected":rejected,"sessions":{},
            "rows":[],"provider_requests":0,"price_mutations":0,"trade_qualified":False,
            "independent_authenticity_certified":False,
            "historical_publication_time_verified":False}
    if not records:return result
    groups=versions(records)
    catalog=dw.catalog()
    try:
        reference=identities.load(now=now)
        result["dhan_identity_reference"]={"state":"available" if reference else "not_available",
                "source_sha256":reference["source_sha256"] if reference else None,
                "bank_identities":len(reference["rows"]) if reference else 0,
                "historical_identity_certified":False}
    except (OSError,ValueError,KeyError,TypeError,AttributeError) as exc:
        reference=None
        result["dhan_identity_reference"]={"state":"unverified","reason":job_safety.scrub(exc)[:160]}
    candidates=defaultdict(list)
    for row in identities.enrich(catalog,reference):
        if (row["id"] in policy.BANK_CAS_IDENTITIES and row.get("symbol")==policy.BANK_CAS_IDENTITIES[row["id"]]
                and row.get("trading_symbol_verified") and row.get("series")=="EQ"
                and ISIN.fullmatch(row.get("isin",""))):
            candidates[(row["symbol"],row["isin"])].append(row)
    wanted={ (x["symbol"],x["isin"]) for g in groups.values() for v in g["versions"] for x in v["rows"].values()}
    local={};errors={};mapping_evidence={}
    for key in wanted:
        rows=candidates.get(key,[])
        if len(rows)!=1:continue
        row=rows[0]
        mapping_evidence[key]={k:row.get(k) for k in ("identity_evidence","identity_reference_sha256","identity_reference_first_observed_utc")}
        try:
            source=dw._history_file(row,None)
            sidecar=source.with_suffix(".json")
            if not source.exists() and not sidecar.exists():
                local[key]=(row["id"],{});continue
            before=checkpoint._read_receipt(sidecar,identity=row["id"],interval=None)
            try:frame,meta=dw._batch_daily_ohlcv(row,None,start,stop)
            except ValueError as exc:
                if str(exc).startswith("No cached candles inside batch dates:"):
                    local[key]=(row["id"],{});continue
                raise
            after=checkpoint._read_receipt(sidecar,identity=row["id"],interval=None)
            if before!=after or meta["source_sha256"]!=after["sha256"] or checkpoint.digest(source)!=after["sha256"] or not (frame["bars"]==1).all():
                raise ValueError("Daily source changed or has duplicate observations")
            daily={d.date().isoformat():{**{k:float(v[k]) for k in PRICE_FIELDS},"volume":float(v["volume"])}
                   for d,v in frame.iterrows()}
            local[key]=(row["id"],daily)
        except (ValueError,OSError,KeyError,TypeError,OverflowError) as exc:errors[key]=job_safety.scrub(exc)[:160]
    canonical,continuous=_library(start,stop)
    for day,g in sorted(groups.items()):
        latest=g["versions"][-1]
        result["sessions"][day]={"reference_versions":[{k:v[k] for k in ("receipt_id","receipt_sha256","original_sha256","first_observed_utc","source_url")} for v in g["versions"]],
                                 "observed_version_differences":g["observed_version_differences"],
                                 "comparison_uses_latest_locally_observed_not_verified_latest_exchange":True}
        for symbol,reference in sorted(latest["rows"].items()):
            key=(symbol,reference["isin"])
            if key not in local:
                result["rows"].append({"session":day,"symbol":symbol,"isin":key[1],
                    "state":"unverified_dhan_daily" if key in errors else "unresolved_exact_symbol_isin_eq_mapping",
                    "reason":errors.get(key),"receipt_id":latest["receipt_id"]});continue
            identity,daily=local[key]
            result["rows"].append({"session":day,"symbol":symbol,"identity":identity,"receipt_id":latest["receipt_id"],
                    "identity_mapping":"current_catalog_exact_symbol_isin_eq_not_historical_master_certification",
                    **mapping_evidence[key],
                    **compare_row(reference,daily.get(day),canonical.get((identity,day)),continuous.get((identity,day)))})
    result["summary"]={"comparisons":dict(Counter(r["state"] for r in result["rows"])),
                       "shared_daily":dict(Counter(r.get("shared_daily_state","not_compared") for r in result["rows"])),
                       "observed_version_difference_events":sum(len(g["observed_version_differences"]) for g in groups.values()),
                       "reference_sessions":len(groups)}
    return result


def maintenance_summary(stop):
    # Local-only and bounded. No automatic exchange fetch, no changes to
    # Dhan histories or model input selection. A missing reference is visible
    # but does not impede independent provider acquisition.
    stop=min(stop,completed_stop(datetime.now(timezone.utc)))
    report=reconcile(stop-timedelta(days=45),stop)
    if not report["valid_reference_versions"] and not report["rejected"]:
        return {"state":"not_available","valid_reference_versions":0,"provider_requests":0,"price_mutations":0}
    path=_folder()/"latest_reconciliation.json"
    if path.is_symlink():raise ValueError("Unsafe derived reconciliation report")
    tmp=path.with_name("."+uuid.uuid4().hex+".tmp")
    try:
        with tmp.open("x",encoding="utf-8") as f:json.dump(report,f,indent=2,allow_nan=False)
        os.replace(tmp,path)
    finally:tmp.unlink(missing_ok=True)
    return {k:report[k] for k in ("state","valid_reference_versions","provider_requests","price_mutations")} | {
            "summary":report.get("summary",{}),"rejected_reference_count":len(report["rejected"]),
            "report":str(path.relative_to(service.DATA))}
