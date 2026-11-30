"""V5.4 bounded first-passage signal audit against causal volatility priors.

Compare hit/no-hit on every observed delayed-entry path, and direction on
resolved first hits only. OHLC bars touching both barriers without a resolvable
order are known hits, not known directions. No options or broker orders.
"""
import argparse
from datetime import date, datetime
import json
from pathlib import Path
import uuid

import numpy as np
from threadpoolctl import threadpool_limits

from scripts import benchmark_v5_regime_signal as screen
from scripts import benchmark_banknifty_feature_groups as fg
from scripts import benchmark_banknifty_v5 as v5
from scripts import benchmark_market_dynamics as d
from scripts import market_dynamics_history as hist
from scripts import train_banknifty_custom_v5 as custom
from scripts import diagnose_banknifty_custom_v5 as diag
from scripts import v5_input_fingerprint as fp
from workstation_api import service

VERSION="v5_first_passage_signal_screen_v1"
ARMS=("constant","clock","clock_volatility","clock_volatility_alignment")
SHRINKAGE=50.
ALIGNMENTS=("aligned_down","neutral","aligned_up","unknown")


def alignment(data):
    b=data["blocks"]["B"];bn=data["names"]["B"]
    c=data["blocks"]["C"];cn=data["names"]["C"]
    r5=b[:,bn.index("return_5m_pct")];r15=b[:,bn.index("return_15m_pct")]
    breadth=c[:,cn.index("up_fraction")];coverage=c[:,cn.index("observed_fraction")]
    known=np.isfinite(r5)&np.isfinite(r15)&np.isfinite(breadth)&np.isfinite(coverage)&(coverage>=.8)
    state=np.full(len(r5),3,np.int64)
    state[known]=1
    state[known&(r5>0)&(r15>0)&(breadth>=.6)]=2
    state[known&(r5<0)&(r15<0)&(breadth<=.4)]=0
    return state


def grouping(data,vol,fit_rows):
    bounds=np.quantile(vol[fit_rows],[1/3,2/3])
    clock=data["minutes"]//30
    nclock=(d.MINUTES+29)//30
    if (clock<0).any() or (clock>=nclock).any():raise ValueError("Invalid decision clock")
    cv=3*clock+np.searchsorted(bounds,vol,side="right")
    state=alignment(data)
    return (np.zeros(len(clock),np.int64),clock,cv,cv*4+state), (1,nclock,3*nclock,12*nclock), bounds,state


