"""Read-only execution sensitivity from existing verified historical depth."""
import argparse
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import uuid
from datetime import date

from scripts.audit_banknifty_underlying import read_saved_report
from workstation_api import advanced_options, banknifty_execution_matrix as matrix, service


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--shared-root",type=Path,default=service.ROOT)
    p.add_argument("--underlying-report",type=Path,required=True)
    p.add_argument("--sessions",type=int,default=5)
    p.add_argument("--capital",type=float,default=100000.)
    sizes=p.add_mutually_exclusive_group()
    sizes.add_argument("--lots",type=int)
    sizes.add_argument("--max-lots",type=int)
    p.add_argument("--risk-budget",type=float,help="Explicit modeled maximum loss per candidate position (INR)")
    p.add_argument("--slippage-bps",type=float,default=matrix.SLIPPAGE)
    args=p.parse_args()
    if not 1<=args.sessions<=10:p.error("Choose 1–10 sessions")
    if (args.risk_budget is None)!=(args.max_lots is None):
        p.error("Use --max-lots and --risk-budget together, or --lots for fixed-lot research")
    lots=args.max_lots if args.max_lots is not None else args.lots if args.lots is not None else 1
    root=args.shared_root.resolve();service.DATA=root/"data"
    source=read_saved_report(args.underlying_report)
    dates=sorted(d for d in set(source["calendar"]["regular_expected_dates"]) if date.fromisoformat(d).weekday()<5)[-args.sessions:]
    if not dates:p.error("No saved observed regular weekday dates")
    with closing(advanced_options._read_database()) as db:
        db.execute("BEGIN")
        report=matrix.run(db,dates,capital=args.capital,lots=lots,slippage=args.slippage_bps,risk_budget=args.risk_budget,
                          progress=lambda x:print(x,flush=True))
    report["underlying_report_sha256"]=sha256(args.underlying_report.read_bytes()).hexdigest()
    out=root/"results"/("banknifty_execution_matrix_"+uuid.uuid4().hex+".json")
    out.parent.mkdir(parents=True,exist_ok=True)
    with out.open("x",encoding="utf-8") as f:json.dump(report,f,indent=2,allow_nan=False)
    compact={k:report[k] for k in ("state","dates","capital_inr","fixed_lots","fixed_total_fee_per_leg_side_inr",
                                  "decision_states","selected_decisions","scenario_count","complete_scenarios",
                                  "sizing_mode","max_lots","max_modeled_loss_per_position_inr","selected_lot_counts_by_candidate")}
    compact["scenario_states"]={}
    for case in report["cases"]:
        state=case["result"]["state"]
        compact["scenario_states"][state]=compact["scenario_states"].get(state,0)+1
    compact["one_minute_matched_by_kind"]={k:report["summary"][k] for k in report["summary"] if k.endswith(":1m")}
    print("EXECUTION MATRIX "+json.dumps(compact,indent=2),flush=True)
    print("REPORT "+str(out),flush=True)


if __name__=="__main__":main()
