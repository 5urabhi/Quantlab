"""Read-only paired comparison of immutable V4 evaluation predictions.

No model selection using evaluation, no model promotion, no trading returns.
Scores are equal-day Brier losses on identical material outcome rows.
"""
import argparse
from collections import defaultdict
import csv
import json
import math
from pathlib import Path
from statistics import mean
from scripts import benchmark_market_direction_v4 as v4

KEY=("session","decision_utc","entry_reference_utc","exit_reference_utc","horizon")
MAX_ROWS=500_000

def truth(value):
    if value=="True":return True
    if value=="False":return False
    raise ValueError("Expected explicit observed/material flag")

def predictions(path):
    out={}
    with path.open(newline="",encoding="utf-8") as f:
        for i,row in enumerate(csv.DictReader(f)):
            if i>=MAX_ROWS:raise ValueError("Prediction row bound exceeded")
            key=tuple(row[x] for x in KEY)
            if key in out:raise ValueError("Duplicate evaluation prediction identity")
            observed=truth(row["outcome_observed"])
            material=truth(row["material_move"]) if observed else False
            actual=int(row["actual_class"]) if observed else None
            ret=float(row["actual_return_bps"]) if observed else None
            calibrated=float(row["conditional_up_probability"])
            raw=float(row["raw_conditional_up_probability"])
            if (not all(math.isfinite(p) and 0<=p<=1 for p in (calibrated,raw)) or
                (observed and (actual not in (-1,0,1) or not math.isfinite(ret))) or
                (material and actual==0)):
                raise ValueError("Invalid probability/outcome")
            out[key]=(observed,material,actual,ret,calibrated,raw)
    return out

def pair(old,new):
    common=set(old)&set(new);by=defaultdict(lambda:defaultdict(list));excluded=0
    for key in sorted(common):
        a,b=old[key],new[key]
        if a[:3]!=b[:3] or (a[0] and not math.isclose(a[3],b[3],rel_tol=1e-8,abs_tol=1e-6)):
            raise ValueError("Changed observed outcomes on shared evaluation row: "+str(key))
        if not (a[0] and a[1]):excluded+=1;continue
        y=float(a[2]==1)
        by[key[-1]][key[0]].append(((a[4]-y)**2,(b[4]-y)**2,(a[5]-y)**2,(b[5]-y)**2))
    if not by:raise ValueError("No common material evaluation outcomes")
    result={}
    for horizon,days in sorted(by.items()):
        scores=[tuple(mean(col) for col in zip(*rows)) for rows in days.values()]
        x=tuple(mean(col) for col in zip(*scores))
        result[horizon]={"common_material_rows":sum(map(len,days.values())),"sessions":len(days),
                         "baseline_brier":x[0],"new_brier":x[1],"delta_new_minus_baseline":x[1]-x[0],
                         "baseline_raw_brier":x[2],"new_raw_brier":x[3],"raw_delta":x[3]-x[2]}
    return {"baseline_rows":len(old),"new_rows":len(new),"common_rows":len(common),
            "baseline_only":len(set(old)-set(new)),"new_only":len(set(new)-set(old)),
            "common_nonmaterial_or_unresolved":excluded,"horizons":result,
            "macro_baseline_brier":mean(x["baseline_brier"] for x in result.values()),
            "macro_new_brier":mean(x["new_brier"] for x in result.values()),
            "research_only":True,"trade_qualified":False,
            "warning":"Previously examined evaluation dates, descriptive paired results, not prospective validation."}

def compare(base,candidate):
    reports=[]
    for folder in (base,candidate):
        manifest=v4.load_json(folder/"manifest.json")
        report=v4.verified_frozen(folder,v4.digest(manifest))
        if report is None:raise ValueError("Both runs must have verified frozen artifacts")
        reports.append(report)
    first,second=reports
    for k in ("training_dates","validation_dates","evaluation_dates","horizons","deadband_bps","delay_minutes"):
        if first[k]!=second[k]:raise ValueError("Incomparable V4 "+k)
    result=pair(predictions(base/"ensemble_predictions.csv"),predictions(candidate/"ensemble_predictions.csv"))
    if set(result["horizons"])!=set(map(str,first["horizons"])):
        raise ValueError("Missing common material horizon")
    result.update(baseline_manifest=first["manifest_sha256"],new_manifest=second["manifest_sha256"])
    return result

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--baseline",type=Path,required=True)
    p.add_argument("--candidate",type=Path,required=True)
    a=p.parse_args()
    print(json.dumps(compare(a.baseline,a.candidate),indent=2,allow_nan=False))

if __name__=="__main__":main()
