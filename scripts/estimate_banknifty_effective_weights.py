"""Read-only CPU-only causal constituent exposure experiment on verified sources."""
import argparse
from datetime import date,timedelta
import json
from pathlib import Path
import uuid
import numpy as np
from workstation_api import service,historical_alpha as h,intraday_parquet as pq,dhan_checkpoint as cp
from workstation_api import banknifty_forecast_features as f,nse_session_policy as policy
from workstation_api import banknifty_weight_estimation as e,banknifty_research_weights as w

def run(root,source,progress=print):
    service.DATA=root/"data"
    if not service.DATA.is_dir():raise ValueError("Original shared data directory unavailable")
    if source.is_symlink() or not source.is_file() or source.stat().st_size>64*1024*1024:
        raise ValueError("Require bounded saved underlying audit")
    raw=source.read_bytes();report=json.loads(raw)
    start=date.fromisoformat(report["from_inclusive"]);stop=date.fromisoformat(report["to_exclusive"])
    if not 0<(stop-start).days<=2000:raise ValueError("Use at most five years of audited source scope")
    days=sorted(set(report["calendar"]["regular_expected_dates"]))
    if not days or any(not start.isoformat()<=day<stop.isoformat() for day in days):
        raise ValueError("Saved regular dates outside audit scope")
    membership,_,rejected,conflicts,_=f.resolve_membership(days,start,stop)
    ids=sorted({k for v in membership.values() for k in v.values()})
    if len(ids)>32:raise ValueError("Bounded bank research universe exceeded")
    # Read verified sources sequentially and release each original minute
    # dictionary; retain only a small disjoint-return grid in memory.
    budget=[h.MAX_TOTAL]
    progress("VERIFY index originals")
    index,hashes,failures=h.shared_index_sources(start,stop,budget)
    grid=np.vstack([e.block_returns(index.get(day)) for day in days]);del index
    assets={};sources={};errors={}
    for n,identity in enumerate(ids,1):
        progress(f"VERIFY bank {n}/{len(ids)} {identity}")
        try:
            p,sidecar=pq._raw(identity)
            before=cp._read_receipt(sidecar,identity=identity,interval=1)
            bars=h._read_file(p,before["sha256"],start,stop,budget,before["rows"])
            if cp._read_receipt(sidecar,identity=identity,interval=1)!=before or cp.digest(p)!=before["sha256"]:
                raise ValueError("Original bank source changed during estimation")
            assets[identity]=np.vstack([e.block_returns(bars.get(day),policy.cash_bank_minutes(day,identity)) for day in days])
            sources[identity]=before["sha256"]
        except (OSError,ValueError,KeyError,TypeError,OverflowError) as exc:errors[identity]=str(exc)[:180]
        finally:
            if "bars" in locals():del bars
    progress("FIT strictly prior-session constrained estimates")
    estimates,skipped=e.estimate(days,membership,grid,assets)
    records,audit=w.load()
    comparison=e.compare_month_ends(estimates,records)
    return {"version":e.VERSION,"from_inclusive":start.isoformat(),"to_exclusive":stop.isoformat(),
            "source_audit_sha256":w.digest(raw),"index_source_hashes":hashes,"index_source_failures":failures,
            "bank_source_hashes":sources,"bank_source_failures":errors,"membership_conflicts":conflicts,
            "membership_rejected_batches":rejected,"eligible_regular_dates":len(days),
            "estimated_dates":len(estimates),"skipped":skipped,"weights":estimates,
            "monthly_reference_audit":audit,"monthly_reference_comparison":comparison,
            "historical_receipt_time_certified":False,"official_weight":False,"price_mutations":0,
            "used_in_training":False,"provider_requests":0,"trade_qualified":False}

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--shared-root",type=Path,default=service.ROOT)
    p.add_argument("--underlying-report",type=Path,required=True)
    a=p.parse_args();root=a.shared_root.resolve()
    report=run(root,a.underlying_report,lambda s:print(s,flush=True))
    dest=root/"results"/("banknifty_effective_weights_"+uuid.uuid4().hex+".json")
    dest.parent.mkdir(parents=True,exist_ok=True)
    with dest.open("x",encoding="utf-8") as f:json.dump(report,f,indent=2,allow_nan=False)
    print("WEIGHT ESTIMATION",json.dumps({k:report[k] for k in ("eligible_regular_dates","estimated_dates","skipped","bank_source_failures","membership_conflicts")},indent=2))
    print("MONTH END COMPARISON",json.dumps({k:v for k,v in report["monthly_reference_comparison"].items() if k!="comparisons"},indent=2))
    print("REPORT",dest)

if __name__=="__main__":main()
