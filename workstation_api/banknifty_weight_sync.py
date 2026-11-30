"""Bounded monthly Nifty Bank archive sync.

Local imports require reviewed authorization. Network acquisition is an
explicit, separate operation requiring written permission; maintenance
never contacts NSE Indices. Filename patterns are candidate report URLs,
not a guarantee that an archive exists. No inferred publication dates.
"""
from collections import defaultdict
from datetime import date,datetime,timedelta,timezone
from pathlib import Path
import calendar
import csv
import json
import os
import re
import time
import uuid

import httpx
from . import banknifty_pdf_weights as pdf,banknifty_research_weights as weights,service,job_safety

ORIGIN="https://niftyindices.com/Indices_-_Market_Capitalisation_and_Weightage/"
MAX_MONTHS=72
MAX_LOCAL_ENTRIES=4000
PUBLICATION_FIELDS=("file","original_sha256","published_at","publication_evidence_url")
PERMISSION_NOTE="NSE Indices written consent or explicit licensed automated access covering these URLs is required."

def month_keys(first,last):
    def parse(s):
        if not re.fullmatch(r"\d{4}-\d{2}",s):raise ValueError("Use YYYY-MM month bounds")
        d=date.fromisoformat(s+"-01")
        return d.year*12+d.month-1
    a,b=parse(first),parse(last)
    if not 0<=b-a<MAX_MONTHS:raise ValueError("Choose 1-72 inclusive months")
    return [f"{x//12:04d}-{x%12+1:02d}" for x in range(a,b+1)]


def filename(month):
    y,m=map(int,month.split("-"))
    return f"indices_data{calendar.month_abbr[m]}{y}.zip"


def source_month(name):
    for pattern in (pdf.ARCHIVE,pdf.PDF):
        if pattern.fullmatch(name):
            y,m,_=pdf._month(name,pattern)
            return f"{y:04d}-{m:02d}"
    return None


def source_url(month):
    return ORIGIN+filename(month)


def _directory(path,*,create=False):
    p=Path(path).expanduser().absolute()
    if p.is_symlink() or p.parent.is_symlink():raise ValueError("Unsafe archive directory")
    if create:p.mkdir(parents=True,exist_ok=True)
    if not p.is_dir():raise ValueError("Archive directory missing")
    return p


def inbox():
    return weights.folder().parent/"authorized_weight_inbox"


def _files(root,months):
    result=defaultdict(list)
    for i,p in enumerate(root.iterdir(),1):
        if i>MAX_LOCAL_ENTRIES:raise ValueError("Too many directory entries; use dedicated monthly archive folder")
        month=source_month(p.name)
        if month in months:
            result[month].append(p)
    return {k:sorted(v) for k,v in result.items()}


def _signature(path):
    s=path.stat()
    return [s.st_dev,s.st_ino,s.st_size,s.st_mtime_ns,s.st_ctime_ns]


def _publications(root):
    path=root/"publication_evidence.csv"
    if not path.exists() and not path.is_symlink():return {}
    if path.is_symlink() or not path.is_file() or not 0<path.stat().st_size<=100000:
        raise ValueError("Unsafe publication evidence manifest")
    with path.open(encoding="utf-8-sig",newline="") as f:
        r=csv.DictReader(f)
        if tuple(r.fieldnames or ())!=PUBLICATION_FIELDS:raise ValueError("Publication manifest columns must match template")
        out={}
        for row in r:
            name=row.get("file","")
            if (None in row or not name or Path(name).name!=name or source_month(name) is None
                    or name in out or not pdf.HASH.fullmatch(row.get("original_sha256",""))
                    or len(out)>=MAX_MONTHS*2):
                raise ValueError("Invalid/duplicate publication evidence row")
            weights.publication(row["published_at"]);weights.official_url(row["publication_evidence_url"])
            out[name]=row
    return out


def inventory(records,months):
    by=defaultdict(list)
    for r in records:
        key=r["snapshot_date"][:7]
        if key in months:by[key].append(r)
    status={}
    for month in months:
        rows=by[month]
        if not rows:
            status[month]={"state":"missing","receipts":0};continue
        different=len({(r["snapshot_date"],weights.canonical(r["weights_pct"])) for r in rows})>1
        reviewed=any(r.get("availability_basis","reviewed_publication")=="reviewed_publication" for r in rows)
        status[month]={"state":"conflicting_snapshots" if different else "reviewed_publication" if reviewed else "observation_only",
                       "receipts":len(rows),"snapshot_dates":sorted({r["snapshot_date"] for r in rows})}
    return {"requested_months":len(months),
            "months_with_snapshots":sum(v["state"]!="missing" for v in status.values()),
            "missing_months":[m for m,v in status.items() if v["state"]=="missing"],
            "publication_supported_months":sum(v["state"]=="reviewed_publication" for v in status.values()),
            "observation_only_months":[m for m,v in status.items() if v["state"]=="observation_only"],
            "conflicting_months":[m for m,v in status.items() if v["state"]=="conflicting_snapshots"],
            "months":status}