def hierarchical_prob(keys,sizes,rows,y,days):
    """Fit smoothed Bernoulli counts on fit rows only, recursively shrink."""
    if len(rows)==0 or not np.isin(y[rows],(0,1)).all():
        raise ValueError("Need observed binary target")
    weights=d.m.day_weights(days[rows])
    probs=[]
    parent=None
    for i,(key,size) in enumerate(zip(keys,sizes)):
        count=np.bincount(key[rows],weights=weights,minlength=size)
        hits=np.bincount(key[rows],weights=weights*y[rows],minlength=size)
        if i==0:
            p=(hits+.5)/(count+1.)
        else:
            ref=parent[np.arange(size)//(size//len(parent))]
            p=(hits+SHRINKAGE*ref)/(count+SHRINKAGE)
        probs.append(p[key])
        parent=p
    return probs


def path_outcomes(data,k):
    observed=data["observed_by_horizon"][:,k]
    resolved=data["passage_valid"][:,k]
    label=data["passage"][:,k]
    if (resolved&~observed).any() or not np.isin(label[resolved],(0,1,2)).all():
        raise ValueError("Invalid passage labels")
    # attach_passage invalidates an observed path only when the first bar
    # touching both barriers is ambiguous. That observation is still a hit.
    ambiguous=observed&~resolved
    hit=(observed&(ambiguous|(label!=1))).astype(np.int64)
    side=(label==2).astype(np.int64)
    known_side=resolved&(hit==1)
    return observed,resolved,ambiguous,hit,side,known_side


def predict_fold(data,k,vol,split):
    days=data["days"]
    earlier=np.flatnonzero(np.isin(days,split["fit"]))
    sc=np.flatnonzero(np.isin(days,split["score"]))
    if not len(earlier) or not len(sc) or max(days[earlier])>=min(days[sc]):
        raise ValueError("Noncausal path fold")
    keys,sizes,bounds,state=grouping(data,vol,earlier)
    observed,resolved,ambiguous,hit,side,known_side=path_outcomes(data,k)
    tr=earlier[observed[earlier]];trside=earlier[known_side[earlier]]
    v5.require_binary(hit[tr],days[tr],40,"barrier hit fit")
    v5.require_binary(side[trside],days[trside],20,"barrier side fit")
    rows=sc[observed[sc]]
    if len(np.unique(days[rows]))<20:raise ValueError("Insufficient observed paths")
    ph=hierarchical_prob(keys,sizes,tr,hit,days)
    ps=hierarchical_prob(keys,sizes,trside,side,days)
    p={name:np.column_stack((h[rows],s[rows])) for name,h,s in zip(ARMS,ph,ps)}
    return rows,p,state[rows],bounds.tolist()


def binary_metrics(p,y,days,ref):
    if not len(y):return {"state":"no_observations","rows":0}
    record=diag.direction_metrics(p,y,days)
    return {"rows":record["rows"],"days":record["days"],"positive_rate":record["up_rate"],
            "accuracy":record["accuracy"],"brier":record["brier"],"auc":record["auc"],
            "minus_reference":d.m.paired_day_interval((p-y)**2-(ref-y)**2,days)}


def assess(data,k,rows,pred,state):
    observed,resolved,ambiguous,hit,side,known_side=path_outcomes(data,k)
    if not observed[rows].all() or len(np.unique(rows))!=len(rows):raise ValueError("Invalid score rows")
    days=data["days"][rows]
    valid=resolved[rows];sides=known_side[rows]
    label=data["passage"][rows,k]
    base=pred["clock_volatility"]
    def triple(p):
        return np.column_stack((p[:,0]*(1-p[:,1]),1-p[:,0],p[:,0]*p[:,1]))
    outcomes=np.eye(3)[label[valid]]
    reference=np.sum((triple(base)[valid]-outcomes)**2,axis=1)
    results={}
    for name,p in pred.items():
        q=triple(p)
        loss=np.sum((q[valid]-outcomes)**2,axis=1)
        results[name]={
            "hit_all_observed":binary_metrics(p[:,0],hit[rows],days,base[:,0]),
            "side_given_resolved_hit":binary_metrics(p[sides,1],side[rows][sides],days[sides],base[sides,1]),
            "resolved_three_class_brier":float(d.m._avg(loss,days[valid])) if valid.any() else None,
            "resolved_three_class_minus_clock_vol":d.m.paired_day_interval(loss-reference,days[valid]) if valid.any() else None,
            "side_by_alignment":{}}
        for j,kind in enumerate(ALIGNMENTS):
            take=sides&(state==j)
            results[name]["side_by_alignment"][kind]=binary_metrics(
                p[take,1],side[rows][take],days[take],base[take,1]) if len(np.unique(days[take]))>=10 else {
                    "state":"insufficient_sessions","rows":int(take.sum())}
    return {"observed_rows":len(rows),"observed_days":len(np.unique(days)),
            "ambiguous_order_rows":int(ambiguous[rows].sum()),
            "resolved_hits":int(sides.sum()),"no_hits":int((hit[rows]==0).sum()),
            "models":results}


def run(root,manifest_path,audit_path,threads,progress=print):
    if not 1<=threads<=4 or not (root/"data").is_dir():raise ValueError("Invalid data or CPU settings")
    service.DATA=root/"data"
    manifest,mhash=fg.read_json(manifest_path);audit,ahash=fg.read_json(audit_path)
    if "calendar" not in audit:raise ValueError("Missing calendar evidence")
    parts=v5.development_scope(manifest);splits=screen.folds(parts[0])
    start=date.fromisoformat(manifest["from_inclusive"]);stop=date.fromisoformat(parts[1][0])
    if not 120<=(stop-start).days<=hist.MAX_HISTORY_DAYS or stop>datetime.now(d.h.IST).date():
        raise ValueError("Invalid development history")
    progress("PATH SCREEN excludes original validation and evaluation from "+str(stop))
    index,stocks,membership,_,peers,_,source=d.m.load_sources(start,stop,wings=None,index_only=False,progress=progress)
    if sorted(index)!=parts[0]:raise ValueError("Observed dates differ from frozen training calendar")
    data=fg.assemble(index,stocks,membership,{}, {},peers,screen.NoGlobalArchive(),parts,progress,
                     horizons=screen.HORIZONS,stride=custom.STRIDE)
    if set(data["days"])&(set(parts[1])|set(parts[2])):
        raise ValueError("Reserved dates entered inputs")
    custom.attach_passage(data,index)
    vol=screen.causal_volatility(data)
    report={"version":VERSION,"state":"running","manifest_sha256":mhash,"audit_sha256":ahash,
            "source_evidence":source,"excluded_from":str(stop),"original_evaluation_from":parts[2][0],
            "barrier_bps":custom.BARRIER_BPS,"folds":[],"pooled":{},
            "trade_qualified":False,"broker_orders_enabled":False,"provider_requests":0,
            "limitations":["Historical development only; same three 40-session score blocks as regime screen.",
                           "Fit-only volatility cutoffs; prior calibration blocks are unused.",
                           "No-hit and hit known even when first-hit direction is ambiguous. Side and three-class scores omit ambiguous paths.",
                           "Pooled day-block intervals are exploratory and can span gaps between score blocks.",
                           "Conditional side accuracy is retrospective, not a causal trade gate.",
                           "No option-price, spread, fee or execution simulation."]}
    out=root/"results"/("banknifty_v5_path_signal_screen_"+uuid.uuid4().hex+".json")
    out.parent.mkdir(parents=True,exist_ok=True)
    def save():
        temp=out.with_suffix(".tmp")
        temp.write_text(json.dumps(report,indent=2,allow_nan=False),encoding="utf-8")
        temp.replace(out)
    save()
    collected={str(h):[] for h in data["horizons"]}
    with threadpool_limits(limits=threads):
        for number,split in enumerate(splits,1):
            rec={"number":number,"split":split,"fingerprint":fp.fingerprint(data,split),"horizons":{}}
            report["folds"].append(rec)
            for k,h in enumerate(data["horizons"]):
                rows,p,state,bounds=predict_fold(data,k,vol,split)
                result=assess(data,k,rows,p,state)
                rec["horizons"][str(h)]={"volatility_cutoffs_bps_per_minute":bounds,**result}
                collected[str(h)].append((rows,p,state))
                progress(f"PATH fold={number}/3 horizon={h}m "+json.dumps({
                    "observed_rows":result["observed_rows"],"ambiguous_order_rows":result["ambiguous_order_rows"],
                    "models":{n:{key:r[key] for key in ("hit_all_observed","side_given_resolved_hit",
                              "resolved_three_class_brier")} for n,r in result["models"].items()}},allow_nan=False))
                save()
    for k,h in enumerate(data["horizons"]):
        values=collected[str(h)]
        rows=np.concatenate([r for r,_,_ in values])
        pred={n:np.concatenate([p[n] for _,p,_ in values]) for n in ARMS}
        state=np.concatenate([s for _,_,s in values])
        report["pooled"][str(h)]=assess(data,k,rows,pred,state)
    report["state"]="historical_path_screen_complete";save()
    progress("POOLED "+json.dumps(report["pooled"],indent=2,allow_nan=False))
    progress("REPORT "+str(out))
    return report


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--shared-root",required=True,type=Path)
    p.add_argument("--v4-manifest",required=True,type=Path)
    p.add_argument("--underlying-report",required=True,type=Path)
    p.add_argument("--threads",type=int,default=2)
    a=p.parse_args()
    run(a.shared_root.resolve(),a.v4_manifest,a.underlying_report,a.threads,
        progress=lambda s:print(s,flush=True))


if __name__=="__main__":
    main()
