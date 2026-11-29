"""Reviewed monthly NSE Indices constituent PDF evidence.

The exact original PDF/ZIP bytes remain local and immutable. Date of the
snapshot is not proof of first publication. Without separately reviewed
publication evidence, only the local observation time is usable. The report
is a monthly snapshot, not daily index weights.
"""
import base64
import calendar
from datetime import date,datetime,timedelta,timezone
from decimal import Decimal,InvalidOperation
from functools import lru_cache
from io import BytesIO
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import uuid
from zipfile import ZipFile,BadZipFile
from . import banknifty_research_weights as w,banknifty_constituents as bank

MAX_RAW=8*1024*1024
MAX_PDF=2*1024*1024
MAX_RECEIPT=12*1024*1024
MAX_RECEIPTS=150
VERSION="nifty_bank_monthly_constituent_pdf_v1"
MONTHS={calendar.month_abbr[i]:i for i in range(1,13)}
LONG_MONTHS={calendar.month_name[i]:i for i in range(1,13)}
ARCHIVE=re.compile(r"indices_data([A-Z][a-z]{2})([0-9]{4})[.]zip")
PDF=re.compile(r"NIFTY_Bank_([A-Z][a-z]{2})([0-9]{4})[.]pdf")
HASH=re.compile(r"[0-9a-f]{64}")


def _folder():
    root=w.folder()/"pdf"
    if root.is_symlink():raise ValueError("Unsafe PDF weight archive directory")
    return root


def _month(name,pattern):
    m=pattern.fullmatch(name)
    if not m or m[1] not in MONTHS:raise ValueError("Unsupported original Nifty Bank monthly report filename")
    return int(m[2]),MONTHS[m[1]],m[1]


def _pdf_bytes(name,raw):
    if not 0<len(raw)<=MAX_RAW:raise ValueError("Original report outside safe size bounds")
    if name.endswith(".pdf"):
        year,month,_=_month(name,PDF);pdf_name=name;pdf=raw
    else:
        year,month,abbr=_month(name,ARCHIVE)
        pdf_name=f"NIFTY_Bank_{abbr}{year}.pdf"
        try:
            with ZipFile(BytesIO(raw)) as z:
                entries=z.infolist()
                if not 1<=len(entries)<=80:raise ValueError("Unsupported monthly archive member count")
                seen=set();selected=None;total=0
                for e in entries:
                    if (Path(e.filename).name!=e.filename or "\\" in e.filename
                            or e.filename.startswith(".") or e.is_dir()
                            or stat.S_IFMT(e.external_attr>>16)==stat.S_IFLNK
                            or e.filename.casefold() in seen):
                        raise ValueError("Unsafe or duplicate monthly archive member")
                    seen.add(e.filename.casefold());total+=e.file_size
                    if total>80*1024*1024 or e.file_size>max(1,e.compress_size)*200:
                        raise ValueError("Monthly archive exceeds safe expansion bounds")
                    if e.filename==pdf_name:selected=e
                if selected is None or not 0<selected.file_size<=MAX_PDF:
                    raise ValueError("Expected exact NIFTY Bank PDF in monthly archive")
                pdf=z.read(selected)
                if len(pdf)!=selected.file_size:raise ValueError("PDF archive member size mismatch")
        except (BadZipFile,RuntimeError,NotImplementedError) as exc:
            raise ValueError("Invalid or unsupported original monthly ZIP") from exc
    if not 0<len(pdf)<=MAX_PDF or not pdf.startswith(b"%PDF-"):
        raise ValueError("Expected a bounded original PDF")
    return pdf,pdf_name,year,month


def extract_text(pdf):
    # Local Poppler, no network and no OCR or unreviewed guessed rows.
    executable=shutil.which("pdftotext")
    if not executable:raise ValueError("Install poppler-utils (pdftotext) to read monthly PDF reports")
    try:
        p=subprocess.run([executable,"-layout","-","-"],input=pdf,stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE,timeout=20,check=True)
    except (subprocess.SubprocessError,OSError) as exc:
        raise ValueError("Original monthly PDF text extraction failed") from exc
    if not 0<len(p.stdout)<=250000:raise ValueError("Monthly PDF text outside safe bounds")
    return p.stdout.decode("utf-8")