def _download(client,month,root):
    target=root/filename(month)
    if target.exists() or target.is_symlink():return "already_local"
    tmp=root/("."+uuid.uuid4().hex+".pending")
    try:
        with client.stream("GET",source_url(month)) as response:
            if response.status_code==404:return "not_found"
            if response.status_code==429:return "rate_limited_stop"
            if response.status_code in (401,403):return "access_denied_stop"
            if response.status_code!=200:return "http_"+str(response.status_code)+"_stop"
            total=0
            with tmp.open("xb") as f:
                os.fchmod(f.fileno(),0o600)
                for chunk in response.iter_bytes(chunk_size=65536):
                    total+=len(chunk)
                    if total>pdf.MAX_RAW:raise ValueError("Original archive exceeded safe size bound")
                    f.write(chunk)
                f.flush();os.fsync(f.fileno())
        # Preserve a bounded original ZIP even when the old report layout
        # needs manual parser review. Never accept an HTML challenge page.
        with tmp.open("rb") as f:magic=f.read(4)
        if magic!=b"PK\x03\x04":return "not_a_zip_stop"
        try:os.link(tmp,target)
        except FileExistsError:return "already_local"
        return "downloaded"
    finally:
        tmp.unlink(missing_ok=True)


def sync(directory,first,last,*,confirmed=False,download_authorized=False,
         written_consent=False,permission_reference=None,progress=print,client=None,pace=time.sleep,
         should_stop=lambda:False):
    if confirmed is not True:raise ValueError("Confirm reviewed authorized local archive use")
    if download_authorized and (written_consent is not True or not isinstance(permission_reference,str)
                                or not permission_reference.strip() or len(permission_reference)>200
                                or permission_reference.strip().casefold() in {"your_permission_reference","permission_reference","placeholder","your_permission_here"}):
        raise ValueError(PERMISSION_NOTE)
    months=month_keys(first,last)
    now=datetime.now(timezone.utc)
    if months[-1]>now.astimezone(weights.IST).strftime("%Y-%m"):
        raise ValueError("Future archive months are not supported")
    root=_directory(directory,create=True)
    publications=_publications(root)
    records,prior_audit=weights.load()
    known={ (r.get("original_sha256"),r.get("published_at"),r.get("publication_evidence_url")) for r in records if r.get("version")==pdf.VERSION }
    local=_files(root,months);downloaded={};requests=0;imported=[];reused=[];errors={}
    # Existing saved receipts or local originals are never downloaded again.
    existing=inventory(records,months)
    if download_authorized:
        owned=client is None
        if owned:client=httpx.Client(timeout=30,follow_redirects=False,headers={"User-Agent":"QuantLab-authorized-archive-sync/1.0"})
        try:
            for month in existing["missing_months"]:
                if should_stop():break
                if month in local:continue
                if requests:pace(1.5)
                progress("AUTHORIZED ARCHIVE "+month)
                requests+=1
                try:state=_download(client,month,root)
                except (httpx.HTTPError,OSError,ValueError) as exc:
                    state="request_or_validation_error_stop"
                    errors[month]=job_safety.scrub(exc)[:160]
                downloaded[month]=state
                if state.endswith("_stop"):break
        finally:
            if owned:client.close()
        local=_files(root,months)
    for month in months:
        if should_stop():break
        for path in local.get(month,[]):
            if should_stop():break
            try:
                if path.is_symlink() or not path.is_file() or not 0<path.stat().st_size<=pdf.MAX_RAW:
                    raise ValueError("Unsafe or oversized original report")
                before=_signature(path);raw=path.read_bytes();digest=weights.digest(raw)
                if _signature(path)!=before:raise ValueError("Original changed during reading")
                evidence=publications.get(path.name)
                if evidence and digest!=evidence["original_sha256"]:
                    raise ValueError("Publication evidence refers to different original bytes")
                pub=evidence["published_at"] if evidence else None
                url=evidence["publication_evidence_url"] if evidence else None
                key=(digest,pub,url)
                if key in known:
                    reused.append(path.name);continue
                progress("IMPORT "+path.name)
                # Immutable staged bytes prevent the source file being replaced
                # between evidence hash checking and the receipt parser.
                import tempfile
                with tempfile.TemporaryDirectory(dir=root) as staging:
                    staged=Path(staging)/path.name;staged.write_bytes(raw)
                    row=pdf.import_file(staged,source_url(month),confirmed=True,
                                        published_at=pub,publication_evidence_url=url)
                records.append(row);known.add(key);imported.append(path.name)
            except (ValueError,OSError,KeyError,TypeError,OverflowError,AttributeError) as exc:
                errors[path.name]=job_safety.scrub(exc)[:180]
    coverage=inventory(records,months)
    return {"state":"partial" if errors or coverage["missing_months"] or coverage["conflicting_months"] or any(v.endswith("_stop") for v in downloaded.values()) else "archives_present",
            **coverage,"imports":imported,"reused_originals":reused,"errors":errors,
            "prior_rejected_receipts":prior_audit.get("rejected",{}),
            "network_requests":requests,"download_results":downloaded,
            "written_permission_asserted":bool(download_authorized and written_consent),
            "publication_evidence_not_inferred":True,"exact_daily_weights":False,"trade_qualified":False,
            "price_mutations":0}


