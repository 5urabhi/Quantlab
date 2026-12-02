"""Compact A–G BANKNIFTY direction ablation; no options or GPU.

A single fixed linear estimator isolates incremental information on common
decision clocks and labels. Reuse V4 chronological partitions, original
receipt-backed sources and delayed five-minute target. No full asset grid,
no production model promotion, no provider downloads or broker orders.
"""
import argparse
from collections import Counter
from datetime import date,datetime
from hashlib import sha256
import json
from pathlib import Path
import uuid

import numpy as np
from sklearn.linear_model import SGDClassifier
from threadpoolctl import threadpool_limits
from scripts import benchmark_market_dynamics as d, market_dynamics_history as hist
from scripts import market_direction_v4 as v4
from workstation_api import banknifty_weight_estimation as exposure, service
from workstation_api import nse_session_policy as session_policy

VERSION="banknifty_direction_feature_groups_v1"
HORIZON=5
STRIDE=5
RAW_LOOKBACK=15
EPOCHS=5
SEED=42
F=d.m.f
GROUPS=("A","B","C","D_verified","D_estimated","E","F")
BANK_FIELDS=("return_1m","return_5m","return_15m","return_30m","return_60m",
             "vol_15m","ema9_minus_21","relative_log_volume_20m","member","observed","scheduled")
WEIGHT_LAGS=(1,5,15)
MIN_SUPPORT=(40,15)
N=d.MINUTES


def read_json(path,limit=64*1024*1024):
    if path.is_symlink() or not path.is_file() or not 0<path.stat().st_size<=limit:
        raise ValueError("Require bounded original JSON evidence")
    raw=path.read_bytes()
    return json.loads(raw),sha256(raw).hexdigest()


def split_scope(manifest,dates):
    parts=manifest["dates"]
    if len(parts)!=3 or any(not p or p!=sorted(set(p)) for p in parts):
        raise ValueError("Invalid V4 chronological partitions")
    if [day for p in parts for day in p]!=sorted(dates):
        raise ValueError("Current index dates differ from frozen V4 date scope")
    if not max(parts[0])<min(parts[1]) or not max(parts[1])<min(parts[2]):
        raise ValueError("Overlapping V4 partitions")
    return parts


def raw_features(a,minutes):
    windows=a[minutes[:,None]-np.arange(RAW_LOOKBACK-1,-1,-1)[None,:],:4]
    valid=np.isfinite(windows).all(axis=(1,2))&(windows>0).all(axis=(1,2))
    raw=np.full((len(minutes),RAW_LOOKBACK*4),np.nan,np.float32)
    raw[valid]=(100*(windows[valid]/windows[valid,:1,:1]-1)).reshape(-1,RAW_LOOKBACK*4)
    return np.column_stack((raw,(minutes+1)/N)).astype(np.float32),valid


