"""Local reviewed NSE F&O and corporate-action reference receipts.

No network, broker mutations, guessed contract quantities or historical
announcement times. Exchange originals stay separate from Dhan inputs.
"""
import base64
from collections import Counter,defaultdict
import csv
from datetime import date,datetime,timezone
from decimal import Decimal,InvalidOperation
import io
import json
import os
from pathlib import Path
import re
import uuid
from . import service,banknifty_research_weights as w,nse_source_automation as intake
from . import nse_session_policy as policy,banknifty_eod_reference as cash

MAX_RAW=16*1024*1024
MAX_RECEIPT=32*1024*1024
MAX_ROWS=200000
MAX_FILES=4000
VERSION="banknifty_aux_reference_v1"
FO=re.compile(r"BhavCopy_NSE_FO_0_0_0_([0-9]{8})_F_0000[.]csv(?:[.]zip)?")
HEX=re.compile(r"[a-f0-9]{64}")
BANKS=set(policy.BANK_CAS_SYMBOLS)
FO_FIELDS={"TradDt","Sgmt","Src","FinInstrmTp","FinInstrmId","TckrSymb","XpryDt",
           "FininstrmActlXpryDt","StrkPric","OptnTp","OpnPric","HghPric","LwPric","ClsPric",
           "SttlmPric","OpnIntrst","ChngInOpnIntrst","TtlTradgVol","NewBrdLotQty"}
ACTION_FIELDS={"SYMBOL","SERIES","PURPOSE","EX-DATE"}
URL_FO="https://www.nseindia.com/all-reports-derivatives"
URL_ACTION="https://www.nseindia.com/companies-listing/corporate-filings-actions"
URL_INDEX="https://www.niftyindices.com/reports/historical-data"

def folder():
    p=service.DATA/"nse"/"banknifty_aux_reference"
    if any(x.is_symlink() for x in (service.DATA,p.parent,p)):raise ValueError("Unsafe auxiliary reference path")
    return p

def _date(value):
    d=date.fromisoformat(value)
    if d.isoformat()!=value:raise ValueError("Require exact ISO date")
    return d

def _number(value,*,integer=False,signed=False,required=False):
    value=value.strip()
    if not value:
        if required:raise ValueError("Required exchange field is missing")
        return None
    try:n=Decimal(value)
    except InvalidOperation as exc:raise ValueError("Invalid exchange numeric field") from exc
    if not n.is_finite() or abs(n)>Decimal("1000000000000000") or (not signed and n<0):
        raise ValueError("Invalid exchange numeric field")
    if integer:
        if n!=n.to_integral_value():raise ValueError("Expected integral exchange quantity")
        return int(n)
    return float(n)

def _reader(raw,*,uppercase=False):
    if not raw or len(raw)>40*1024*1024:raise ValueError("Invalid extracted CSV size")
    r=csv.DictReader(io.StringIO(raw.decode("utf-8-sig"),newline=""))
    fields=r.fieldnames or []
    if uppercase:
        fields=[x.strip().upper() for x in fields];r.fieldnames=fields
    if len(set(fields))!=len(fields):raise ValueError("Ambiguous exchange CSV headers")
    return r,set(fields)