def enable_inbox(*,confirmed=False):
    if confirmed is not True:raise ValueError("Confirm only authorized original reports and reviewed publication evidence will be placed in the inbox")
    root=_directory(inbox(),create=True)
    marker=root/".authorized_local_import.json"
    if marker.is_symlink():raise ValueError("Unsafe inbox authorization marker")
    if not marker.exists():
        with marker.open("x",encoding="utf-8") as f:
            os.fchmod(f.fileno(),0o600);json.dump({"reviewed_local_import":True,"network_enabled":False},f)
    return root


def maintenance_summary(state,now,*,progress=None,should_stop=lambda:False):
    """Only process changed authorized inbox files during off-hours."""
    root=inbox();marker=root/".authorized_local_import.json"
    if not marker.exists() and not marker.is_symlink():return {"state":"local_inbox_not_enabled","network_requests":0}
    root=_directory(root)
    if marker.is_symlink() or not marker.is_file() or marker.stat().st_size>1024 or json.loads(marker.read_text())!={"reviewed_local_import":True,"network_enabled":False}:
        raise ValueError("Invalid local inbox authorization")
    local=now.astimezone(weights.IST)
    end=local.date().replace(day=1)-timedelta(days=1)
    first_index=end.year*12+end.month-1-59
    first=f"{first_index//12:04d}-{first_index%12+1:02d}";last=end.strftime("%Y-%m")
    months=month_keys(first,last)
    files=_files(root,months);fingerprint={}
    for paths in files.values():
        for p in paths:
            if p.is_symlink() or not p.is_file():fingerprint[p.name]=["unsafe"]
            else:fingerprint[p.name]=_signature(p)
    pub=root/"publication_evidence.csv"
    if pub.exists() or pub.is_symlink():
        fingerprint[pub.name]=["unsafe"] if pub.is_symlink() or not pub.is_file() else _signature(pub)
    # Changes to the original weight receipt archive also invalidate the
    # checkpoint. Never silently certify unchanged but deleted receipts.
    archive=pdf._folder()
    if archive.is_dir():
        for p in sorted(archive.glob("*.json")):
            fingerprint["receipt/"+p.name]=["unsafe"] if p.is_symlink() or not p.is_file() else _signature(p)
    key=weights.digest(weights.canonical({"months":months,"files":fingerprint}))
    prior=state.get("monthly_weight_inbox_checkpoint",{})
    if prior.get("fingerprint")==key:
        return {**prior["summary"],"scan_reused":True,"network_requests":0}
    report=sync(root,first,last,confirmed=True,progress=progress or (lambda _:None),should_stop=should_stop)
    summary={k:report[k] for k in ("state","requested_months","months_with_snapshots","missing_months","publication_supported_months","observation_only_months","conflicting_months","errors","network_requests","price_mutations")}
    if not should_stop():
        # Newly imported receipt signatures must be included on the next
        # pass; a single extra scan is safe and subsequent passes reuse it.
        state["monthly_weight_inbox_checkpoint"]={"fingerprint":key,"summary":summary}
    return summary
