"""One local reference acquisition/coverage command; no new training or orders."""
import argparse
from datetime import date,datetime,timedelta,timezone
import json
from pathlib import Path
import uuid
from workstation_api import service,banknifty_aux_reference as aux,banknifty_calendar_reference as cal
from workstation_api import banknifty_research_weights as w,banknifty_weight_sync as sync
from workstation_api import banknifty_eod_reference as cash,global_market_archive as global_data

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--shared-root",type=Path,default=service.ROOT)
    p.add_argument("--underlying-report",type=Path)
    p.add_argument("--fo-directory",type=Path)
    p.add_argument("--action-csv",type=Path,action="append",default=[])
    p.add_argument("--confirm-reviewed",action="store_true")
    p.add_argument("--global-inventory",action="store_true",help="Optional read-only SQL inventory")
    a=p.parse_args()
    root=a.shared_root.resolve();service.DATA=root/"data"
    if not service.DATA.is_dir():p.error("Original shared data directory unavailable")
    if (a.fo_directory or a.action_csv) and not a.confirm_reviewed:p.error("Imports require --confirm-reviewed")
    imports=[];errors={}
    if a.fo_directory:
        directory=a.fo_directory.expanduser().absolute()
        if directory.is_symlink() or not directory.is_dir():p.error("Unsafe FO source directory")
        for path in sorted(directory.iterdir()):
            if aux.FO.fullmatch(path.name):
                imports.append((path,"fo"))
    imports.extend((path,"actions") for path in a.action_csv)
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
        result["global_saved_audit"]=old.get("global",{})
        result["saved_audit_is_not_fresh"]=True
        regular=set(old["calendar"]["regular_expected_dates"])
        fo_dates=set(result["auxiliary"]["fo_reference_by_session"])
        first=max(date.fromisoformat(old["to_exclusive"])-timedelta(days=365),date(2024,7,8)).isoformat()
        needed=sorted(d for d in regular if d>=first)
        result["fo_reference_coverage"]={"observed_regular_sessions_in_scope":len(needed),
               "missing_sessions":[d for d in needed if d not in fo_dates],
               "matched_sessions":sum(d in fo_dates for d in needed),"calendar_certified":False}
    if a.global_inventory:result["global_inventory"]=global_data.inventory()
    dest=root/"results"/("banknifty_reference_inventory_"+uuid.uuid4().hex+".json")
    dest.parent.mkdir(parents=True,exist_ok=True)
    with dest.open("x",encoding="utf-8") as f:json.dump(result,f,indent=2,allow_nan=False)
    summary={"weights":{k:result["weight_coverage"][k] for k in ("requested_months","months_with_snapshots","publication_supported_months","conflicting_months")},
             "auxiliary":{k:result["auxiliary"][k] for k in ("fo_sessions","fo_versions","action_receipts","distinct_bank_action_rows","rejected")},
             "cash_reference":result["cash_reference"],"imports":saved,"errors":errors}
    if "calendar" in result:
        summary["calendar"]=result["calendar"]["classifications"]
        summary["remaining_unclassified_weekdays"]=result["calendar"]["remaining_unclassified_weekdays"]
        summary["fo_reference_coverage"]={k:v for k,v in result["fo_reference_coverage"].items() if k!="missing_sessions"}
    print("REFERENCE INVENTORY",json.dumps(summary,indent=2),flush=True)
    print("REPORT",dest,flush=True)

if __name__=="__main__":main()