def parse_fo(raw,name):
    m=FO.fullmatch(name)
    if not m:raise ValueError("Require original final FO UDiFF filename")
    day=datetime.strptime(m[1],"%Y%m%d").date()
    if day<date(2024,7,8):raise ValueError("Legacy FO format not supported")
    if name.endswith(".zip"):
        contents=intake._entries_in_zip(raw)
        if len(contents)!=1 or contents[0][0]!=name[:-4]:raise ValueError("Unexpected final FO archive member")
        raw=contents[0][1]
    r,headers=_reader(raw)
    if not FO_FIELDS.issubset(headers):raise ValueError("Unrecognized final FO schema")
    rows={};tokens=set()
    for i,row in enumerate(r,1):
        if i>MAX_ROWS or None in row or any(row.get(k) is None for k in FO_FIELDS):
            raise ValueError("Malformed or oversized FO report")
        if row["TradDt"].strip()!=day.isoformat() or row["Sgmt"].strip()!="FO" or row["Src"].strip()!="NSE":
            raise ValueError("Wrong FO trade date, segment or source")
        if row["TckrSymb"].strip()!="BANKNIFTY":continue
        typ=row["FinInstrmTp"].strip()
        if typ not in ("IDO","IDF"):raise ValueError("Unexpected BANKNIFTY instrument type")
        token=row["FinInstrmId"].strip()
        if not token.isdigit() or token in tokens:raise ValueError("Missing or duplicate exchange contract identifier")
        tokens.add(token)
        nominal=_date(row["XpryDt"].strip())
        actual=_date(row["FininstrmActlXpryDt"].strip()) if row["FininstrmActlXpryDt"].strip() else None
        expiry=actual or nominal
        if expiry<day:raise ValueError("Contract expiry precedes report session")
        strike=_number(row["StrkPric"]);side=row["OptnTp"].strip()
        if typ=="IDO" and (side not in ("CE","PE") or strike is None or strike<=0):
            raise ValueError("Invalid option descriptor")
        if typ=="IDF" and (side or strike not in (None,0)):raise ValueError("Invalid futures descriptor")
        key="|".join((typ,expiry.isoformat(),str(strike) if typ=="IDO" else "",side))
        if key in rows:raise ValueError("Ambiguous BANKNIFTY contract descriptor")
        lot=_number(row["NewBrdLotQty"],integer=True)
        if lot is not None and lot<=0:raise ValueError("Invalid reported lot quantity")
        values={k:_number(row[v]) for k,v in {"open":"OpnPric","high":"HghPric","low":"LwPric","close":"ClsPric","settlement":"SttlmPric"}.items()}
        values.update(exchange_contract_id=token,instrument_type=typ,underlying="BANKNIFTY",
                      nominal_expiry=nominal.isoformat(),actual_expiry=actual.isoformat() if actual else None,
                      reported_expiry=expiry.isoformat(),strike=strike if typ=="IDO" else None,
                      option_type=side or None,reported_lot_quantity=lot,
                      reported_volume=_number(row["TtlTradgVol"],integer=True),
                      reported_open_interest=_number(row["OpnIntrst"],integer=True),
                      reported_change_oi=_number(row["ChngInOpnIntrst"],integer=True,signed=True))
        rows[key]=values
    if not rows:raise ValueError("No exact BANKNIFTY contracts in original report")
    return {"session":day.isoformat(),"rows":rows,"units":"original_exchange_report_units_no_conversion",
            "settlement_is_not_executable_price":True}

def parse_actions(raw):
    r,headers=_reader(raw,uppercase=True)
    if not ACTION_FIELDS.issubset(headers):raise ValueError("Unrecognized NSE corporate-action export schema")
    rows=[];seen=set();unresolved=[]
    for i,row in enumerate(r,1):
        if i>MAX_ROWS or None in row or any(row.get(k) is None for k in ACTION_FIELDS):
            raise ValueError("Malformed or oversized action report")
        symbol=row["SYMBOL"].strip();series=row["SERIES"].strip()
        if symbol not in BANKS or series!="EQ":continue
        purpose=row["PURPOSE"].strip()
        raw_day=row["EX-DATE"].strip()
        if not purpose or len(purpose)>2000:raise ValueError("Missing or oversized action description")
        try:
            d=_date(raw_day) if re.fullmatch(r"\d{4}-\d{2}-\d{2}",raw_day) else datetime.strptime(raw_day,"%d-%b-%Y").date()
        except ValueError:
            unresolved.append({"symbol":symbol,"series":series,"purpose":purpose,"raw_ex_date":raw_day})
            continue
        key=(symbol,d.isoformat(),purpose)
        if key in seen:continue
        seen.add(key)
        lower=purpose.casefold()
        tags=[name for name,terms in {"dividend":("dividend",),"split":("split","sub-division","subdivision"),
                  "bonus":("bonus",),"rights":("rights",),"merger_or_scheme":("merger","amalgamation","scheme","demerger")}.items()
              if any(x in lower for x in terms)]
        rows.append({"symbol":symbol,"series":series,"ex_date":d.isoformat(),"purpose":purpose,
                     "candidate_event_types":tags,"announcement_time":None,"economic_terms_verified":False})
    return {"rows":sorted(rows,key=lambda x:(x["ex_date"],x["symbol"],x["purpose"])),
            "unresolved_rows":unresolved,"event_completeness_certified":False,
            "price_adjustment_authorized":False,"historical_announcement_times_verified":False}

