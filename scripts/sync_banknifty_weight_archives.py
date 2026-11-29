"""Batch import authorized monthly BankNIFTY originals; optional permission-based acquisition."""
import argparse
import csv
from datetime import datetime,timedelta,timezone
import json
from pathlib import Path
import uuid
from workstation_api import banknifty_weight_sync as sync,banknifty_research_weights as w,service

def main():
    local=datetime.now(timezone.utc).astimezone(w.IST).date()
    end=local.replace(day=1)-timedelta(days=1)
    n=end.year*12+end.month-1-59
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--from-month",default=f"{n//12:04d}-{n%12+1:02d}")
    p.add_argument("--through-month",default=end.strftime("%Y-%m"))
    p.add_argument("--directory",type=Path,default=sync.inbox())
    p.add_argument("--confirm-reviewed",action="store_true")
    p.add_argument("--download-authorized",action="store_true")
    p.add_argument("--confirm-written-consent",action="store_true")
    p.add_argument("--permission-reference",help="Nonsecret reference to written permission or licensed access")
    g=p.add_mutually_exclusive_group()
    g.add_argument("--enable-inbox",action="store_true")
    g.add_argument("--status",action="store_true")
    g.add_argument("--publication-template",type=Path)
    a=p.parse_args()
    if a.enable_inbox:
        if a.download_authorized:p.error("Inbox maintenance is local-only")
        print("AUTHORIZED LOCAL INBOX",sync.enable_inbox(confirmed=a.confirm_reviewed));return
    if a.publication_template:
        if a.download_authorized:p.error("Template mode is local-only")
        with a.publication_template.open("x",encoding="utf-8",newline="") as f:csv.writer(f).writerow(sync.PUBLICATION_FIELDS)
        print("TEMPLATE",a.publication_template);return
    if a.status:
        if a.download_authorized:p.error("Status mode is read-only")
        r,audit=w.load();result=sync.inventory(r,sync.month_keys(a.from_month,a.through_month));result["audit"]=audit
    else:
        result=sync.sync(a.directory,a.from_month,a.through_month,confirmed=a.confirm_reviewed,
                         download_authorized=a.download_authorized,written_consent=a.confirm_written_consent,
                         permission_reference=a.permission_reference,progress=lambda s:print(s,flush=True))
    print("WEIGHT ARCHIVE COVERAGE",json.dumps({k:v for k,v in result.items() if k!="months"},indent=2))
    dest=service.ROOT/"results"/("banknifty_weight_sync_"+uuid.uuid4().hex+".json")
    dest.parent.mkdir(parents=True,exist_ok=True)
    with dest.open("x",encoding="utf-8") as f:json.dump(result,f,indent=2,allow_nan=False)
    print("REPORT",dest)

if __name__=="__main__":main()
