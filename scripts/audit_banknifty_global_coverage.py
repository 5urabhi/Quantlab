"""Sample the V4 global context at fixed historical decision clocks, read-only."""
import argparse
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import uuid

from scripts.audit_banknifty_underlying import read_saved_report
from workstation_api import advanced_options, global_coverage_audit as audit, service


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--shared-root", type=Path, default=service.ROOT)
    p.add_argument("--underlying-report", type=Path, required=True)
    args = p.parse_args()
    root = args.shared_root.resolve()
    service.DATA = root / "data"
    if not service.DATA.is_dir():
        p.error("Shared data directory unavailable")
    source = read_saved_report(args.underlying_report)
    with closing(advanced_options._read_database()) as db:
        db.execute("BEGIN")
        report = audit.run(db, source, progress=lambda x: print(x, flush=True))
    report["underlying_report_sha256"] = sha256(args.underlying_report.read_bytes()).hexdigest()
    out = root / "results" / ("banknifty_global_coverage_" + uuid.uuid4().hex + ".json")
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("x", encoding="utf-8") as f:
        json.dump(report, f, indent=2, allow_nan=False)
    print("GLOBAL COVERAGE " + json.dumps(audit.compact(report), indent=2), flush=True)
    print("REPORT " + str(out), flush=True)
    return 2 if report["information_time_violations"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
