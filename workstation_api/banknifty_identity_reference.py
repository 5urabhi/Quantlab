"""Reviewed Dhan detailed-master identity supplement (not a historical master).

The compact master remains the source of exact exchange trading symbols.
The detailed master supplies ISIN and series by the identical NSE equity ID.
No guessed aliases, historical identity inference, or price changes.
"""
import csv
from datetime import datetime,timezone
from functools import lru_cache
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import tempfile
from . import service,nse_session_policy as policy,dhan_checkpoint as checkpoint

SOURCE="https://images.dhan.co/api-data/api-scrip-master-detailed.csv"
MAX_BYTES=256*1024*1024
MAX_ROWS=2000000
ISIN=re.compile(r"INE[A-Z0-9]{9}")
HASH=re.compile(r"[0-9a-f]{64}")
REQUIRED={"EXCH_ID","SEGMENT","SECURITY_ID","INSTRUMENT","SERIES","ISIN"}


def _root():
    p=service.DATA/"dhan"/"identity_reference"
    if any(x.is_symlink() for x in (service.DATA,p.parent,p)):
        raise ValueError("Unsafe detailed-master archive directory")
    return p


def _canonical(v):
    return json.dumps(v,sort_keys=True,separators=(",",":"),allow_nan=False).encode()


def _signature(p):
    if p.is_symlink() or not p.is_file():raise ValueError("Unsafe detailed-master file")
    s=p.stat()
    if not 0<s.st_size<=MAX_BYTES:raise ValueError("Detailed-master file outside size bound")
    return s.st_dev,s.st_ino,s.st_size,s.st_mtime_ns,s.st_ctime_ns


def parse(path):
    before=_signature(path);rows={};ambiguous=set()
    with path.open(encoding="utf-8-sig",newline="") as f:
        reader=csv.DictReader(f)
        fields=reader.fieldnames or []
        if len(fields)!=len(set(fields)) or not REQUIRED.issubset(fields):
            raise ValueError("Expected Dhan detailed master with EXCH_ID, SEGMENT, SECURITY_ID, INSTRUMENT, SERIES and ISIN")
        for i,row in enumerate(reader,1):
            if i>MAX_ROWS:raise ValueError("Detailed-master row bound exceeded")
            if None in row or any(row.get(k) is None for k in REQUIRED):
                raise ValueError("Malformed detailed-master row")
            if (row["EXCH_ID"].strip()!="NSE" or row["SEGMENT"].strip() not in ("E","EQ","NSE_EQ")
                    or row["INSTRUMENT"].strip()!="EQUITY"):
                continue
            key="NSE_EQ:"+row["SECURITY_ID"].strip()
            if key not in policy.BANK_CAS_IDENTITIES:continue
            if row["SERIES"].strip()!="EQ":continue
            isin=row["ISIN"].strip()
            if key in rows or not ISIN.fullmatch(isin):
                ambiguous.add(key);continue
            rows[key]={"isin":isin,"series":"EQ"}
    if _signature(path)!=before:raise ValueError("Detailed master changed during scan")
    for key in ambiguous:rows.pop(key,None)
    if not rows:raise ValueError("No unambiguous reviewed bank EQ identities with ISIN")
    return rows,sorted(ambiguous)


@lru_cache(maxsize=4)
def _verified(path,signature,digest):
    if checkpoint.digest(path)!=digest:raise ValueError("Detailed-master checksum mismatch")
    rows,ambiguous=parse(path)
    if _signature(path)!=signature:raise ValueError("Detailed-master source changed during verification")
    return rows,ambiguous


def _read(digest,*,now=None):
    now=now or datetime.now(timezone.utc)
    if not HASH.fullmatch(digest):raise ValueError("Invalid detailed-master identity hash")
    root=_root();raw=root/(digest+".csv");receipt=root/(digest+".json")
    if receipt.is_symlink() or not receipt.is_file() or receipt.stat().st_size>64000:
        raise ValueError("Unsafe detailed-master receipt")
    v=json.loads(receipt.read_text(encoding="utf-8"));saved=v.pop("receipt_sha256")
    observed=datetime.fromisoformat(v["first_observed_utc"])
    if (sha256(_canonical(v)).hexdigest()!=saved or v["source_sha256"]!=digest or v["source_url"]!=SOURCE
            or v["reviewed"] is not True or observed.tzinfo is None or observed>now):
        raise ValueError("Detailed-master receipt integrity mismatch")
    rows,ambiguous=_verified(raw,_signature(raw),digest)
    if v["rows"]!=rows or v["ambiguous"]!=ambiguous:
        raise ValueError("Detailed-master normalized evidence mismatch")
    return {**v,"receipt_sha256":saved}