def disjoint(a):
    if a is None:return np.full(N//5,np.nan)
    blocks=a[:,:4].reshape(N//5,5,4)
    ok=np.isfinite(blocks).all(axis=(1,2))&(blocks>0).all(axis=(1,2))
    out=np.full(len(blocks),np.nan)
    out[ok]=10000*(blocks[ok,-1,3]/blocks[ok,0,0]-1)
    return out


def estimate_weights(days,membership,index,stocks,regular):
    # Refit existing constrained estimator, not a later observed official
    # month-end file. Exclude dates not supported as regular by the audit.
    days=[day for day in days if day in regular]
    if not days:return {},{"no_audited_regular_dates":1}
    y=np.vstack([disjoint(index[day]) for day in days])
    assets={k:np.vstack([disjoint(F.continuous_stock(day,k,a)) if
                          (a:=source.get(day)) is not None else disjoint(None)
                          for day in days]) for k,source in stocks.items()}
    estimates,skipped=exposure.estimate(days,membership,y,assets)
    result={}
    for day,row in estimates.items():
        if row["fit_through"]>=day or any(p>=day for p in row["prior_sessions"]):
            raise ValueError("Future exposure fit")
        result[day]={membership[day][s]:w for s,w in row["weights_pct"].items()}
    return result,{"estimated_dates":len(result),"skipped":skipped,
                   "official_weights_used":False,"strictly_prior_sessions":True}


def bank_block(day,minutes,ids,stocks,membership):
    active=set(membership.get(day,{}).values())
    out=np.full((len(minutes),len(ids),len(BANK_FIELDS)),np.nan,np.float32)
    for j,identity in enumerate(ids):
        if day not in membership:continue
        member=identity in active
        out[:,j,8]=float(member)
        out[:,j,9:]=0.
        if not member:continue
        out[:,j,10]=minutes<session_policy.cash_bank_minutes(day,identity)
        a=stocks.get(identity,{}).get(day)
        if a is None:continue
        a=F.continuous_stock(day,identity,a)
        c=a[:,3].copy()
        c[~(np.isfinite(a[:,:4]).all(axis=1)&(a[:,:4]>0).all(axis=1))]=np.nan
        v=np.log1p(np.where(np.isfinite(a[:,4])&(a[:,4]>=0),a[:,4],np.nan))
        ema9,ema21=F._ema(c,9),F._ema(c,21)
        values=np.column_stack([*[F._ret(c,n) for n in (1,5,15,30,60)],
                                F._vol(c,15),100*(ema9-ema21)/c,
                                v-F._lag(F._roll(v,20,"mean"),1),np.isfinite(c)])
        out[:,j,:8]=values[minutes,:8]
        out[:,j,9]=values[minutes,8]
    moves=out[:,:,1]
    count=np.isfinite(moves).sum(axis=1)
    scheduled=F.scheduled_bank_counts(day,minutes,active)
    frac=np.divide(count,scheduled,out=np.full(len(minutes),np.nan),where=scheduled>0)
    avg=np.divide(np.nansum(moves,axis=1),count,out=np.full(len(minutes),np.nan),where=count>=3)
    dispersion=np.sqrt(np.divide(np.nansum((moves-avg[:,None])**2,axis=1),count,
                                out=np.full(len(minutes),np.nan),where=count>=3))
    up=np.divide((moves>0).sum(axis=1),count,out=np.full(len(minutes),np.nan),where=count>=3)
    aggregate=np.column_stack((np.full(len(minutes),len(active) if day in membership else np.nan),
                              scheduled,frac,avg,dispersion,up))
    return out,np.column_stack((out.reshape(len(minutes),-1),aggregate)).astype(np.float32),(frac>=.8)&(count>=3)


def weight_block(bank,ids,active,weights,index_moves):
    n=len(bank)
    # Separate per-constituent weighted contributions and aggregate returns.
    # No renormalization over a partially observed subset.
    out=np.full((n,len(ids)*len(WEIGHT_LAGS)+len(WEIGHT_LAGS)*2),np.nan,np.float32)
    if not active or not weights or set(weights)!=active or not active<=set(ids):
        return out,np.zeros(n,bool)
    loc=[ids.index(k) for k in sorted(active)]
    w=np.asarray([weights[ids[j]] for j in loc],float)
    if not np.isfinite(w).all() or (w<0).any() or w.sum()<=0:
        return out,np.zeros(n,bool)
    w=w/w.sum()
    for k,lag in enumerate(WEIGHT_LAGS):
        col=(1,5,15,30,60).index(lag)
        mat=bank[:,loc,col]
        contributions=mat*w
        for j,v in zip(loc,contributions.T):out[:,j*len(WEIGHT_LAGS)+k]=v
        total=contributions.sum(axis=1)
        out[:,len(ids)*len(WEIGHT_LAGS)+2*k]=total
        out[:,len(ids)*len(WEIGHT_LAGS)+2*k+1]=total-index_moves[:,k]
    return out,np.isfinite(out[:,len(ids)*len(WEIGHT_LAGS)+2])


def assemble(index,stocks,membership,weights,estimated,peers,global_archive,splits,progress,*,horizons=(HORIZON,),stride=STRIDE):
    if not horizons or type(stride) is not int or stride<1:
        raise ValueError("Invalid feature decision grid")
    dates=sorted(index);training=set(splits[0])
    # Freeze the bank schema at the earliest model-fit boundary. Later
    # additions remain unknown context rather than lookahead-selected IDs.
    earliest=set(v4.folds(splits[0])[0][0])
    ids=sorted({k for day,mp in membership.items() if day in earliest for k in mp.values()})
    if not ids or len(ids)>32:raise ValueError("Unsupported bounded bank universe")
    names={"A":[f"lag_{RAW_LOOKBACK-1-i}:{field}" for i in range(RAW_LOOKBACK)
                for field in ("open","high","low","close")]+["clock_fraction"],
           "B":[x for x in d.ASSET_FIELDS if x not in ("dated_bank_member","clock_fraction")],
           "C":[k+":"+x for k in ids for x in BANK_FIELDS]+
               ["active_members","scheduled_members","observed_fraction","equal_weight_move_5m","dispersion","up_fraction"]}
    wn=[k+f":weighted_return_{lag}m" for k in ids for lag in WEIGHT_LAGS]+[
        x for lag in WEIGHT_LAGS for x in (f"weighted_{lag}m",f"weighted_minus_index_{lag}m")]
    names.update(D_verified=wn,D_estimated=wn,F=list(global_archive.names)+list(global_archive.overnight_names))
    buffers={g:[] for g in GROUPS};supports={g:[] for g in GROUPS}
    days=[];minutes=[];labels=[];returns=[];observed=[];targets=[];scheduled_rows=[];masks=[];classes_rows=[]
    history=[];last=None
    for i,day in enumerate(dates):
        if i%100==0 or i+1==len(dates):progress(f"FEATURE GROUPS {i+1}/{len(dates)} {day}")
        a=index[day]
        ms,y,classes,mask,scheduled=d.labels_for_session(a,all_minutes=True,horizons=horizons)
        keep=(ms>=RAW_LOOKBACK-1)&((ms+1)%stride==0)&scheduled.any(axis=1)
        ms=ms[keep];raw,ok=raw_features(a,ms)
        ms=ms[ok];raw=raw[ok]
        if len(ms):
            prev=d.direction.prior_weekday(day)
            technical=d.full_asset_features(a,index.get(prev),history)
            d.add_clock_context(technical,a,day,last,N)
            technical=technical[ms][:,[d.ASSET_FIELDS.index(k) for k in names["B"]]]
            bank,b,bok=bank_block(day,ms,ids,stocks,membership)
            active=set(membership.get(day,{}).values())
            ixmoves=np.column_stack([F._ret(a[:,3],k)[ms] for k in WEIGHT_LAGS])
            dw,wd=weight_block(bank,ids,active,weights.get(day),ixmoves)
            ew,ed=weight_block(bank,ids,active,estimated.get(day),ixmoves)
            pn,p,pok=F.peers_at(day,ms,peers,a[:,3])
            if "E" in names and list(pn)!=names["E"]:raise ValueError("Peer feature schema changed")
            names["E"]=list(pn)
            gv,gok,nv,nok=global_archive.features(day,ms)
            g=np.column_stack((gv[ms],np.broadcast_to(nv,(len(ms),len(nv)))))
            blocks={"A":raw,"B":technical,"C":b,"D_verified":dw,"D_estimated":ew,"E":p,"F":g}
            availability={"A":np.ones(len(ms),bool),"B":np.isfinite(technical).any(axis=1),
                          "C":bok,"D_verified":wd,"D_estimated":ed,"E":pok,"F":gok[ms]|nok}
            for name,block in blocks.items():
                buffers[name].append(np.where(np.isfinite(block),block,np.nan).astype(np.float32))
                supports[name].append(np.asarray(availability[name],bool))
            days.extend([day]*len(ms));minutes.extend(ms.tolist())
            labels.extend(classes[keep,0][ok].tolist())
            returns.extend(y[keep,0,0][ok].tolist());observed.extend(mask[keep,0][ok].tolist())
            targets.append(y[keep][ok]);scheduled_rows.append(scheduled[keep][ok]);masks.append(mask[keep][ok]);classes_rows.append(classes[keep][ok])
        history.append(d.daily_close(a,N))
        if d.prefix(a,N)==N:
            last=(day,(float(a[0,0]),float(a[:,1].max()),float(a[:,2].min()),float(a[-1,3])))
    if not days:raise ValueError("No common scheduled decision rows")
    return {"days":np.asarray(days),"minutes":np.asarray(minutes),"y":np.asarray(labels),
            "return_bps":np.asarray(returns),"observed":np.asarray(observed,bool),
            "horizons":tuple(horizons),"targets":np.concatenate(targets),"scheduled_by_horizon":np.concatenate(scheduled_rows),
            "observed_by_horizon":np.concatenate(masks),"classes_by_horizon":np.concatenate(classes_rows),
            "blocks":{g:np.concatenate(v) for g,v in buffers.items()},
            "support":{g:np.concatenate(v) for g,v in supports.items()},"names":names,
            "bank_identities_frozen_before_first_fold":ids}


def metrics(prob,y,days):
    if not len(y):return None
    actual=np.eye(3)[y]
    pred=np.argmax(prob,axis=1)
    brier=np.sum((prob-actual)**2,axis=1)
    material=y!=1
    sign=prob[:,2]/np.maximum(prob[:,0]+prob[:,2],1e-12)
    acc=[float(d.m._avg(pred[y==k]==k,days[y==k])) for k in range(3) if (y==k).any()]
    return {"rows":len(y),"days":len(set(days)),"three_class_brier":float(d.m._avg(brier,days)),
            "accuracy":float(d.m._avg(pred==y,days)),
            "balanced_accuracy":float(np.mean(acc)) if len(acc)==3 else None,
            "conditional_sign_brier":float(d.m._avg((sign[material]-(y[material]==2))**2,days[material])) if material.any() else None,
            "conditional_sign_accuracy":float(d.m._avg((sign[material]>=.5)==(y[material]==2),days[material])) if material.any() else None,
            "material_rows":int(material.sum()),"confusion":np.zeros((3,3),int).tolist() if not len(y) else
                np.bincount(3*y+pred,minlength=9).reshape(3,3).tolist()}


def paired(prob,reference,y,days,keep=None):
    if keep is None:keep=np.ones(len(y),bool)
    if not keep.any():return None
    a=np.eye(3)[y[keep]]
    delta=np.sum((prob[keep]-a)**2-(reference[keep]-a)**2,axis=1)
    return d.m.paired_day_interval(delta,days[keep])


def fit_predict(data,groups,tr,va,te):
    """Same deterministic fixed SGD learner, train-only scaling and mask."""
    def get(rows):return np.column_stack([data["blocks"][g][rows] for g in groups])
    fit=hist.stats(get,tr)
    if not fit["keep"].any():raise ValueError("No fit-supported features")
    model=SGDClassifier(loss="log_loss",alpha=.001,average=True,random_state=SEED,
                        learning_rate="constant",eta0=.001)
    weights=np.zeros(len(data["days"]));weights[tr]=d.m.day_weights(data["days"][tr])
    rng=np.random.default_rng(SEED)
    day_index=np.unique(data["days"],return_inverse=True)[1]
    with threadpool_limits(limits=1):
        for _ in range(EPOCHS):
            for rows in hist.batches(hist.shuffled_sessions(tr,day_index,rng)):
                model.partial_fit(hist.scaled(get,rows,fit),data["y"][rows],
                                  classes=np.arange(3),sample_weight=weights[rows])
        def predict(rows):
            # sklearn can return float32 probabilities. Convert to float64
            # and normalize once before computing probability metrics.
            prob=np.concatenate([model.predict_proba(hist.scaled(get,r,fit))
                                 for r in hist.batches(rows)]).astype(np.float64)
            total=prob.sum(axis=1,keepdims=True)
            if not np.isfinite(prob).all() or np.any(prob<0) or np.any(total<=0):
                raise ValueError("Invalid predicted class probabilities")
            return prob/total
        return predict(va),predict(te),int(fit["keep"].sum())


def evaluate(data,splits,progress=print):
    days=data["days"];y=data["y"];observed=data["observed"]
    partitions=[]
    for part in splits:
        rows=np.flatnonzero(np.isin(days,part)&observed)
        if len(set(days[rows]))<15 or set(y[rows])!={0,1,2}:
            raise ValueError("Insufficient three-class chronological support")
        partitions.append(rows)
    tr,va,te=partitions
    configs={"A":("A",),"B":("A","B"),"C":("A","B","C")}
    parents={"A":"prior","B":"A","C":"B"}
    blocked={}
    def enough(group):
        return all(len(set(days[rows[data["support"][group][rows]]]))>=n
                   for rows,n in zip((tr,va),MIN_SUPPORT))
    for group in ("D_verified","D_estimated"):
        if enough(group):
            configs[group]=(*configs["C"],group);parents[group]="C"
        else:blocked[group]="insufficient_asof_training_and_validation_weight_support"
    # Preserve explicit separation of the official and estimated tests.
    # Downstream groups add to the verified lane if available, otherwise
    # the estimated lane, otherwise C. Choice uses no evaluation outcomes.
    parent=next((g for g in ("D_verified","D_estimated") if g in configs),"C")
    configs["E"]=(*configs[parent],"E");parents["E"]=parent
    configs["F"]=(*configs["E"],"F");parents["F"]="E"
    blocked["G"]="no_verified_historical_futures_contract_and_roll_source_adapter"
    prior=np.asarray([d.m._avg(y[tr]==k,days[tr]) for k in range(3)])
    pred={"prior":(np.tile(prior,(len(va),1)),np.tile(prior,(len(te),1)))}
    records={}
    for group,features in configs.items():
        progress("FIT "+group+" "+",".join(features))
        pv,pt,n=fit_predict(data,features,tr,va,te)
        pred[group]=(pv,pt)
        r={"groups":list(features),"parent":parents[group],"train_supported_columns":n,
           "fit_rows":len(tr),"fit_days":len(set(days[tr])),"scores":{}}
        for label,rows,prob,ref in (("validation",va,pv,pred[parents[group]][0]),
                                    ("evaluation",te,pt,pred[parents[group]][1])):
            support=data["support"][group][rows]
            r["scores"][label]={"all_common_observed":metrics(prob,y[rows],days[rows]),
                "paired_minus_parent":paired(prob,ref,y[rows],days[rows]),
                "new_group_supported_rows":int(support.sum()),
                "new_group_supported_days":len(set(days[rows[support]])),
                "on_new_group_supported":metrics(prob[support],y[rows[support]],days[rows[support]]),
                "paired_minus_parent_on_supported":paired(prob,ref,y[rows],days[rows],support)}
        records[group]=r
    rank=sorted(records,key=lambda g:records[g]["scores"]["validation"]["all_common_observed"]["three_class_brier"])
    # Scoring all frozen variants is descriptive; ranking only on validation.
    return {"models":records,"blocked":blocked,"weight_parent_for_E":parent,
            "validation_ranking":rank,"prior":{label:metrics(p,y[rows],days[rows])
                for label,p,rows in (("validation",pred["prior"][0],va),("evaluation",pred["prior"][1],te))},
            "common_rows":{label:{"scheduled":int(np.isin(days,part).sum()),"observed":len(rows),
                                  "unobserved":int((np.isin(days,part)&~observed).sum())}
                           for label,part,rows in zip(("training","validation","evaluation"),splits,partitions)}}


def run(root,manifest_path,audit_path,progress=print):
    service.DATA=root/"data"
    if not service.DATA.is_dir():raise ValueError("Shared data directory unavailable")
    manifest,manifest_hash=read_json(manifest_path)
    audit,audit_hash=read_json(audit_path)
    start=date.fromisoformat(manifest["from_inclusive"]);stop=date.fromisoformat(manifest["to_exclusive"])
    if not 120<=(stop-start).days<=hist.MAX_HISTORY_DAYS or stop>datetime.now(d.h.IST).date():
        raise ValueError("Invalid completed V4 date interval")
    index,stocks,membership,weights,peers,_,source=d.m.load_sources(start,stop,wings=None,index_only=False,progress=progress)
    splits=split_scope(manifest,sorted(index))
    regular=set(audit["calendar"]["regular_expected_dates"])
    estimated,est_meta=estimate_weights(sorted(index),membership,index,stocks,regular)
    global_archive=hist.load_global(start,stop,sorted(index),progress)
    data=assemble(index,stocks,membership,weights,estimated,peers,global_archive,splits,progress)
    source["all_global"]=global_archive.evidence
    source["all_global"]["factor_receipt_hashes"]=sorted(global_archive.receipts)
    result=evaluate(data,splits,progress)
    return {"version":VERSION,"state":"feature_ablation_completed","v4_date_manifest_sha256":manifest_hash,
            "underlying_audit_sha256":audit_hash,"from_inclusive":str(start),"to_exclusive":str(stop),
            "dates":splits,"horizon_minutes":HORIZON,"decision_stride_minutes":STRIDE,"delayed_entry_minutes":d.DELAY,
            "deadband_bps":d.DEADBAND_BPS,"classes":["DOWN","FLAT","UP"],
            "learner":"fixed three-class averaged logistic SGD; no hyperparameter search",
            "epochs":EPOCHS,"seed":SEED,"weight_estimation":est_meta,"source_evidence":source,
            "group_columns":data["names"],"bank_identities":data["bank_identities_frozen_before_first_fold"],
            "selection":"validation three-class Brier; evaluation descriptive only; lower Brier better",
            "limitations":["Same date partitions as V4, different sampled decision rows and learner; no direct V4 score comparison.",
                           "Archived prices/global availability and prior-weight estimates are retrospective, not live receipt certification.",
                           "D_verified means source-backed weights available as of the historical decision; monthly snapshots are not exact daily weights.",
                           "E/F parent explicitly falls back to estimated weights or C if verified weights are unsupported.",
                           "Incremental ordering matters; this is a linear screen, not proof of neural-model feature value.",
                           "Final dates were previously used for other research; not a new untouched prospective holdout.",
                           "No futures adapter, options, execution, RL, price mutations or model promotion."],
            **result,"provider_requests":0,"trade_qualified":False,"broker_orders_enabled":False}


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--shared-root",type=Path,default=service.ROOT)
    p.add_argument("--v4-manifest",type=Path,required=True)
    p.add_argument("--underlying-report",type=Path,required=True)
    a=p.parse_args()
    root=a.shared_root.resolve()
    report=run(root,a.v4_manifest,a.underlying_report,lambda s:print(s,flush=True))
    out=root/"results"/("banknifty_feature_groups_"+uuid.uuid4().hex+".json")
    out.parent.mkdir(parents=True,exist_ok=True)
    with out.open("x",encoding="utf-8") as f:json.dump(report,f,indent=2,allow_nan=False)
    compact={"blocked":report["blocked"],"weight_parent_for_E":report["weight_parent_for_E"],
             "common_rows":report["common_rows"],"validation_ranking":report["validation_ranking"],
             "models":{g:{"groups":r["groups"],"parent":r["parent"],"scores":r["scores"]}
                       for g,r in report["models"].items()}}
    print("FEATURE GROUP RESULTS "+json.dumps(compact,indent=2),flush=True)
    print("REPORT "+str(out),flush=True)


if __name__=="__main__":main()
