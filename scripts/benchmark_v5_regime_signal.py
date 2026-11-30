"""CPU-only V5.3 directional signal and volatility-target diagnostic.

The goal is to establish whether a small, fixed, causal domestic feature set
supports transferable direction or return information before spending more
GPU time. Compare shrinkage sign models, regime interactions and raw versus
volatility-scaled return targets on identical delayed-entry outcomes.
No options, provider requests, orders, neural-network replacement or promotion.
"""
import argparse
from datetime import date, datetime
from pathlib import Path
import json
import uuid

import numpy as np
from sklearn.linear_model import LogisticRegression, Ridge
from threadpoolctl import threadpool_limits

from scripts import benchmark_banknifty_feature_groups as fg
from scripts import benchmark_banknifty_v5 as v5
from scripts import benchmark_market_dynamics as d
from scripts import market_dynamics_history as hist
from scripts import train_banknifty_custom_v5 as custom
from scripts import diagnose_banknifty_custom_v5 as diag
from scripts import v5_input_fingerprint as fp
from workstation_api import service

VERSION="v5_domestic_regime_signal_screen_v1"
HORIZONS=(5,15,30)
ARMS=("pooled_sign","regime_sign","raw_return","scaled_return","recent_scaled_return")
B_NAMES=("return_1m_pct","return_5m_pct","return_15m_pct","return_30m_pct","return_60m_pct",
         "vol_15m_pct","vol_30m_pct","ema9_minus_21_pct","ema9_slope_5m_pct",
         "ema21_slope_5m_pct","opening_gap_pct","cpr_width_pct",
         "previous_high_distance_pct","previous_low_distance_pct","previous_close_distance_pct",
         "cpr_pivot_distance_pct","today_open_distance_pct",
         "today_running_high_distance_pct","today_running_low_distance_pct")
REGIMES=("low_volatility","medium_volatility","high_volatility")


class NoGlobalArchive:
    names=()
    overnight_names=()

    def features(self,day,minutes):
        return np.empty((d.MINUTES,0),np.float32),np.zeros(d.MINUTES,bool),np.empty(0,np.float32),False


def folds(training):
    # Score blocks are distinct from the latest 80 sessions used in the
    # previous global and SSL comparisons, but all remain historical development.
    if len(training)<600 or sorted(set(training))!=list(training):
        raise ValueError("Require 600+ ordered unique original training dates")
    ends=np.linspace(400,len(training)-80,3,dtype=int)
    out=[]
    for end in ends:
        out.append({"fit":training[:end-60],"calibration":training[end-60:end-40],
                    "score":training[end-40:end]})
    scores=[d for fold in out for d in fold["score"]]
    if len(scores)!=len(set(scores)):
        raise ValueError("Overlapping historical score windows")
    return out


def causal_volatility(data):
    """One-minute RMS in bps from 14 completed close-to-close returns."""
    raw=data["blocks"]["A"][:,:fg.RAW_LOOKBACK*4].reshape(-1,fg.RAW_LOOKBACK,4)
    close=1.+raw[:,:,3].astype(np.float64)/100.
    if not np.isfinite(close).all() or (close<=0).any():
        raise ValueError("Expected completed valid raw index history")
    rms=10000.*np.sqrt(np.mean(np.diff(np.log(close),axis=1)**2,axis=1))
    # Fixed floor avoids unstable targets in an unusually quiet window.
    return np.maximum(rms,1.)


