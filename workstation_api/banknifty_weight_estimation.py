"""Research-only effective BankNIFTY exposure estimation.

Fits a long-only unit-sum regression using only earlier complete intraday
return blocks and unchanged dated membership. This is retrospective causal
research on saved vendor observations, not official weights or proof of
historical receipt-time price availability. No model input is modified.
"""
from collections import Counter
import math
import numpy as np
from scipy.optimize import minimize

VERSION="banknifty_effective_exposure_prior_sessions_v1"
BLOCK=5
MINUTES=375
LOOKBACK=20
MIN_DAYS=8
MIN_BLOCKS=30
RIDGE=0.002

def block_returns(bars,limit=MINUTES):
    """Disjoint 5m open-to-close blocks; every constituent minute required."""
    out=np.full(MINUTES//BLOCK,np.nan)
    if not bars:return out
    for i in range(min(limit,MINUTES)//BLOCK):
        first=i*BLOCK
        seq=[bars.get(j) for j in range(first,first+BLOCK)]
        if any(v is None for v in seq):continue
        if any(len(v)<4 or not all(math.isfinite(x) and x>0 for x in v[:4]) for v in seq):continue
        out[i]=(seq[-1][3]/seq[0][0]-1)*10000
    return out

def fit(X,y):
    X=np.asarray(X,dtype=float);y=np.asarray(y,dtype=float)
    if X.ndim!=2 or y.shape!=(len(X),) or not np.isfinite(X).all() or not np.isfinite(y).all() or X.shape[1]<5 or len(X)<X.shape[1]*10:
        raise ValueError("Insufficient complete synchronized estimation blocks")
    n=X.shape[1];mean=np.full(n,1/n)
    a=X.T@X/len(X);b=X.T@y/len(X)
    # Fixed relative ridge; no tuning on the official month-end reports.
    penalty=RIDGE*float(np.trace(a))/n
    if not np.isfinite(penalty) or penalty<=0:raise ValueError("No usable prior return variation")
    scale=max(float(np.trace(a))/n,1e-12)
    a=(a+penalty*np.eye(n))/scale;b=(b+penalty*mean)/scale
    opt=minimize(lambda z:.5*float(z@a@z)-float(b@z),mean,jac=lambda z:a@z-b,
                 bounds=[(0.,1.)]*n,constraints=[{"type":"eq","fun":lambda z:float(z.sum()-1),
                                                 "jac":lambda z:np.ones(n)}],
                 method="SLSQP",options={"maxiter":120,"ftol":1e-11})
    if not opt.success or not np.isfinite(opt.x).all() or min(opt.x)<-1e-8 or abs(opt.x.sum()-1)>1e-7:
        raise ValueError("Constrained exposure fit did not converge")
    weight=np.maximum(opt.x,0);weight/=weight.sum()
    return weight,{"prior_fit_rmse_bps":float(np.sqrt(np.mean((X@weight-y)**2))),
                   "prior_equal_weight_rmse_bps":float(np.sqrt(np.mean((X@mean-y)**2)))}

def estimate(days,membership,index,assets,*,lookback=LOOKBACK,min_days=MIN_DAYS,min_blocks=MIN_BLOCKS):
    """days: ordered regular session dates; array rows align to days exactly."""
    if days!=sorted(set(days)) or len(index)!=len(days):raise ValueError("Misaligned estimation dates")
    if not 1<=min_days<=lookback<=60 or not 1<=min_blocks<=MINUTES//BLOCK:
        raise ValueError("Invalid prior history thresholds")
    output={};skipped=Counter()
    for i,day in enumerate(days):
        active=membership.get(day)
        if not active or len(active)<5 or len(set(active.values()))!=len(active):
            skipped["membership_unavailable"]+=1;continue
        symbols=sorted(active);ids=[active[s] for s in symbols]
        if any(k not in assets or assets[k].shape!=index.shape for k in ids):
            skipped["constituent_source_unavailable"]+=1;continue
        prior=[];xs=[];ys=[]
        for j in range(i-1,max(-1,i-lookback-1),-1):
            # Do not pool returns across membership changes, unknown
            # membership, or replacement of a canonical instrument ID.
            if membership.get(days[j])!=active:break
            X=np.column_stack([assets[k][j] for k in ids]);y=index[j]
            mask=np.isfinite(X).all(axis=1)&np.isfinite(y)
            if mask.sum()<min_blocks:continue
            prior.append(days[j]);xs.append(X[mask]);ys.append(y[mask])
        if len(prior)<min_days:
            skipped["insufficient_prior_synchronized_sessions"]+=1;continue
        X=np.concatenate(xs);y=np.concatenate(ys)
        try:weight,diag=fit(X,y)
        except ValueError:
            skipped["fit_unavailable"]+=1;continue
        output[day]={"weights_pct":dict(zip(symbols,(100*weight).tolist())),
                     "fit_through":max(prior),"prior_session_count":len(prior),"prior_blocks":len(y),
                     "prior_sessions":sorted(prior),**diag,"official_weight":False}
    return output,dict(skipped)

def compare_month_ends(estimates,records):
    # Same day: estimated prior-data exposure versus official end-of-day
    # weights. This is an ex-post diagnostic, never an input or model selection.
    by={}
    for r in records:
        day=r["snapshot_date"];weights=r["weights_pct"]
        by.setdefault(day,[]).append(weights)
    comparisons=[]
    for day,versions in sorted(by.items()):
        if day not in estimates or any(x!=versions[0] for x in versions):continue
        observed=versions[0];pred=estimates[day]["weights_pct"]
        if set(observed)!=set(pred):continue
        total=sum(observed.values())
        error=np.asarray([pred[s]-100*observed[s]/total for s in sorted(pred)])
        comparisons.append({"snapshot_date":day,"fit_through":estimates[day]["fit_through"],
                            "mean_abs_weight_error_pp":float(np.mean(np.abs(error))),
                            "max_abs_weight_error_pp":float(np.max(np.abs(error))),
                            "half_l1_distance_pp":float(np.abs(error).sum()/2)})
    return {"matched_month_ends":len(comparisons),
            "mean_month_end_mae_pp":float(np.mean([v["mean_abs_weight_error_pp"] for v in comparisons])) if comparisons else None,
            "mean_half_l1_distance_pp":float(np.mean([v["half_l1_distance_pp"] for v in comparisons])) if comparisons else None,
            "comparisons":comparisons,"official_weights_used_for_fitting":False}
