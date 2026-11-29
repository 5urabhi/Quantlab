"""Read-only audit of partial regular-grid index days and rejected option receipts."""
import argparse
from collections import Counter
from datetime import date,timedelta,datetime,timezone
import json
from pathlib import Path
import uuid
from workstation_api import service,market_patterns as mp,options_history_sync as sync
from workstation_api import historical_gap_registry as gaps


def inspect(start,stop,wings,today):
    result={"audit_utc":datetime.now(timezone.utc).isoformat(),
            "from_inclusive":start.isoformat(),"to_exclusive":stop.isoformat(),
            "provider_requests":0,"source_mutations":0,"indices":{}}
    for identity in ("INDEX:BANKNIFTY","INDEX:NIFTY50"):
        history=mp._history(identity,today)
        rows=[]
        for day,bars in sorted(history["days"].items()):
            if not start.isoformat()<=day<stop.isoformat() or not 0<len(bars)<mp.MINUTES:continue
            missing=sorted(set(range(mp.MINUTES))-set(bars))
            rows.append({"session":day,"weekday":date.fromisoformat(day).strftime("%A"),
                         "observed_minutes":len(bars),"first_slot":min(bars),"last_slot":max(bars),
                         "missing_regular_grid_slots":missing,
                         "reviewed_gap":bool(gaps.suppress_slots(identity,day,set(missing)))})
        result["indices"][identity]={"partial_observed_sessions":rows,
                                    "rejected_receipts":history["rejected_receipts"],
                                    "omitted_receipts":history["omitted_receipts"]}
    rejected=[];statistics={"empty_verified_receipts":0}
    _,reused,count=sync._saved_windows(start,stop,wings,statistics=statistics,rejections=rejected)
    result["options"]={"verified_in_scope":reused,"rejected_all_cache_files":count,
                       "rejected_reason_counts":dict(Counter(r["reason"] for r in rejected)),
                       "rejected_receipts":rejected,**statistics,
                       "warning":"Rejected files may be outside selected date/strike scope. Count alone does not establish missing usable option data. No deletion or replacement authorized."}
    return result


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--from-date",required=True)
    p.add_argument("--to-date",required=True,help="Exclusive end date")
    p.add_argument("--wings",type=int,default=10)
    a=p.parse_args()
    start=date.fromisoformat(a.from_date);stop=date.fromisoformat(a.to_date)
    today=sync.exp._ist_today()
    if not start<stop<=today or (stop-start).days>366 or not 0<=a.wings<=sync.MAX_NEAR_WINGS:
        p.error("Choose a completed historical window of at most 366 calendar days")
    result=inspect(start,stop,a.wings,today)
    output=service.ROOT/"results"/("maintenance_receipt_audit_"+uuid.uuid4().hex+".json")
    output.parent.mkdir(parents=True,exist_ok=True)
    with output.open("x",encoding="utf-8") as f:json.dump(result,f,indent=2,allow_nan=False)
    print("INDEX PARTIALS "+json.dumps({k:[{j:v for j,v in r.items() if j!="missing_regular_grid_slots"} for r in x["partial_observed_sessions"]] for k,x in result["indices"].items()}))
    print("OPTION RECEIPT REJECTIONS "+json.dumps({k:v for k,v in result["options"].items() if k!="rejected_receipts"}))
    print("REPORT "+str(output))

if __name__=="__main__":main()
