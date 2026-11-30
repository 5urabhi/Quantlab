"""Run frozen sequential macro-action smoke tests on original local evidence."""
import argparse
from contextlib import closing
from datetime import date,timedelta
from hashlib import sha256
import json
from pathlib import Path
import uuid

from scripts.audit_banknifty_underlying import read_saved_report
from workstation_api import advanced_options, historical_alpha as h, service
from workstation_api import banknifty_sequential_research as seq


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--shared-root",type=Path,default=service.ROOT)
    p.add_argument("--underlying-report",type=Path,required=True)
    p.add_argument("--sessions",type=int,default=5)
    p.add_argument("--capital",type=float,default=100000.)
    p.add_argument("--session-loss-budget",type=float,required=True)
    p.add_argument("--risk-budget",type=float,required=True)
    p.add_argument("--max-lots",type=int,default=3)
    p.add_argument("--delay-ms",type=int,choices=seq.matrix.DELAYS,default=2000)
    p.add_argument("--hold-minutes",type=int,choices=seq.matrix.HOLDS,default=5)
    p.add_argument("--exit-mode",choices=("fixed",*seq.adaptive.MODES),default="fixed")
    p.add_argument("--stop-net",type=float)
    p.add_argument("--target-net",type=float)
    p.add_argument("--trail-net",type=float)
    p.add_argument("--liquidity-grace-seconds",type=int,default=20)
    a=p.parse_args()
    exit_config=None
    if a.exit_mode!="fixed":
        if any(v is None for v in (a.stop_net,a.target_net,a.trail_net)):
            p.error("Explicit --stop-net --target-net --trail-net are required for adaptive research")
        exit_config=seq.adaptive.validate({"exit_mode":a.exit_mode,"stop_net":a.stop_net,
            "target_net":a.target_net,"trail_net":a.trail_net,"liquidity_grace_seconds":a.liquidity_grace_seconds})
    elif any(v is not None for v in (a.stop_net,a.target_net,a.trail_net)):
        p.error("Exit marks require a non-fixed exit mode")
    if not 1<=a.sessions<=10:p.error("Choose 1–10 sessions")
    root=a.shared_root.resolve();service.DATA=root/"data"
    if not service.DATA.is_dir():p.error("Shared data directory unavailable")
    source=read_saved_report(a.underlying_report)
    regular=sorted(set(source["calendar"]["regular_expected_dates"]))
    dates=[d for d in regular if date.fromisoformat(d).weekday()<5][-a.sessions:]
    if not dates:p.error("No saved observed regular weekdays")
    print("VERIFYING ORIGINAL INDEX MINUTES",flush=True)
    index,hashes,rejected=h.shared_index_sources(date.fromisoformat(dates[0])-timedelta(days=45),
                                                date.fromisoformat(dates[-1])+timedelta(days=1),[h.MAX_TOTAL])
    with closing(advanced_options._read_database()) as db:
        db.execute("BEGIN")
        report=seq.run(db,index,dates,regular,capital=a.capital,session_loss_budget=a.session_loss_budget,
                       per_position_loss=a.risk_budget,max_lots=a.max_lots,delay_ms=a.delay_ms,
                       hold_minutes=a.hold_minutes,exit_config=exit_config,progress=lambda s:print(s,flush=True))
    report.update(underlying_report_sha256=sha256(a.underlying_report.read_bytes()).hexdigest(),
                  index_source_hashes=hashes,index_rejected_receipts=rejected)
    out=root/"results"/("banknifty_sequential_research_"+uuid.uuid4().hex+".json")
    out.parent.mkdir(parents=True,exist_ok=True)
    with out.open("x",encoding="utf-8") as f:json.dump(report,f,indent=2,allow_nan=False)
    print("SEQUENTIAL SUMMARY "+json.dumps({name:{k:v for k,v in x.items() if k!="episodes"}
                                           for name,x in report["policies"].items()},indent=2),flush=True)
    print("REPORT "+str(out),flush=True)


if __name__=="__main__":main()
