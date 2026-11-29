"""Reviewed historical NSE weight evidence, isolated from live receipt-time weights.

A public report's first publication and its effective date are distinct from
local ingestion. Reviewed CSV exports and original monthly PDFs are accepted.
No website scraping, guessed publication times, or current-weight backfills.
"""
from datetime import date, datetime, time, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo
import csv
import io
import json
import math
import re
from . import service, banknifty_constituents as bank

IST=ZoneInfo("Asia/Kolkata")
MAX_BYTES=2_000_000
MAX_RECEIPTS=150
FIELDS=("file","snapshot_date","effective_date","published_at","source_url",
        "publication_evidence_url","symbol_column","weight_column","index_column")
HOSTS={"niftyindices.com","www.niftyindices.com","nseindia.com","www.nseindia.com",
       "nsearchives.nseindia.com","archives.nseindia.com"}

def digest(raw):return sha256(raw).hexdigest()

def canonical(value):
    return json.dumps(value,sort_keys=True,separators=(",",":"),allow_nan=False).encode()

def official_url(value):
    p=urlsplit(value)
    if p.scheme!="https" or p.hostname not in HOSTS or p.username or p.password or p.port not in (None,443) or len(value)>700:
        raise ValueError("Require an official NSE HTTPS evidence URL")
    return value

def publication(value):
    # Date-only evidence conservatively becomes usable the following IST day.
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}",value):
        day=date.fromisoformat(value)
        return day,datetime.combine(day+timedelta(days=1),time.min,IST)
    stamp=datetime.fromisoformat(value)
    if stamp.tzinfo is None:raise ValueError("Publication timestamp needs an explicit timezone")
    return stamp.astimezone(IST).date(),stamp

def parse_csv(raw,symbol_column,weight_column,index_column=""):
    if not 0<len(raw)<=MAX_BYTES:raise ValueError("CSV is empty or oversized")
    reader=csv.DictReader(io.StringIO(raw.decode("utf-8-sig")))
    columns=reader.fieldnames or []
    if len(columns)!=len(set(columns)) or not symbol_column or not weight_column or symbol_column==weight_column:
        raise ValueError("Ambiguous weight CSV columns")
    wanted={symbol_column,weight_column}
    if index_column:
        if index_column in wanted:raise ValueError("Index column must be distinct")
        wanted.add(index_column)
    if not wanted.issubset(columns):raise ValueError("Exact reviewed columns not found")
    weights={}
    for row in reader:
        if None in row or any(row.get(k) is None for k in wanted):raise ValueError("Malformed weight CSV row")
        if index_column and row[index_column].strip().casefold()!="nifty bank":continue
        symbol=row[symbol_column].strip().upper()
        weight=float(row[weight_column].strip().removesuffix("%"))
        if not bank.SYMBOL.fullmatch(symbol) or symbol in weights or not math.isfinite(weight) or not 0<weight<=100:
            raise ValueError("Invalid or duplicate constituent weight")
        weights[symbol]=weight
        if len(weights)>bank.MAX_MEMBERS:raise ValueError("Too many Nifty Bank constituents; use an exact index column")
    if len(weights)<5 or abs(sum(weights.values())-100)>.1:
        raise ValueError("Require a complete Nifty Bank percentage-weight snapshot; top-ten weights are insufficient")
    return weights

def validate(meta,raw,now):
    snap=date.fromisoformat(meta["snapshot_date"])
    effective=date.fromisoformat(meta["effective_date"])
    pubday,available=publication(meta["published_at"])
    if not snap<=pubday or not snap<=effective<=snap+timedelta(days=35) or pubday>now.astimezone(IST).date():
        raise ValueError("Invalid snapshot, effective, or publication dates")
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}",meta["published_at"]) and available>now:
        raise ValueError("Publication cannot be in the future")
    official_url(meta["source_url"]);official_url(meta["publication_evidence_url"])
    weights=parse_csv(raw,meta["symbol_column"],meta["weight_column"],meta["index_column"])
    return weights,available

def folder():
    p=service.DATA/"nse"/"banknifty_research_weights"
    if any(x.is_symlink() for x in (service.DATA,p.parent,p)):
        raise ValueError("Unsafe research weight archive path")
    return p

