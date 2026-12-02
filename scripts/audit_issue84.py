"""Read-only acceptance checklist for issue #84, using one original verify-saved run.

This does not repair prices, request Dhan data, verify live entitlement or run
options policies. Never convert a source gap or local calculation into proof
of real market execution. Preserve original reports and their SHA-256 hashes.
"""
from __future__ import annotations

import argparse
import csv
from hashlib import sha256
import json
from pathlib import Path


def count(value):
    if isinstance(value,bool):
        raise ValueError("Invalid count")
    x=int(value)
    if x<0 or str(x)!=str(value).strip():
        raise ValueError("Invalid count")
    return x


def audit(summary,rows,depth):
    if any(summary.get(k)!=0 for k in ("broker_requests","broker_orders","market_source_file_edits")):
        raise ValueError("Expected read-only saved verification")
    if depth.get("read_only") is not True or depth.get("external_api_requests")!=0:
        raise ValueError("Expected read-only trading readiness")
    matches=[d for d in summary["datasets"] if d["dataset_id"]=="dhan_shared"]
    if len(matches)!=1:
        raise ValueError("Expected exactly one dhan_shared dataset summary")
    ds=matches[0]
    matrix=[r for r in rows if r["dataset_id"]=="dhan_shared"]
    if len(matrix)!=len({r["model_id"] for r in matrix}) or len(matrix)!=count(ds["total_observed_models"]):
        raise ValueError("Incomplete or duplicate observed model matrix")
    allowed={"observed_input_pass","blocked_input","software_fail"}
    if any(r["status"] not in allowed for r in matrix):
        raise ValueError("Unexpected observed model result")
    actual={state:sum(r["status"]==state for r in matrix) for state in allowed}
    for state,field in (("observed_input_pass","verified_calculations"),
                        ("blocked_input","missing_original_inputs"),
                        ("software_fail","software_failures")):
        if actual[state]!=count(ds[field]):
            raise ValueError("Summary and model matrix disagree")
    math_n=count(summary["mathematical_models"])
    math_pass=count(summary["math_pass"])
    math_fail=count(summary["math_fail"])
    if math_pass+math_fail!=math_n or math_n+len(matrix)!=count(summary["registered_models"]):
        raise ValueError("Registry count mismatch")
    h=[r for r in matrix if r["model_id"]=="heston_proxy"]
    if len(h)!=1:
        raise ValueError("Heston model result unavailable")
    h=h[0]
    minimum=count(h["minimum_returns"])
    preferred=count(h["preferred_returns"])
    if minimum<=0 or preferred<minimum:
        raise ValueError("Invalid Heston requirements")
    observed=count(h["observed_returns"]) if str(h.get("observed_returns","")).strip() else None
    gaps={"missing_minimum":max(0,minimum-observed) if observed is not None else None,
          "missing_to_target":max(0,preferred-observed) if observed is not None else None}
    for key,value in gaps.items():
        if value is not None and str(h.get(key,"")).strip() and count(h[key])!=value:
            raise ValueError("Heston gap counts do not reconcile")
    books=depth["saved_books"]
    checked=count(books["sample_checked"])
    valid=count(books["valid_sample_books"])
    partial=count(books["partial_sample_books"])
    invalid=count(books["invalid_sample_books"])
    reasons=books.get("invalid_reason_counts",{})
    reason_total=sum(count(x) for x in reasons.values())
    if checked!=valid+partial+invalid or reason_total!=invalid:
        raise ValueError("Saved depth receipt accounting mismatch")
    ce=count(books["valid_ce_books"])
    pe=count(books["valid_pe_books"])
    if ce+pe!=valid:
        raise ValueError("Valid CE/PE receipt accounting mismatch")
    checks={c["code"]:c["status"] for c in depth["checks"]}
    gates={
        "all_registered_models_executed":math_fail==0 and actual["blocked_input"]==0
            and actual["software_fail"]==0 and not ds.get("source_changed")
            and count(summary["software_fail"])==0 and count(summary["source_changed_count"])==0,
        "heston_minimum":observed is not None and observed>=minimum and h["status"]=="observed_input_pass",
        "heston_preferred_buffer":observed is not None and observed>=preferred and h["status"]=="observed_input_pass",
        "depth_sample_reason_counts_reconcile":True,
        "recent_full_depth_sample_no_invalid_or_partial":checked>0 and invalid==0 and partial==0 and ce>0 and pe>0,
        "banknifty_history":checks.get("banknifty_history")=="pass",
        "contract_master":checks.get("contract_master")=="pass",
        # CLI artifacts may not reflect the running API process's live
        # sockets. A separate contemporaneous live acceptance is mandatory.
        "fresh_live_depth_evidence":False,
        "historical_options_reversal_evidence":False,
        "independently_evaluated_options_policy":False}
    return {"issue":84,"state":"evidence_incomplete","close_ready":False,
        "checked_utc":summary["checked_utc"],"registered_models":summary["registered_models"],
        "mathematical_pass":math_pass,"observed_status_counts":actual,
        "heston":{"ticker":h.get("selected_ticker"),"status":h["status"],
                  "observed_returns":observed,"minimum_returns":minimum,
                  "preferred_returns":preferred,**gaps},
        "depth":{"sample_checked":checked,"valid_full":valid,"partial":partial,
                 "invalid":invalid,"invalid_reasons":reasons,"valid_ce":ce,"valid_pe":pe,
                 "reason_count_total":reason_total},
        "original_readiness_checks":checks,"gates":gates,
        "outstanding":[k for k,v in gates.items() if not v],
        "limitations":["This reads prior local artifacts, not the live Dhan connection.",
            "An audited recent sample is not a full historical integrity census.",
            "A missing Heston buffer is a source gap; no source file is edited.",
            "Actual live receipt evidence, dated options backtest and independently evaluated policy need separate evidence.",
            "No model promotion, fee certification or trading authorization."]}


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--report-dir",type=Path,required=True)
    a=p.parse_args()
    root=a.report_dir
    names=("FULL_SAVED_VERIFICATION.json","ALL_MODEL_RESULTS.csv","FULL_TRADING_READINESS.json")
    files={name:root/name for name in names}
    if any(not f.is_file() or f.is_symlink() for f in files.values()):
        p.error("Provide one complete original verify-saved output directory")
    payload={name:f.read_bytes() for name,f in files.items()}
    import io
    result=audit(json.loads(payload[names[0]]),
                 list(csv.DictReader(io.StringIO(payload[names[1]].decode("utf-8")))),
                 json.loads(payload[names[2]]))
    result["artifact_sha256"]={name:sha256(raw).hexdigest() for name,raw in payload.items()}
    print(json.dumps(result,indent=2,allow_nan=False))


if __name__=="__main__":
    main()