def design(data):
    """Fixed economic feature list; bank values masked by dated membership."""
    pieces=[];names=[]
    def add(key,x):
        pieces.append(np.asarray(x,np.float32).reshape(len(data["days"]),-1))
        names.extend([key] if isinstance(key,str) else key)
    b=data["blocks"]["B"];bn=data["names"]["B"]
    missing=[name for name in B_NAMES if name not in bn]
    if missing:raise ValueError("Missing technical schema: "+str(missing))
    add(list(B_NAMES),b[:,[bn.index(k) for k in B_NAMES]])
    n=len(data["bank_identities_frozen_before_first_fold"])
    c=data["blocks"]["C"];cn=data["names"]["C"]
    banks=c[:,:n*len(fg.BANK_FIELDS)].reshape(-1,n,len(fg.BANK_FIELDS))
    active=(banks[:,:,8]==1)&(banks[:,:,9]==1)&(banks[:,:,10]==1)
    add([identity+":"+k for identity in data["bank_identities_frozen_before_first_fold"] for k in fg.BANK_FIELDS[:8]],
        np.where(active[:,:,None],banks[:,:,:8],np.nan))
    add(cn[n*len(fg.BANK_FIELDS):],c[:,n*len(fg.BANK_FIELDS):])
    add(list(v5.PATTERN_NAMES),v5.pattern_features(data))
    e=data["blocks"]["E"];en=data["names"]["E"]
    chosen=[i for i,k in enumerate(en) if k.endswith(("_return_5m_pct","_return_15m_pct","_relative_5m_pct","_vol_15m_pct","_level"))]
    if chosen:add([en[i] for i in chosen],e[:,chosen])
    for bucket in range((d.MINUTES+29)//30):
        add("clock_bucket_"+str(bucket),(data["minutes"]//30==bucket).astype(np.float32))
    x=np.column_stack(pieces).astype(np.float32)
    if len(names)!=x.shape[1] or len(names)!=len(set(names)):
        raise ValueError("Invalid fixed feature names")
    return x,names


def fit_features(x,vol,rows,*,interactions=True):
    """All column selection, scaling and volatility boundaries fit-only."""
    keep=np.isfinite(x[rows]).mean(0)>=.10
    if not keep.any():raise ValueError("No supported domestic features")
    normalizer=custom.fit_normalizer(x[:,keep],rows)
    z=custom.packed(x[:,keep],normalizer)
    bounds=np.quantile(vol[rows],[1/3,2/3])
    regime=np.searchsorted(bounds,vol,side="right")
    indicators=np.eye(3,dtype=np.float32)[regime]
    pooled=np.column_stack((z,indicators))
    # Shared main effects and low/high regime interactions, medium reference.
    interacted=(np.column_stack((pooled,z*indicators[:,0,None],z*indicators[:,2,None]))
                if interactions else None)
    return pooled,interacted,regime,{"columns_kept":np.flatnonzero(keep).tolist(),
             "normalizer":{k:v.tolist() for k,v in normalizer.items()},
             "volatility_cutoffs_bps_per_minute":bounds.tolist()}


def score_one(data,k,x,vol,split):
    h=data["horizons"][k]
    days=data["days"];minutes=data["minutes"]
    fit=np.flatnonzero(np.isin(days,split["fit"]))
    cal=np.flatnonzero(np.isin(days,split["calibration"]))
    score=np.flatnonzero(np.isin(days,split["score"]))
    # Features can be fitted on all earlier decision rows, not selected
    # by their future outcomes. Labels must separately be observed.
    a,b,regime,fit_meta=fit_features(x,vol,fit)
    obs=data["observed_by_horizon"][:,k]
    cls=data["classes_by_horizon"][:,k]
    ret=data["targets"][:,k,0].astype(float)
    y=(cls==2).astype(int)
    tr,ca,sc=(r[obs[r]] for r in (fit,cal,score))
    trm,cam,scm=(r[cls[r]!=1] for r in (tr,ca,sc))
    v5.require_binary(y[trm],days[trm],40,"screen fit")
    v5.require_binary(y[cam],days[cam],10,"screen calibration")
    if len(np.unique(days[scm]))<20:raise ValueError("Insufficient score support")
    scale=vol*np.sqrt(h)
    prior=v5.clock_prior(minutes,days,y,trm,scm)
    predictions={};returns={};models={}
    for name in ("pooled_sign","regime_sign"):
        matrix=a if name=="pooled_sign" else b
        model=LogisticRegression(C=.005,max_iter=300,random_state=42)
        model.fit(matrix[trm],y[trm],sample_weight=d.m.day_weights(days[trm]))
        if int(model.n_iter_.max())>=model.max_iter:raise RuntimeError("Sign fit did not converge")
        p,params=custom.calibrate(model.decision_function(matrix[cam]),y[cam],days[cam],
                                  model.decision_function(matrix[scm]))
        predictions[name]=p
        models[name]={"calibration":params,"fit_sessions":len(np.unique(days[trm]))}
    del matrix,b
    for name in ("raw_return","scaled_return","recent_scaled_return"):
        rr=tr
        matrix=a
        if name=="recent_scaled_return":
            recent=split["fit"][-252:]
            recent_rows=fit[np.isin(days[fit],recent)]
            matrix,_,_,recent_meta=fit_features(x,vol,recent_rows,interactions=False)
            rr=tr[np.isin(days[tr],recent)]
        target=ret[rr] if name=="raw_return" else ret[rr]/scale[rr]
        model=Ridge(alpha=1000.)
        model.fit(matrix[rr],target,sample_weight=d.m.day_weights(days[rr]))
        def signal(rows):
            p=model.predict(matrix[rows])
            return p/scale[rows] if name=="raw_return" else p
        p,params=custom.calibrate(signal(cam),y[cam],days[cam],signal(scm))
        predictions[name]=p
        returns[name]=signal(sc)*scale[sc]
        models[name]={"calibration":params,"fit_sessions":len(np.unique(days[rr]))}
        if name=="recent_scaled_return":models[name]["fit_preprocessing"]=recent_meta
    score_days=days[scm]
    results={}
    def paired(p,ref):
        return d.m.paired_day_interval((p-y[scm])**2-(ref-y[scm])**2,score_days)
    for name,p in predictions.items():
        record={**models[name],"sign":diag.direction_metrics(p,y[scm],score_days),
                "minus_clock_prior":paired(p,prior),"by_regime":{}}
        for kreg,label in enumerate(REGIMES):
            mask=regime[scm]==kreg
            if len(np.unique(score_days[mask]))<10 or mask.sum()<30:
                record["by_regime"][label]={"state":"insufficient_support","rows":int(mask.sum())}
                continue
            record["by_regime"][label]={"sign":diag.direction_metrics(p[mask],y[scm][mask],score_days[mask]),
                  "minus_clock_prior":d.m.paired_day_interval(
                    ((p-y[scm])**2-(prior-y[scm])**2)[mask],score_days[mask])}
        if name in returns:
            error=np.abs(returns[name]-ret[sc])
            zero=np.abs(ret[sc])
            record["all_observed_returns"]={"rows":len(sc),"days":len(np.unique(days[sc])),
                "mae_bps":float(d.m._avg(error,days[sc])),
                "zero_return_mae_bps":float(d.m._avg(zero,days[sc])),
                "mae_minus_zero":d.m.paired_day_interval(error-zero,days[sc]),
                "normalized_mae":float(d.m._avg(error/scale[sc],days[sc]))}
        results[name]=record
    pairs={"regime_minus_pooled":paired(predictions["regime_sign"],predictions["pooled_sign"]),
           "scaled_minus_raw":paired(predictions["scaled_return"],predictions["raw_return"]),
           "recent_minus_expanding_scaled":paired(predictions["recent_scaled_return"],predictions["scaled_return"])}
    return {"horizon":h,"fit_preprocessing":fit_meta,"clock_prior":diag.direction_metrics(prior,y[scm],score_days),
            "models":results,"paired":pairs},(scm,predictions,prior)


def run(root,manifest_path,audit_path,threads,progress=print):
    if not 1<=threads<=4 or not (root/"data").is_dir():raise ValueError("Invalid CPU settings or data path")
    service.DATA=root/"data"
    manifest,mhash=fg.read_json(manifest_path);audit,ahash=fg.read_json(audit_path)
    if "calendar" not in audit:raise ValueError("Missing calendar evidence")
    parts=v5.development_scope(manifest)
    splits=folds(parts[0])
    start=date.fromisoformat(manifest["from_inclusive"]);stop=date.fromisoformat(parts[1][0])
    if not 120<=(stop-start).days<=hist.MAX_HISTORY_DAYS or stop>datetime.now(d.h.IST).date():
        raise ValueError("Invalid development history")
    progress("SIGNAL SCREEN excludes original validation and evaluation from "+str(stop))
    index,stocks,membership,_,peers,_,source=d.m.load_sources(start,stop,wings=None,index_only=False,progress=progress)
    if sorted(index)!=parts[0]:raise ValueError("Observed dates differ from frozen training calendar")
    data=fg.assemble(index,stocks,membership,{}, {},peers,NoGlobalArchive(),parts,progress,
                     horizons=HORIZONS,stride=custom.STRIDE)
    if set(data["days"])&(set(parts[1])|set(parts[2])):
        raise ValueError("Reserved dates entered inputs")
    x,names=design(data);vol=causal_volatility(data)
    out=root/"results"/("banknifty_v5_regime_signal_screen_"+uuid.uuid4().hex+".json")
    out.parent.mkdir(parents=True,exist_ok=True)
    report={"version":VERSION,"state":"running","manifest_sha256":mhash,"audit_sha256":ahash,
            "source_evidence":source,"feature_names":names,"excluded_from":str(stop),
            "original_evaluation_from":parts[2][0],"folds":[],"pooled":{},
            "trade_qualified":False,"provider_requests":0,"broker_orders_enabled":False,
            "limitations":["Fixed shrinkage controls diagnose signal; not the custom model or a trading backtest.",
                           "All score sessions are historical development, not a fresh independent holdout.",
                           "Conditional sign score uses material outcomes retrospectively; not a trade entry rule.",
                           "Nominal intervals and descriptive regimes are not multiplicity-adjusted.",
                           "Recent-vs-expanding also refits preprocessing within the recent window."]}
    def save():
        temp=out.with_suffix(".tmp")
        temp.write_text(json.dumps(report,indent=2,allow_nan=False),encoding="utf-8")
        temp.replace(out)
    save()
    collected={str(h):[] for h in HORIZONS}
    with threadpool_limits(limits=threads):
        for number,split in enumerate(splits,1):
            rec={"number":number,"split":split,"input_fingerprint":fp.fingerprint(data,split),
                 "design_sha256":{p:fp.array_digest(x,np.flatnonzero(np.isin(data["days"],days))) for p,days in split.items()},
                 "horizons":{}}
            report["folds"].append(rec)
            for k,h in enumerate(HORIZONS):
                progress(f"SCREEN fold={number}/3 horizon={h}m")
                result,p=score_one(data,k,x,vol,split)
                rec["horizons"][str(h)]=result;collected[str(h)].append(p)
                progress("FOLD RESULT "+json.dumps({"fold":number,"horizon":h,
                    "clock_brier":result["clock_prior"]["brier"],
                    "models":{n:{"accuracy":r["sign"]["accuracy"],"brier":r["sign"]["brier"],
                        "auc":r["sign"]["auc"],"minus_clock_prior":r["minus_clock_prior"],
                        "return_mae":r.get("all_observed_returns",{}).get("mae_bps")} for n,r in result["models"].items()},
                    "paired":result["paired"]},allow_nan=False))
                save()
    for k,h in enumerate(HORIZONS):
        items=collected[str(h)]
        rows=np.concatenate([x[0] for x in items])
        if len(np.unique(rows))!=len(rows):raise ValueError("Score rows overlap")
        y=(data["classes_by_horizon"][rows,k]==2).astype(int);days=data["days"][rows]
        prior=np.concatenate([x[2] for x in items])
        preds={n:np.concatenate([x[1][n] for x in items]) for n in ARMS}
        report["pooled"][str(h)]={"clock_prior":diag.direction_metrics(prior,y,days),"models":{}}
        for n,p in preds.items():
            report["pooled"][str(h)]["models"][n]={"sign":diag.direction_metrics(p,y,days),
                "minus_clock_prior":d.m.paired_day_interval((p-y)**2-(prior-y)**2,days)}
        report["pooled"][str(h)]["paired"]={label:d.m.paired_day_interval(
            (preds[a]-y)**2-(preds[b]-y)**2,days) for label,a,b in (
                ("regime_minus_pooled","regime_sign","pooled_sign"),
                ("scaled_minus_raw","scaled_return","raw_return"),
                ("recent_minus_expanding_scaled","recent_scaled_return","scaled_return"))}
    report["state"]="historical_screen_complete";save()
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
