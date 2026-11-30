"""One local reference acquisition/coverage command; no new training or orders."""
import argparse
import csv
from collections import defaultdict
from datetime import date,datetime,timedelta,timezone
import json
from pathlib import Path
import uuid
from workstation_api import service,banknifty_aux_reference as aux,banknifty_calendar_reference as cal
from workstation_api import banknifty_research_weights as w,banknifty_weight_sync as sync
from workstation_api import banknifty_eod_reference as cash,global_market_archive as global_data

def calendar_observations(report,source,calendar,auxiliary):
    """Use the old session CSV as diagnostic evidence only; no raw rescan."""
    pending=set(calendar["remaining_unclassified_weekdays"])
    daily=set(auxiliary["daily_index_observed_dates"])
    conflicts=set(auxiliary["daily_index_conflicting_dates"])
    slots=defaultdict(dict)
    csv_name=report.get("session_csv")
    state="not_available"
    if isinstance(csv_name,str) and Path(csv_name).name==csv_name:
        path=source.parent/csv_name
        if path.is_file() and not path.is_symlink() and path.stat().st_size<=128*1024*1024:
            with path.open(encoding="utf-8-sig",newline="") as f:
                for i,row in enumerate(csv.DictReader(f),1):
                    if i>200000:raise ValueError("Saved session CSV row bound exceeded")
                    day=row["session"];identity=row["identity"]
                    if day in pending and identity.startswith("INDEX:"):
                        if identity in slots[day]:raise ValueError("Duplicate saved index session row")
                        value=row.get("observed_slots","")
                        n=int(value) if value else None
                        if n is not None and not 0<=n<=375:raise ValueError("Invalid saved index slot count")
                        slots[day][identity]=n
            state="saved_session_csv_read_not_fresh"
    rows=[]
    for day in sorted(pending):
        known=slots.get(day,{})
        target=known.get("INDEX:BANKNIFTY")
        active=day in daily
        status=("official_daily_versions_conflict_review" if day in conflicts else
                "daily_index_activity_confirmed_minutes_require_review" if active else
                "saved_index_activity_partial_calendar_review" if any((n or 0)>0 for n in known.values()) else
                "no_positive_daily_or_saved_minute_evidence")
        rows.append({"date":day,"state":status,"saved_target_slots":target,
                     "saved_observed_index_slots":known,"reviewed_daily_index_present":active})
    return {"saved_session_csv":state,"rows":rows,"positive_daily_evidence_dates":sum(r["reviewed_daily_index_present"] for r in rows),
            "unclassified_dates_with_saved_minute_activity":sum(any((n or 0)>0 for n in r["saved_observed_index_slots"].values()) for r in rows),
            "calendar_certified":False,"note":"Daily OHLC demonstrates index activity, not exact session hours. Absence is not proof of closure."}


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--shared-root",type=Path,default=service.ROOT)
    p.add_argument("--underlying-report",type=Path)
    p.add_argument("--fo-directory",type=Path)
    p.add_argument("--action-csv",type=Path,action="append",default=[])
    p.add_argument("--index-csv",type=Path,action="append",default=[],help="Original named NIFTY Bank historical OHLC export")
    p.add_argument("--index-directory",type=Path,help="Batch intake all original annual index CSVs in dedicated directory")
    p.add_argument("--action-directory",type=Path,help="Batch intake all original annual corporate-action CSVs in dedicated directory")
    p.add_argument("--fo-manifest",type=Path,help="Write exact missing observed-session FO archive candidates; no requests")
    p.add_argument("--confirm-reviewed",action="store_true")
    p.add_argument("--global-inventory",action="store_true",help="Optional read-only SQL inventory")
    a=p.parse_args()
    root=a.shared_root.resolve();service.DATA=root/"data"
    if not service.DATA.is_dir():p.error("Original shared data directory unavailable")
    if (a.fo_directory or a.action_csv or a.index_csv or a.index_directory or a.action_directory) and not a.confirm_reviewed:p.error("Imports require --confirm-reviewed")
    if a.fo_manifest and (not a.underlying_report or a.fo_manifest.exists() or a.fo_manifest.is_symlink()):
        p.error("Choose a new FO manifest path and supply an underlying audit")
    imports=[];errors={}
    if a.fo_directory:
        directory=a.fo_directory.expanduser().absolute()
        if directory.is_symlink() or not directory.is_dir():p.error("Unsafe FO source directory")
        for path in sorted(directory.iterdir()):
            if aux.FO.fullmatch(path.name):
                imports.append((path,"fo"))
    imports.extend((path,"actions") for path in a.action_csv)
    imports.extend((path,"index_daily") for path in a.index_csv)
    for directory,kind in ((a.index_directory,"index_daily"),(a.action_directory,"actions")):
        if directory is None:continue
        directory=directory.expanduser().absolute()
        if directory.is_symlink() or directory.parent.is_symlink() or not directory.is_dir():
            p.error("Choose dedicated original CSV source directory")
        for i,path in enumerate(sorted(directory.iterdir()),1):
            if i>1000:p.error("Use a bounded dedicated original CSV directory")
            if path.suffix.lower()==".csv":
                imports.append((path,kind))
    imports=list(dict.fromkeys(imports))
    if len(imports)>366:p.error("Process no more than 366 original reference files per command")
    saved=[]
    for path,kind in imports:
        try:
            v=aux.import_file(path,kind,confirmed=True)
            saved.append({"file":path.name,"kind":kind,"receipt_sha256":v["receipt_sha256"],
                         "rows":len(v["normalized"]["rows"])})
            print("IMPORTED",path.name,flush=True)
        except (ValueError,OSError,KeyError,TypeError,OverflowError) as exc:errors[path.name]=str(exc)[:160]
    records,audit=w.load();months=sync.month_keys("2021-11","2026-10")
    result={"weight_coverage":sync.inventory(records,months),"weight_receipt_audit":audit,
            "auxiliary":aux.inventory(),"imports":saved,"import_errors":errors,"price_mutations":0,"provider_requests":0,
            "training_started":False,"trade_qualified":False,
            "source_plan":{"fo_example":"https://nsearchives.nseindia.com/content/fo/BhavCopy_NSE_FO_0_0_0_20261127_F_0000.csv.zip",
                           "fo_reports":aux.URL_FO,"corporate_actions":aux.URL_ACTION,
                           "corporate_actions_scope":"Equity CSV; historical date filters; retain unmodified export",
                           "daily_index_source":aux.URL_INDEX,
                           "calendar_sources":sorted({r["source_url"] for r in cal.exceptions().values()}),
                           "weight_publication_evidence":"Separately reviewed first-publication evidence; no fabricated historical availability"}}
    end=datetime.now(timezone.utc).astimezone(w.IST).date()
    refs,rejected=cash.load(end-timedelta(days=45),end)
    result["cash_reference"]={"recent_sessions":sorted({r["session"] for r in refs}),"versions":len(refs),"rejected":rejected}
    if a.underlying_report:
        path=a.underlying_report.expanduser().absolute()
        if path.is_symlink() or not path.is_file() or path.stat().st_size>64*1024*1024:p.error("Use bounded saved underlying audit JSON")
        raw=path.read_bytes();old=json.loads(raw)
        result["calendar"]=cal.review_saved_calendar(old)
        result["calendar"]["source_report_sha256"]=w.digest(raw)
        result["calendar_observations"]=calendar_observations(old,path,result["calendar"],result["auxiliary"])
        result["global_saved_audit"]=old.get("global",{})
        result["saved_audit_is_not_fresh"]=True
        regular=set(old["calendar"]["regular_expected_dates"])
        fo_dates=set(result["auxiliary"]["fo_reference_by_session"])
        first=max(date.fromisoformat(old["to_exclusive"])-timedelta(days=365),date(2024,7,8)).isoformat()
        needed=sorted(d for d in regular if d>=first)
        result["fo_reference_coverage"]={"observed_regular_sessions_in_scope":len(needed),
               "missing_sessions":[d for d in needed if d not in fo_dates],
               "matched_sessions":sum(d in fo_dates for d in needed),"calendar_certified":False}
        if a.fo_manifest:
            with a.fo_manifest.open("x",encoding="utf-8",newline="") as f:
                writer=csv.writer(f);writer.writerow(["session","filename","candidate_source_url"])
                for day in result["fo_reference_coverage"]["missing_sessions"]:
                    name="BhavCopy_NSE_FO_0_0_0_"+day.replace("-","")+"_F_0000.csv.zip"
                    writer.writerow([day,name,"https://nsearchives.nseindia.com/content/fo/"+name])
            print("FO SOURCE PLAN",a.fo_manifest,flush=True)
    if a.global_inventory:result["global_inventory"]=global_data.inventory()
    dest=root/"results"/("banknifty_reference_inventory_"+uuid.uuid4().hex+".json")
    dest.parent.mkdir(parents=True,exist_ok=True)
    with dest.open("x",encoding="utf-8") as f:json.dump(result,f,indent=2,allow_nan=False)
    summary={"weights":{k:result["weight_coverage"][k] for k in ("requested_months","months_with_snapshots","publication_supported_months","conflicting_months")},
             "auxiliary":{k:result["auxiliary"][k] for k in ("fo_sessions","fo_versions","action_receipts","distinct_bank_action_rows","daily_index_receipts","rejected")},
             "cash_reference":result["cash_reference"],"imports":saved,"errors":errors}
    if "calendar" in result:
        summary["calendar"]=result["calendar"]["classifications"]
        summary["remaining_unclassified_weekdays"]=result["calendar"]["remaining_unclassified_weekdays"]
        summary["calendar_observations"]={k:v for k,v in result["calendar_observations"].items() if k!="rows"}
        summary["fo_reference_coverage"]={k:v for k,v in result["fo_reference_coverage"].items() if k!="missing_sessions"}
    print("REFERENCE INVENTORY",json.dumps(summary,indent=2),flush=True)
    print("REPORT",dest,flush=True)

if __name__=="__main__":main()