def parse_index_daily(raw):
    """Original historical daily NIFTY Bank OHLC; not a minute-session calendar."""
    r,headers=_reader(raw,uppercase=True)
    if not {"INDEX NAME","DATE","OPEN","HIGH","LOW","CLOSE"}.issubset(headers):
        raise ValueError("Expected named Nifty Bank historical Index Name, Date, Open, High, Low, Close export")
    rows={}
    for i,row in enumerate(r,1):
        if i>10000 or None in row or any(row.get(k) is None for k in ("INDEX NAME","DATE","OPEN","HIGH","LOW","CLOSE")):
            raise ValueError("Malformed or oversized daily index export")
        if row["INDEX NAME"].strip().casefold()!="nifty bank":
            raise ValueError("Export only the exact NIFTY Bank price index")
        stamp=row["DATE"].strip()
        day=(_date(stamp) if re.fullmatch(r"\d{4}-\d{2}-\d{2}",stamp)
             else datetime.strptime(stamp,"%d-%b-%Y").date()).isoformat()
        if day in rows:raise ValueError("Duplicate historical index date")
        values={k.lower():_number(row[k].strip().replace(",",""),required=True) for k in ("OPEN","HIGH","LOW","CLOSE")}
        if min(values.values())<=0 or values["low"]>min(values["open"],values["close"]) or values["high"]<max(values["open"],values["close"],values["low"]):
            raise ValueError("Invalid daily index OHLC")
        rows[day]=values
    if not rows:raise ValueError("Empty historical index export")
    return {"rows":rows,"index":"NIFTY BANK","calendar_certified":False,
            "daily_observation_does_not_certify_session_length":True}


def _normalize(kind,name,raw,observed):
    if not 0<len(raw)<=MAX_RAW:raise ValueError("Original exchange file outside size bounds")
    if kind=="fo":
        v=parse_fo(raw,name)
        if _date(v["session"])>=cash.completed_stop(observed):raise ValueError("Incomplete session")
        return v
    if kind=="index_daily":
        if not name.lower().endswith(".csv"):raise ValueError("Require original historical index CSV")
        v=parse_index_daily(raw)
        if any(_date(day)>=cash.completed_stop(observed) for day in v["rows"]):
            raise ValueError("Daily index report contains an incomplete or future date")
        return v
    if kind=="actions":
        if not name.lower().endswith(".csv"):raise ValueError("Require original corporate action CSV export")
        return parse_actions(raw)
    raise ValueError("Unknown auxiliary reference kind")

def _key(kind,digest):
    return w.digest(w.canonical({"kind":kind,"original_sha256":digest,"version":VERSION}))

def _read(path,now):
    if path.is_symlink() or not path.is_file() or not 0<path.stat().st_size<=MAX_RECEIPT or not HEX.fullmatch(path.stem):
        raise ValueError("Unsafe auxiliary receipt")
    item=json.loads(path.read_text(encoding="utf-8"))
    raw=base64.b64decode(item.pop("original_b64"),validate=True)
    digest=item.pop("receipt_sha256");observed=datetime.fromisoformat(item["first_observed_utc"])
    if (item["version"]!=VERSION or item["reviewed_authorized"] is not True or observed.tzinfo is None
            or observed>now or digest!=w.digest(w.canonical(item)) or item["original_sha256"]!=w.digest(raw)
            or path.stem!=_key(item["kind"],item["original_sha256"])):
        raise ValueError("Auxiliary receipt integrity failure")
    w.official_url(item["source_url"])
    if _normalize(item["kind"],item["original_filename"],raw,observed)!=item["normalized"]:
        raise ValueError("Auxiliary normalized evidence mismatch")
    return {**item,"receipt_sha256":digest}

