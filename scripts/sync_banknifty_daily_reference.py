"""Automatic five-year BankNIFTY daily OHLC intake using existing Dhan access."""
import argparse
from datetime import date
import json
from pathlib import Path
import uuid
from dotenv import load_dotenv
from workstation_api import service,banknifty_dhan_daily_reference as daily

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--shared-root",type=Path,default=service.ROOT)
    p.add_argument("--underlying-report",type=Path,required=True)
    p.add_argument("--download",action="store_true")
    p.add_argument("--confirm-reviewed",action="store_true")
    a=p.parse_args()
    if a.download and not a.confirm_reviewed:p.error("Confirm authorized Dhan data use")
    root=a.shared_root.resolve();service.DATA=root/"data"
    if not service.DATA.is_dir():p.error("Shared data directory unavailable")
    load_dotenv(root/".env",override=False)
    path=a.underlying_report.expanduser().absolute()
    if path.is_symlink() or not path.is_file() or path.stat().st_size>64*1024*1024:p.error("Choose bounded saved underlying audit")
    audit=json.loads(path.read_text(encoding="utf-8"))
    result=daily.sync(date.fromisoformat(audit["from_inclusive"]),date.fromisoformat(audit["to_exclusive"]),
                      download=a.download,progress=lambda s:print(s,flush=True))
    result["calendar_comparison"]=daily.compare_audit(result,audit)
    dest=root/"results"/("banknifty_dhan_daily_reference_"+uuid.uuid4().hex+".json")
    dest.parent.mkdir(parents=True,exist_ok=True)
    with dest.open("x",encoding="utf-8") as f:json.dump(result,f,indent=2,allow_nan=False)
    print("BROKER DAILY REFERENCE",json.dumps({k:v for k,v in result.items() if k!="rows"},indent=2),flush=True)
    print("REPORT",dest,flush=True)
    return 0 if result["state"]=="complete_requested_windows" else 2

if __name__=="__main__":raise SystemExit(main())
