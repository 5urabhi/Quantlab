"""Explain saved quote replay coverage and attach retrospective regime labels."""
import argparse
from contextlib import closing
from datetime import date,timedelta
from hashlib import sha256
import json
from pathlib import Path
import uuid

from scripts.audit_banknifty_underlying import read_saved_report
from workstation_api import advanced_options, banknifty_execution_coverage as coverage
from workstation_api import historical_alpha as h, service


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--shared-root",type=Path,default=service.ROOT)
    p.add_argument("--underlying-report",type=Path,required=True)
    p.add_argument("--execution-report",type=Path,required=True)
    args=p.parse_args()
    root=args.shared_root.resolve();service.DATA=root/"data"
    if not service.DATA.is_dir():p.error("Shared data directory unavailable")
    audit=read_saved_report(args.underlying_report)
    digest=sha256(args.underlying_report.read_bytes()).hexdigest()
    path=args.execution_report
    if path.is_symlink() or not path.is_file() or not 0<path.stat().st_size<=64*1024*1024:
        p.error("Choose bounded original execution report")
    raw=path.read_bytes();matrix=json.loads(raw)
    coverage.validate(matrix)
    if matrix["underlying_report_sha256"]!=digest:
        p.error("Execution and underlying audit receipt hashes differ")
    regular=audit["calendar"]["regular_expected_dates"]
    if not set(matrix["dates"])<=set(regular):
        p.error("Matrix dates outside saved regular evidence")
    start=date.fromisoformat(matrix["dates"][0])-timedelta(days=45)
    stop=date.fromisoformat(matrix["dates"][-1])+timedelta(days=1)
    print("VERIFYING SAVED INDEX MINUTES FOR REGIME CONTEXT",flush=True)
    index,hashes,rejected=h.shared_index_sources(start,stop,[h.MAX_TOTAL])
    with closing(advanced_options._read_database()) as db:
        db.execute("BEGIN")
        report=coverage.run(db,matrix,index,regular,progress=lambda x:print(x,flush=True))
    report.update(underlying_report_sha256=digest,execution_report_sha256=sha256(raw).hexdigest(),
                  regime_index_source_hashes=hashes,regime_index_rejected_receipts=rejected)
    dest=root/"results"/("banknifty_execution_coverage_"+uuid.uuid4().hex+".json")
    dest.parent.mkdir(parents=True,exist_ok=True)
    with dest.open("x",encoding="utf-8") as f:json.dump(report,f,indent=2,allow_nan=False)
    cohort=report["regime_action_cohort"]
    print("EXECUTION COVERAGE "+json.dumps({
        "source_scenarios":report["source_scenarios"],"source_complete_scenarios":report["source_complete_scenarios"],
        "source_state_counts":report["source_state_counts"],
        "missing_windows":report["missing_window_diagnostics"]["by_stage"],
        "regime_counts":cohort["regime_counts"],
        "matched_hold_delay_support":cohort["matched_hold_delay_support"],
        "rl_training_ready":False},indent=2),flush=True)
    print("REPORT "+str(dest),flush=True)


if __name__=="__main__":main()
