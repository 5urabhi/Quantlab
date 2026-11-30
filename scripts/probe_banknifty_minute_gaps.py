"""Probe previously unresolved BankNIFTY minute gaps without promoting prices."""
import argparse
import json
from pathlib import Path
import uuid
from dotenv import load_dotenv
from workstation_api import service,banknifty_minute_gap_probe as probe

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--shared-root",type=Path,default=service.ROOT)
    p.add_argument("--underlying-report",type=Path,required=True)
    p.add_argument("--download",action="store_true")
    p.add_argument("--confirm-reviewed",action="store_true")
    a=p.parse_args()
    if a.download and not a.confirm_reviewed:p.error("Confirm authorized Dhan read-only use")
    root=a.shared_root.resolve();service.DATA=root/"data"
    if not service.DATA.is_dir():p.error("Shared data directory unavailable")
    load_dotenv(root/".env",override=False)
    path=a.underlying_report.expanduser().absolute()
    if path.is_symlink() or not path.is_file() or path.stat().st_size>64*1024*1024:
        p.error("Choose bounded saved underlying audit")
    audit=json.loads(path.read_text(encoding="utf-8"))
    r=probe.run(audit,download=a.download,progress=lambda s:print(s,flush=True))
    out=root/"results"/("banknifty_minute_gap_probe_"+uuid.uuid4().hex+".json")
    out.parent.mkdir(parents=True,exist_ok=True)
    with out.open("x",encoding="utf-8") as f:json.dump(r,f,indent=2,allow_nan=False)
    print("PROBE SUMMARY",json.dumps({"state":r["state"],"provider_requests":r["provider_requests"],
                                         **r["summary"],"windows":r["windows"],"promoted":False},indent=2),flush=True)
    print("REPORT",out,flush=True)
    return 0 if r["state"]=="all_eligible_dates_compared" else 2

if __name__=="__main__":raise SystemExit(main())