def _decimal(text,*,maximum):
    if not re.fullmatch(r"(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:[.][0-9]+)?",text):
        raise ValueError("Unrecognized numeric field in monthly constituent table")
    try:n=Decimal(text.replace(",",""))
    except InvalidOperation as exc:raise ValueError("Invalid constituent number") from exc
    if not n.is_finite() or not 0<n<=maximum:raise ValueError("Invalid constituent number")
    return n


def parse_text(text,year,month):
    """Accept the observed six-column NSE report layout; fail on unknown layout."""
    lines=[x.strip() for x in text.splitlines() if x.strip()]
    if len(lines)>1000 or lines.count("Constituents of NIFTY Bank")!=1:
        raise ValueError("Expected a single Nifty Bank constituent table")
    title=lines.index("Constituents of NIFTY Bank")
    if title+4>=len(lines):raise ValueError("Incomplete monthly report")
    m=re.fullmatch(r"([A-Za-z]+) ([0-9]{1,2}), ([0-9]{4})",lines[title+1])
    if not m or m[1] not in LONG_MONTHS:raise ValueError("Snapshot date not found in monthly report")
    day=date(int(m[3]),LONG_MONTHS[m[1]],int(m[2]))
    if (day.year,day.month)!=(year,month):raise ValueError("PDF snapshot month differs from filename")
    header=" ".join(lines[title+2:title+5])
    if not all(x in header for x in ("Symbol","Security Name","Industry","Close Price","Index Mcap","Weightage","(%)")):
        raise ValueError("Unknown monthly constituent table headers")
    rows={};total=Decimal(0);disclaimer=False
    for line in lines[title+5:]:
        if line.startswith("Disclaimer:"):
            disclaimer=True;break
        fields=re.split(r"\s{2,}",line)
        if len(fields)!=6:raise ValueError("Unrecognized/wrapped monthly constituent row; review PDF layout")
        symbol,name,industry,close,mcap,weight=fields
        if not bank.SYMBOL.fullmatch(symbol) or symbol in rows or not name or not industry:
            raise ValueError("Invalid or duplicate constituent symbol")
        v=_decimal(weight,maximum=100);total+=v
        rows[symbol]={"security_name":name,"industry":industry,
                      "close_price":float(_decimal(close,maximum=10**8)),
                      "index_mcap_crore":float(_decimal(mcap,maximum=10**12)),
                      "weight_pct":float(v)}
        if len(rows)>bank.MAX_MEMBERS:raise ValueError("Too many constituent rows")
    if not disclaimer or not 5<=len(rows)<=bank.MAX_MEMBERS or abs(total-Decimal(100))>Decimal("0.1"):
        raise ValueError("Incomplete monthly Nifty Bank snapshot; require full weight total near 100")
    return day,rows


@lru_cache(maxsize=8)
def _parse(name,raw):
    pdf,pdf_name,year,month=_pdf_bytes(name,raw)
    day,rows=parse_text(extract_text(pdf),year,month)
    return day,rows,pdf_name,w.digest(pdf)


def _availability(day,observed,published_at,evidence_url):
    if observed.tzinfo is None or day>observed.astimezone(w.IST).date():
        raise ValueError("Invalid snapshot observation time")
    if published_at is None and evidence_url is None:
        return observed,"local_reviewed_observation"
    if not published_at or not evidence_url:raise ValueError("Publication time and evidence URL must be supplied together")
    w.official_url(evidence_url)
    pubday,available=w.publication(published_at)
    if not day<=pubday<=observed.astimezone(w.IST).date():
        raise ValueError("Invalid first-publication date")
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}",published_at) and available>observed:
        raise ValueError("First publication is after observation")
    return available,"reviewed_publication"


def _key(source_sha,published_at,evidence_url):
    return w.digest(w.canonical({"version":VERSION,"original_sha256":source_sha,
                                 "published_at":published_at,"publication_evidence_url":evidence_url}))