def import_file(path,kind,*,confirmed=False,now=None):
    if confirmed is not True:raise ValueError("Confirm authorized original local export")
    now=now or datetime.now(timezone.utc)
    if now.tzinfo is None:raise ValueError("Need timezone-aware observation")
    p=Path(path).expanduser().absolute()
    if p.is_symlink() or p.parent.is_symlink() or not p.is_file() or not 0<p.stat().st_size<=MAX_RAW:
        raise ValueError("Unsafe original auxiliary export")
    raw=p.read_bytes()
    data=_normalize(kind,p.name,raw,now)
    sha=w.digest(raw);root=folder();root.mkdir(parents=True,exist_ok=True)
    target=root/(_key(kind,sha)+".json")
    if target.exists() or target.is_symlink():return _read(target,now)
    if len(list(root.glob("*.json")))>=MAX_FILES:raise ValueError("Auxiliary archive bound exceeded")
    item={"version":VERSION,"kind":kind,"original_filename":p.name,"original_sha256":sha,
          "first_observed_utc":now.astimezone(timezone.utc).isoformat(),"reviewed_authorized":True,
          "source_url":{"fo":URL_FO,"actions":URL_ACTION,"index_daily":URL_INDEX}[kind],"normalized":data,
          "independent_authenticity_certified":False}
    envelope={**item,"receipt_sha256":w.digest(w.canonical(item)),"original_b64":base64.b64encode(raw).decode("ascii")}
    tmp=root/("."+uuid.uuid4().hex+".tmp")
    try:
        with tmp.open("x",encoding="utf-8") as f:
            os.fchmod(f.fileno(),0o600);json.dump(envelope,f,separators=(",",":"),allow_nan=False);f.flush();os.fsync(f.fileno())
        if tmp.stat().st_size>MAX_RECEIPT:raise ValueError("Auxiliary receipt exceeds safe size")
        try:os.link(tmp,target)
        except FileExistsError:pass
    finally:tmp.unlink(missing_ok=True)
    return _read(target,now)

def inventory(*,now=None):
    now=now or datetime.now(timezone.utc);root=folder()
    groups=defaultdict(list);actions=set();rejected={};unresolved=0;action_receipts=0
    index_receipts=0;index_versions=defaultdict(list)
    paths=sorted(root.glob("*.json")) if root.is_dir() else []
    if len(paths)>MAX_FILES:raise ValueError("Auxiliary archive scan bound exceeded")
    for p in paths:
        try:
            row=_read(p,now);v=row["normalized"]
            if row["kind"]=="fo":
                groups[v["session"]].append({"receipt_sha256":row["receipt_sha256"],"contract_count":len(v["rows"]),
                     "first_observed_utc":row["first_observed_utc"],
                     "normalized_sha256":w.digest(w.canonical(v)),
                     "reported_lot_quantities":sorted({x["reported_lot_quantity"] for x in v["rows"].values() if x["reported_lot_quantity"] is not None}),
                     "actual_expiry_rows":sum(x["actual_expiry"] is not None for x in v["rows"].values())})
            elif row["kind"]=="index_daily":
                index_receipts+=1
                for day,values in v["rows"].items():
                    index_versions[day].append({"ohlc":values,"receipt_sha256":row["receipt_sha256"]})
            else:
                action_receipts+=1;unresolved+=len(v["unresolved_rows"])
                actions.update((x["symbol"],x["ex_date"],x["purpose"]) for x in v["rows"])
        except (ValueError,OSError,TypeError,KeyError,AttributeError,OverflowError) as exc:
            rejected[p.name]=str(exc)[:160]
    index_conflicts=[day for day,versions in index_versions.items()
                     if len({w.canonical(v["ohlc"]) for v in versions})>1]
    return {"daily_index_receipts":index_receipts,
            "daily_index_observed_dates":sorted(set(index_versions)-set(index_conflicts)),
            "daily_index_conflicting_dates":sorted(index_conflicts),
            "daily_index_versions":dict(sorted(index_versions.items())),
            "fo_sessions":len(groups),"fo_versions":sum(map(len,groups.values())),
            "fo_reference_by_session":dict(sorted(groups.items())),
            "fo_sessions_with_version_differences":[k for k,v in groups.items() if len({x["normalized_sha256"] for x in v})>1],
            "action_receipts":action_receipts,"distinct_bank_action_rows":len(actions),
            "action_counts_by_symbol":dict(Counter(x[0] for x in actions)),
            "unresolved_action_rows":unresolved,"rejected":rejected,"event_completeness_certified":False,
            "historical_publication_verified":False,"fo_vs_intraday_reconciled":False,"price_mutations":0,"provider_requests":0}
