"""Import authorized NSE final cash bhavcopies; compare without price mutation."""
import argparse
from datetime import date,datetime,timedelta,timezone
import json
from pathlib import Path
import uuid
from workstation_api import banknifty_eod_reference as eod,banknifty_identity_reference as ids,service

def main():
    p=argparse.ArgumentParser(description=__doc__)
    sub=p.add_subparsers(dest="command",required=True)
    add=sub.add_parser("import",help="Preserve one reviewed local final CM UDiFF file")
    add.add_argument("file",type=Path)
    add.add_argument("--session",required=True)
    add.add_argument("--source-url",required=True)
    add.add_argument("--confirm-reviewed",action="store_true")
    master=sub.add_parser("import-dhan-master",help="Archive original detailed Dhan identity evidence without replacing compact master")
    master.add_argument("file",type=Path)
    master.add_argument("--confirm-reviewed",action="store_true")
    check=sub.add_parser("reconcile",help="Read-only source comparison")
    check.add_argument("--from-date",required=True)
    check.add_argument("--to-date",required=True,help="End exclusive")
    sub.add_parser("status",help="Recent 45 calendar days of reference availability")
    a=p.parse_args()
    if a.command=="import-dhan-master":
        r=ids.import_file(a.file,confirmed=a.confirm_reviewed)
        print(json.dumps({k:v for k,v in r.items() if k!="rows"}|{"bank_identities":len(r["rows"]),"identities":r["rows"]},indent=2))
        return
    if a.command=="import":
        r=eod.import_file(a.file,a.session,a.source_url,confirmed=a.confirm_reviewed)
        print(json.dumps({k:v for k,v in r.items() if k!="rows"}|{"bank_rows":len(r["rows"])},indent=2))
        return
    today=eod.completed_stop(datetime.now(timezone.utc))
    if a.command=="status":
        r,rejected=eod.load(today-timedelta(days=45),today)
        print(json.dumps({"valid_reference_versions":len(r),"rejected":rejected,"sessions":sorted({v["session"] for v in r}),
            "scope_days":45,"provider_requests":0,"price_mutations":0},indent=2));return
    start=date.fromisoformat(a.from_date);stop=date.fromisoformat(a.to_date)
    if stop>today:p.error("Use completed sessions only")
    r=eod.reconcile(start,stop)
    dest=service.ROOT/"results"/("nse_banknifty_eod_reconciliation_"+uuid.uuid4().hex+".json")
    dest.parent.mkdir(parents=True,exist_ok=True)
    with dest.open("x",encoding="utf-8") as f:json.dump(r,f,indent=2,allow_nan=False)
    print("NSE REFERENCE RECONCILIATION",json.dumps({k:v for k,v in r.items() if k not in ("sessions","rows")}))
    print("REPORT",dest)

if __name__=="__main__":main()