def _record(name,raw,source_url,observed,published_at,evidence_url):
    w.official_url(source_url)
    day,rows,pdf_name,pdf_sha=_parse(name,raw)
    available,basis=_availability(day,observed,published_at,evidence_url)
    # Closing snapshot cannot be used before the next calendar day, even
    # if a precise first-publication time on the snapshot day is provided.
    return {"version":VERSION,"snapshot_date":day.isoformat(),
            "effective_date":(day+timedelta(days=1)).isoformat(),
            "published_at":published_at,"publication_evidence_url":evidence_url,
            "available_at":available.isoformat(),"availability_basis":basis,
            "retrieved_at":observed.isoformat(),"source_url":source_url,
            "original_filename":name,"original_sha256":w.digest(raw),
            "pdf_member":pdf_name,"source_pdf_sha256":pdf_sha,
            "weights_pct":{s:v["weight_pct"] for s,v in rows.items()},
            "constituent_rows":rows,"reviewed":True,
            "independent_authenticity_certified":False,
            "historical_publication_time_verified":False,
            "weight_granularity":"monthly_snapshot_not_exact_daily"}


def _read(path,now):
    if path.is_symlink() or not path.is_file() or not 0<path.stat().st_size<=MAX_RECEIPT or not HASH.fullmatch(path.stem):
        raise ValueError("Unsafe monthly weight receipt")
    value=json.loads(path.read_text(encoding="utf-8"))
    raw=base64.b64decode(value.pop("original_b64"),validate=True)
    saved=value.pop("receipt_sha256")
    if w.digest(w.canonical(value))!=saved:raise ValueError("Monthly weight receipt checksum mismatch")
    observed=datetime.fromisoformat(value["retrieved_at"])
    if observed.tzinfo is None or observed>now:raise ValueError("Invalid stored observation time")
    expected=_record(value["original_filename"],raw,value["source_url"],observed,value["published_at"],value["publication_evidence_url"])
    if expected!=value or _key(value["original_sha256"],value["published_at"],value["publication_evidence_url"])!=path.stem:
        raise ValueError("Monthly weight original/normalized evidence mismatch")
    return {**value,"receipt_sha256":saved}


def import_file(path,source_url,*,confirmed=False,published_at=None,publication_evidence_url=None,now=None):
    if confirmed is not True:raise ValueError("Explicitly review authorized local source and any publication evidence")
    now=now or datetime.now(timezone.utc)
    path=Path(path).expanduser().absolute()
    if path.is_symlink() or path.parent.is_symlink() or not path.is_file() or not 0<path.stat().st_size<=MAX_RAW:
        raise ValueError("Choose a bounded original local PDF or ZIP")
    raw=path.read_bytes()
    value=_record(path.name,raw,source_url,now,published_at,publication_evidence_url)
    key=_key(value["original_sha256"],published_at,publication_evidence_url)
    root=_folder();root.mkdir(parents=True,exist_ok=True)
    dest=root/(key+".json")
    if dest.exists() or dest.is_symlink():return _read(dest,now)
    if len(list(root.glob("*.json")))>=MAX_RECEIPTS:raise ValueError("Monthly weight receipt bound exceeded")
    envelope={**value,"receipt_sha256":w.digest(w.canonical(value)),"original_b64":base64.b64encode(raw).decode("ascii")}
    tmp=root/("."+uuid.uuid4().hex+".tmp")
    try:
        with tmp.open("x",encoding="utf-8") as f:
            os.fchmod(f.fileno(),0o600);json.dump(envelope,f,allow_nan=False,separators=(",",":"))
            f.flush();os.fsync(f.fileno())
        try:os.link(tmp,dest)
        except FileExistsError:pass
    finally:tmp.unlink(missing_ok=True)
    return _read(dest,now)


def load(*,now=None):
    now=now or datetime.now(timezone.utc);root=_folder()
    if not root.exists():return [],{}
    if not root.is_dir():raise ValueError("Invalid monthly weight receipt directory")
    paths=sorted(root.glob("*.json"))
    if len(paths)>MAX_RECEIPTS:raise ValueError("Monthly weight receipt bound exceeded")
    records=[];rejected={}
    for p in paths:
        try:records.append(_read(p,now))
        except (ValueError,OSError,TypeError,KeyError,OverflowError,AttributeError) as exc:
            rejected["pdf/"+p.name]=str(exc)[:180]
    return records,rejected