def import_file(path,*,confirmed=False,now=None):
    if confirmed is not True:raise ValueError("Confirm the original detailed Dhan master source")
    now=now or datetime.now(timezone.utc)
    if now.tzinfo is None:raise ValueError("Need timezone-aware observation timestamp")
    path=Path(path).expanduser().absolute()
    before=_signature(path);root=_root();root.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        staged=Path(tmp)/"original.csv"
        digest=sha256();total=0
        with path.open("rb") as src,staged.open("xb") as dst:
            os.fchmod(dst.fileno(),0o600)
            while chunk:=src.read(1024*1024):
                total+=len(chunk)
                if total>MAX_BYTES:raise ValueError("Detailed master exceeded size bound")
                digest.update(chunk);dst.write(chunk)
            dst.flush();os.fsync(dst.fileno())
        if _signature(path)!=before or total!=before[2]:
            raise ValueError("Detailed-master input changed while copying")
        key=digest.hexdigest();raw=root/(key+".csv");receipt=root/(key+".json")
        if receipt.exists() or receipt.is_symlink():
            value=_read(key,now=now)
        else:
            rows,ambiguous=parse(staged)
            value={"source_url":SOURCE,"source_sha256":key,"first_observed_utc":now.astimezone(timezone.utc).isoformat(),
                   "reviewed":True,"historical_identity_certified":False,"rows":rows,"ambiguous":ambiguous}
            value["receipt_sha256"]=sha256(_canonical(value)).hexdigest()
            meta=Path(tmp)/"receipt.json"
            with meta.open("x",encoding="utf-8") as f:
                os.fchmod(f.fileno(),0o600);json.dump(value,f,allow_nan=False);f.flush();os.fsync(f.fileno())
            try:os.link(staged,raw)
            except FileExistsError:
                if raw.is_symlink() or not raw.is_file() or checkpoint.digest(raw)!=key:raise ValueError("Conflicting detailed-master archive")
            try:os.link(meta,receipt)
            except FileExistsError:pass
            value=_read(key,now=now)
        pointer=root/"current.json"
        if pointer.is_symlink():raise ValueError("Unsafe detailed-master pointer")
        pending=Path(tmp)/"pointer.json"
        with pending.open("x",encoding="utf-8") as f:
            os.fchmod(f.fileno(),0o600);json.dump({"source_sha256":key},f);f.flush();os.fsync(f.fileno())
        os.replace(pending,pointer)
    return value


def load(*,now=None):
    p=_root()/"current.json"
    if not p.exists() and not p.is_symlink():return None
    if p.is_symlink() or not p.is_file() or p.stat().st_size>4096:
        raise ValueError("Unsafe detailed-master pointer")
    return _read(json.loads(p.read_text(encoding="utf-8"))["source_sha256"],now=now)


def enrich(catalog,reference):
    """Join by exact canonical security ID; conflicting explicit fields block."""
    evidence=reference["rows"] if reference else {}
    ambiguous=set(reference.get("ambiguous",[])) if reference else set()
    output=[]
    for row in catalog:
        key=row.get("id")
        if (key not in policy.BANK_CAS_IDENTITIES or key in ambiguous
                or row.get("symbol")!=policy.BANK_CAS_IDENTITIES[key]
                or not row.get("trading_symbol_verified") or row.get("exchange_segment")!="NSE_EQ"
                or not row.get("regular_eq",row.get("series")=="EQ")):
            continue
        entry=evidence.get(key)
        original=row.get("isin","")
        series=row.get("series","UNSPECIFIED")
        if entry:
            if original and original!=entry["isin"]:continue
            if series not in ("EQ","UNSPECIFIED",""):continue
            output.append({**row,**entry,"identity_evidence":"compact_symbol_plus_detailed_master_exact_nse_equity_id",
                           "identity_reference_sha256":reference["source_sha256"],
                           "identity_reference_first_observed_utc":reference["first_observed_utc"]})
        elif series=="EQ" and ISIN.fullmatch(original):
            output.append({**row,"identity_evidence":"current_catalog_exact_symbol_isin_eq",
                           "identity_reference_sha256":None,"identity_reference_first_observed_utc":None})
    return output