def save(row,raw,*,confirmed=False,now=None):
    if confirmed is not True:raise ValueError("Explicit review of source and first-publication evidence required")
    now=now or datetime.now(timezone.utc)
    meta={k:str(row[k]).strip() for k in FIELDS if k!="file"}
    weights,available=validate(meta,raw,now)
    meta.update(source_csv_sha256=digest(raw),weights_pct=weights,
                available_at=available.isoformat(),reviewed=True,
                independent_authenticity_certified=False)
    key=digest(canonical(meta))
    root=folder();root.mkdir(parents=True,exist_ok=True)
    p=root/(key+".json")
    if p.is_symlink():raise ValueError("Unsafe receipt")
    if not p.exists():
        bank._write_json(p,{**meta,"retrieved_at":now.isoformat(),
                           "original_csv":raw.decode("utf-8")})
    return {"receipt_sha256":key,**meta}

def load(*,now=None):
    now=now or datetime.now(timezone.utc)
    root=folder()
    if not root.is_dir():return [],{"state":"not_available","valid_receipts":0,"rejected":{}}
    paths=sorted(root.glob("*.json"))
    if len(paths)>MAX_RECEIPTS:raise ValueError("Weight receipt bound exceeded")
    records=[];rejected={}
    for p in paths:
        try:
            if p.is_symlink() or not p.is_file() or p.stat().st_size>MAX_BYTES*6:
                raise ValueError("Unsafe weight receipt")
            value=json.loads(p.read_text(encoding="utf-8"))
            raw=value.pop("original_csv");retrieved=datetime.fromisoformat(value.pop("retrieved_at"))
            if retrieved.tzinfo is None or retrieved>now or value["reviewed"] is not True:
                raise ValueError("Invalid retrieval or review evidence")
            if digest(canonical(value))!=p.stem or digest(raw.encode("utf-8"))!=value["source_csv_sha256"]:
                raise ValueError("Weight receipt checksum mismatch")
            weights,available=validate(value,raw.encode("utf-8"),retrieved)
            if weights!=value["weights_pct"] or available.isoformat()!=value["available_at"]:
                raise ValueError("Weight receipt normalization mismatch")
            records.append({**value,"receipt_sha256":p.stem,"retrieved_at":retrieved.isoformat()})
        except (OSError,ValueError,TypeError,KeyError,OverflowError) as exc:
            rejected[p.name]=str(exc)[:180]
    from . import banknifty_pdf_weights as pdf
    pdf_records,pdf_rejected=pdf.load(now=now)
    records.extend(pdf_records);rejected.update(pdf_rejected)
    return records,{"state":"checked","valid_receipts":len(records),"rejected":rejected,
                    "monthly_pdf_receipts":len(pdf_records),
                    "publication_supported_receipts":sum(r.get("availability_basis","reviewed_publication")=="reviewed_publication" for r in records),
                    "local_observation_only_receipts":sum(r.get("availability_basis")=="local_reviewed_observation" for r in records)}

def select(records,day,decision,members):
    """Research-only: require effective date and reviewed as-of availability."""
    eligible=[v for v in records
              if date.fromisoformat(v["effective_date"])<=day
              and 0<=(day-date.fromisoformat(v["snapshot_date"])).days<=35
              and datetime.fromisoformat(v["available_at"])<=decision
              and set(v["weights_pct"])==set(members)]
    if not eligible:return None
    newest=max(v["snapshot_date"] for v in eligible)
    same=[v for v in eligible if v["snapshot_date"]==newest]
    if any(v["weights_pct"]!=same[0]["weights_pct"] for v in same):return None
    return min(same,key=lambda v:(v["available_at"],v["receipt_sha256"]))

def import_manifest(path,*,confirmed=False):
    if confirmed is not True:raise ValueError("Review every source and publication date before import")
    path=Path(path).expanduser().absolute()
    if path.is_symlink() or path.parent.is_symlink() or not path.is_file() or path.stat().st_size>100000:
        raise ValueError("Choose a bounded reviewed manifest")
    with path.open(encoding="utf-8-sig",newline="") as f:
        reader=csv.DictReader(f)
        if tuple(reader.fieldnames or ())!=FIELDS:raise ValueError("Manifest columns must match the template")
        rows=list(reader)
    if not 1<=len(rows)<=MAX_RECEIPTS:raise ValueError("Manifest must have 1-150 reviewed records")
    staged=[]
    for row in rows:
        name=row.get("file","")
        if not name or Path(name).name!=name or not name.lower().endswith(".csv") or None in row:
            raise ValueError("Choose flat original CSV filenames")
        p=path.parent/name
        if p.is_symlink() or not p.is_file() or not 0<p.stat().st_size<=MAX_BYTES:
            raise ValueError("Original CSV unavailable or unsafe")
        raw=p.read_bytes()
        validate(row,raw,datetime.now(timezone.utc))
        staged.append((row,raw))
    return [save(row,raw,confirmed=True) for row,raw in staged]
