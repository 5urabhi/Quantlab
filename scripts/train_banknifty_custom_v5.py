"""Train the custom V5 market-dynamics model, without option data or orders.

The old V4 evaluation period is never loaded. Fit, epoch selection and
calibration are disjoint chronological blocks inside the original training
period. The old validation block is a reused retrospective check only.
"""
import argparse
from datetime import date, datetime
from hashlib import sha256
from pathlib import Path
from importlib.util import find_spec
import json
import uuid

import numpy as np
from sklearn.linear_model import LogisticRegression
from threadpoolctl import threadpool_limits

from scripts import benchmark_banknifty_feature_groups as fg
from scripts import benchmark_banknifty_v5 as v5
from scripts import benchmark_market_dynamics as d
from scripts import market_dynamics_history as hist
from scripts import v5_input_fingerprint as fp
from workstation_api import service

VERSION = "banknifty_custom_market_dynamics_v5_1"
HISTORY = 12
STRIDE = 5
BARRIER_BPS = 10.
TARGET_SCALE = 10.
SEED = 42
MAGNITUDE_NAMES = ("signed_return", "absolute_return", "upward_excursion", "downward_excursion")


def partitions(parts):
    training, retrospective, excluded = parts
    if len(training) < 100 or len(retrospective) < 15:
        raise ValueError("Insufficient chronological V5 sessions")
    return {"fit": training[:-40], "early": training[-40:-20],
            "calibration": training[-20:], "retrospective": retrospective,
            "excluded": excluded}


def history_indices(days, minutes, steps=HISTORY, stride=STRIDE):
    """Exact earlier decision clocks, never across sessions or through gaps."""
    unique, day_idx = np.unique(days, return_inverse=True)
    grid = np.full((len(unique), d.MINUTES), -1, dtype=np.int32)
    if len(set(zip(days.tolist(), minutes.tolist()))) != len(days):
        raise ValueError("Duplicate decision anchor")
    grid[day_idx, minutes] = np.arange(len(days))
    want = minutes[:, None] - stride*np.arange(steps-1, -1, -1)[None, :]
    ix = grid[day_idx[:, None], np.maximum(want, 0)]
    valid = (want >= 0) & (ix >= 0)
    return np.maximum(ix, 0), valid


def passage_labels(a, minutes, horizons, observed, barrier=BARRIER_BPS):
    """Symmetric entry-relative bps barriers, delayed entry open.

    Lower=0, neither=1, upper=2. If both barriers touch within one OHLC
    candle and its open does not resolve the order, withhold the label.
    Exit open is included but its subsequent high/low is not. Observed
    masks require the original complete target path, even for an early hit.
    Timing is a minute-resolution upper bound divided by horizon.
    """
    if not 0 < barrier < 1000:
        raise ValueError("Invalid passage barrier")
    left = minutes + 1 + d.DELAY
    ref = a[np.minimum(left, len(a)-1), 0]
    upper, lower = ref[:,None]*(1+barrier/10000), ref[:,None]*(1-barrier/10000)
    idx = np.minimum(left[:,None]+np.arange(max(horizons)+1), len(a)-1)
    o, h, l = a[idx,0], a[idx,1], a[idx,2]
    ou, od = o>=upper, o<=lower
    hu, ld = h>=upper, l<=lower
    # An opening gap through a barrier is ordered before intrabar extremes.
    event = np.where(ou,2,np.where(od,0,np.where(hu&ld,3,np.where(hu,2,np.where(ld,0,1)))))
    exit_event = np.where(ou,2,np.where(od,0,1))
    labels = np.ones(observed.shape, dtype=np.int64)
    valid = observed.copy()
    timing = np.zeros(observed.shape, dtype=np.float32)
    for k,horizon in enumerate(horizons):
        path = np.column_stack((event[:,:horizon],exit_event[:,horizon]))
        touches = path != 1
        first = touches.argmax(1)
        any_hit = touches.any(1)
        kind = np.where(any_hit,path[np.arange(len(path)),first],1)
        valid[:,k] &= kind!=3
        labels[:,k] = np.where(valid[:,k],kind,1)
        hit = valid[:,k] & any_hit
        timing[hit,k] = np.minimum(first[hit]+1,horizon)/horizon
    return labels, valid, timing


def attach_passage(data, index):
    y = np.ones(data["observed_by_horizon"].shape,np.int64)
    valid = np.zeros_like(y,bool)
    timing = np.zeros_like(y,np.float32)
    for day in np.unique(data["days"]):
        rows = np.flatnonzero(data["days"]==day)
        y[rows],valid[rows],timing[rows] = passage_labels(
            index[day],data["minutes"][rows],data["horizons"],data["observed_by_horizon"][rows])
    data["passage"],data["passage_valid"],data["timing"] = y,valid,timing


def fit_normalizer(x, rows):
    """Fit per-channel mean/std on earlier fit observations only."""
    a = x[rows].reshape(-1,x.shape[-1]).astype(np.float64)
    good = np.isfinite(a)
    n = good.sum(0)
    safe = np.where(good,a,0.)
    mean = safe.sum(0)/np.maximum(n,1)
    variance = np.where(good,(safe-mean)**2,0.).sum(0)/np.maximum(n,1)
    known = n >= 20
    scale = np.maximum(np.sqrt(variance),1e-4)
    return {"mean":mean.astype(np.float32),"scale":scale.astype(np.float32),"known":known}


def packed(x, fit):
    good = np.isfinite(x) & fit["known"]
    z = np.clip(np.where(good,(x-fit["mean"])/fit["scale"],0),-8,8)
    return np.concatenate((z,good),axis=-1).astype(np.float32)


def prepare_inputs(data, fit_rows, *, frozen=None):
    blocks = data["blocks"]
    n = len(data["bank_identities_frozen_before_first_fold"])
    bank = blocks["C"][:,:n*len(fg.BANK_FIELDS)].reshape(-1,n,len(fg.BANK_FIELDS))
    valid = (bank[:,:,8]==1)&(bank[:,:,9]==1)&(bank[:,:,10]==1)
    numeric = np.where(valid[:,:,None],bank[:,:,:8],np.nan)
    technical = np.column_stack((blocks["B"],blocks["A"][:,-1],blocks["C"][:,n*len(fg.BANK_FIELDS):],v5.pattern_features(data)))
    raw = blocks["A"][:,:fg.RAW_LOOKBACK*4].reshape(-1,fg.RAW_LOOKBACK,4)
    arrays = {"candle":raw,"technical":technical,"banks":numeric,"peers":blocks["E"],"global_features":blocks["F"]}
    if frozen is None:
        fits = {key:fit_normalizer(x,fit_rows) for key,x in arrays.items()}
    else:
        if set(frozen["normalizers"]) != set(arrays):
            raise ValueError("Checkpoint normalizer schema differs")
        fits = {}
        for key,x in arrays.items():
            f=frozen["normalizers"][key]
            if set(f)!={"mean","scale","known"}:
                raise ValueError("Invalid checkpoint normalizer")
            f={name:np.asarray(value,dtype=bool if name=="known" else np.float32)
               for name,value in f.items()}
            if any(v.shape!=(x.shape[-1],) for v in f.values()) or not (
                np.isfinite(f["mean"]).all() and np.isfinite(f["scale"]).all()
                and (f["scale"]>0).all()):
                raise ValueError("Invalid checkpoint channel statistics")
            fits[key]=f
    values = {key:packed(x,fits[key]) for key,x in arrays.items()}
    ix,hist_valid = history_indices(data["days"],data["minutes"])
    # Unknown bank channels never become available just because score data exists.
    bank_known = valid[fit_rows].any(0) if frozen is None else np.asarray(frozen["bank_known"],bool)
    if bank_known.shape!=(n,):
        raise ValueError("Invalid checkpoint bank mask")
    valid &= bank_known[None,:]
    return values,valid,ix,hist_valid,fits,bank_known


def inputs(prepared, rows):
    values,valid,ix,hist_valid,_,_ = prepared
    h = ix[rows]
    hv = hist_valid[rows]
    return (values["candle"][rows],values["technical"][h]*hv[:,:,None],
            values["banks"][h]*hv[:,:,None,None],valid[h]&hv[:,:,None],
            values["peers"][h]*hv[:,:,None],values["global_features"][h]*hv[:,:,None],hv)


def rows_for(data, dates):
    return np.flatnonzero(np.isin(data["days"],dates)&data["observed_by_horizon"].any(1))


def device_for(torch, name):
    if name=="auto":
        name="cuda" if torch.cuda.is_available() else "cpu"
    if name=="cuda" and not torch.cuda.is_available():
        raise RuntimeError("CUDA requested but unavailable in the existing PyTorch environment")
    return torch.device(name)


def train_network(data, splits, *, epochs, batch, width, threads, device_name, progress):
    torch,_ = d.seq._torch()
    from workstation_api.market_dynamics_v5 import MarketDynamicsV5,joint_loss
    torch.set_num_threads(threads)
    torch.manual_seed(SEED)
    device=device_for(torch,device_name)
    if device.type=="cuda":
        torch.cuda.manual_seed_all(SEED)
        torch.set_float32_matmul_precision("high")
    rng=np.random.default_rng(SEED)
    tr,early,cal,score=(rows_for(data,splits[k]) for k in ("fit","early","calibration","retrospective"))
    for rows,minimum in ((tr,40),(early,15),(cal,15),(score,15)):
        if len(np.unique(data["days"][rows]))<minimum:
            raise ValueError("Insufficient observed sessions in neural partition")
    for k,h in enumerate(data["horizons"]):
        for rows in (tr,early,cal):
            ix=rows[data["observed_by_horizon"][rows,k]]
            if set(data["classes_by_horizon"][ix,k])!={0,1,2}:
                raise ValueError("Insufficient three-class support for horizon "+str(h))
    prepared=prepare_inputs(data,tr)
    vals=prepared[0]
    config={"banks":vals["banks"].shape[1],"bank_features":vals["banks"].shape[-1],
            "technical":vals["technical"].shape[-1],"peers":vals["peers"].shape[-1],
            "global_features":vals["global_features"].shape[-1],"horizons":list(data["horizons"]),
            "width":width,"experts":4}
    model=MarketDynamicsV5(**config).to(device)
    optimizer=torch.optim.AdamW(model.parameters(),lr=.0008,weight_decay=.01)
    weights=np.zeros(len(data["days"]),np.float32)
    weights[tr]=d.m.day_weights(data["days"][tr])
    weights[early]=d.m.day_weights(data["days"][early])
    target=data["targets"]
    magnitude=np.stack((target[:,:,0],np.abs(target[:,:,0]),target[:,:,1],target[:,:,2]),axis=-1)/TARGET_SCALE
    def tensor(x):
        return torch.from_numpy(np.ascontiguousarray(x)).to(device)
    def forward(rows):
        return model(*(tensor(x) for x in inputs(prepared,rows)))
    def loss(out,rows):
        return joint_loss(out,tensor(data["classes_by_horizon"][rows]),
                          tensor(magnitude[rows]),tensor(data["observed_by_horizon"][rows]),
                          tensor(data["passage"][rows]),tensor(data["passage_valid"][rows]),
                          tensor(data["timing"][rows]),tensor(weights[rows]))
    best=None
    best_loss=float("inf")
    best_epoch=0
    log=[]
    progress(f"CUSTOM V5 device={device} parameters={sum(p.numel() for p in model.parameters()):,} fit={len(tr)} early={len(early)} cal={len(cal)} score={len(score)}")
    for epoch in range(1,epochs+1):
        model.train()
        order=rng.permutation(tr)
        sums={}
        for i in range(0,len(order),batch):
            rows=order[i:i+batch]
            optimizer.zero_grad(set_to_none=True)
            value,components=loss(forward(rows),rows)
            if not torch.isfinite(value):
                raise RuntimeError("Nonfinite custom V5 loss")
            value.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(),1.)
            optimizer.step()
            for key,val in {"total":value,**components}.items():
                sums[key]=sums.get(key,0.)+float(val.detach().cpu())*len(rows)
        model.eval()
        total=0.
        with torch.no_grad():
            for i in range(0,len(early),batch):
                rows=early[i:i+batch]
                value,_=loss(forward(rows),rows)
                total+=float(value.cpu())*len(rows)
        val=total/len(early)
        if not np.isfinite(val):
            raise RuntimeError("Nonfinite early-selection loss")
        log.append({"epoch":epoch,"fit_loss":{k:v/len(tr) for k,v in sums.items()},"early_joint_loss":val})
        progress(f"CUSTOM V5 epoch {epoch}/{epochs} fit={sums['total']/len(tr):.6f} early={val:.6f}")
        if val<best_loss-1e-6:
            best_loss=val
            best_epoch=epoch
            best={k:v.detach().cpu().clone() for k,v in model.state_dict().items()}
        elif epoch-best_epoch>=4:
            break
    if best is None:
        raise RuntimeError("No finite checkpoint")
    model.load_state_dict(best)
    def predict(rows):
        result={}
        model.eval()
        with torch.no_grad():
            for i in range(0,len(rows),batch):
                out=forward(rows[i:i+batch])
                vals={k:out[k].float().cpu().numpy() for k in ("movement","sign","magnitude","timing","gate")}
                vals["passage"]=out["passage"].float().softmax(-1).cpu().numpy()
                vals["bank_attention"]=out["bank_attention"][:,-1].float().cpu().numpy()
                for k,v in vals.items():
                    result.setdefault(k,[]).append(v)
        result={k:np.concatenate(v) for k,v in result.items()}
        if not all(np.isfinite(v).all() for v in result.values()):
            raise RuntimeError("Nonfinite custom V5 prediction")
        return result
    input_fingerprint=fp.fingerprint(data,{k:splits[k] for k in ("fit","early","calibration","retrospective")},prepared)
    checkpoint={"model":best,"architecture":config,"history_steps":HISTORY,"stride_minutes":STRIDE,
                "target_scale_bps":TARGET_SCALE,"barrier_bps":BARRIER_BPS,
                "feature_groups":data["names"],"bank_identities":data["bank_identities_frozen_before_first_fold"],
                "pattern_features":list(v5.PATTERN_NAMES),
                "normalizers":{k:{name:value.tolist() for name,value in f.items()} for k,f in prepared[4].items()},
                "bank_known":prepared[5].tolist(),"input_fingerprint":input_fingerprint}
    return checkpoint,log,best_epoch,tr,cal,score,predict(cal),predict(score),str(device)


def calibrate(cal_logits, cal_y, days, score_logits):
    v5.require_binary(cal_y,days,10,"neural calibration")
    clf=LogisticRegression(C=1.,random_state=SEED)
    clf.fit(cal_logits.reshape(-1,1),cal_y,sample_weight=d.m.day_weights(days))
    p=clf.predict_proba(score_logits.reshape(-1,1))[:,1]
    return p,{"slope":float(clf.coef_[0,0]),"intercept":float(clf.intercept_[0])}


def passage_metrics(data,k,tr,score,pred):
    mask=data["passage_valid"][:,k]
    train=tr[mask[tr]]
    test=mask[score]
    if not len(train) or not test.any():
        return {"state":"insufficient_resolved_paths"}
    rows=score[test]
    y=data["passage"][rows,k]
    days=data["days"][rows]
    p=pred["passage"][test,k]
    prior=d.m._avg(np.eye(3)[data["passage"][train,k]],data["days"][train])
    ref=np.tile(prior,(len(rows),1))
    result={"rows":len(rows),"days":len(np.unique(days)),
            "ambiguous_observed_paths":int((data["observed_by_horizon"][score,k]&~test).sum()),
            "brier":float(d.m._avg(np.sum((p-np.eye(3)[y])**2,axis=1),days)),
            "training_prior_brier":float(d.m._avg(np.sum((ref-np.eye(3)[y])**2,axis=1),days)),
            "minus_prior":fg.paired(p,ref,y,days),
            "accuracy":float(d.m._avg(p.argmax(1)==y,days)),
            "class_counts":np.bincount(y,minlength=3).tolist(),
            "forecast_mass":d.m._avg(p,days).tolist(),"probabilities":"uncalibrated"}
    hit=y!=1
    fit_hit=train[data["passage"][train,k]!=1]
    if hit.any() and len(fit_hit):
        horizon=data["horizons"][k]
        actual=data["timing"][rows[hit],k]*horizon
        ptime=pred["timing"][test,k][hit]*horizon
        baseline=np.median(data["timing"][fit_hit,k])*horizon
        result["conditional_hit_timing_mae_minutes"]=float(d.m._avg(np.abs(ptime-actual),days[hit]))
        result["training_median_timing_mae_minutes"]=float(d.m._avg(np.abs(baseline-actual),days[hit]))
    return result


def assess(data,tr,cal,score,cp,sp,threads,progress):
    days=data["days"]
    reports,calibrators={},{}
    lightgbm=find_spec("lightgbm") is not None
    matrix=v5.views(data)["context"] if lightgbm else None
    for k,h in enumerate(data["horizons"]):
        progress(f"CUSTOM V5 assessing horizon {h}")
        y=data["classes_by_horizon"][:,k]
        material=y!=1
        observed=data["observed_by_horizon"][:,k]
        fit=tr[observed[tr]]
        cm=observed[cal]
        sm=observed[score]
        ca=cal[cm]
        sc=score[sm]
        if len(np.unique(days[sc]))<15:
            reports[str(h)]={"state":"insufficient_retrospective_support"}
            continue
        cs=cm&material[cal]
        move,mcal=calibrate(cp["movement"][cm,k],material[ca].astype(int),days[ca],sp["movement"][sm,k])
        sign,scal=calibrate(cp["sign"][cs,k],(y[cal[cs]]==2).astype(int),days[cal[cs]],sp["sign"][sm,k])
        calibrators[str(h)]={"movement":mcal,"sign":scal}
        p=v5.compose(move,sign)
        ref=v5.two_heads("prior",None,data,y,fit,ca,sc,threads)
        rates=v5.base_rates(y,days,fit)
        result=v5.scores(move,sign,p,y[sc],days[sc],ref,rates)
        result["clock_prior"]=v5.scores(*ref,y[sc],days[sc],ref,rates)
        if lightgbm:
            base=v5.two_heads("lightgbm",matrix,data,y,fit,ca,sc,threads)
            result["lightgbm_reference"]=v5.scores(*base,y[sc],days[sc],ref,rates)
            result["minus_lightgbm_joint_brier"]=fg.paired(p,base[2],y[sc],days[sc])
        else:
            result["lightgbm_reference"]={"state":"optional_dependency_unavailable"}
        mag=sp["magnitude"][sm,k]*TARGET_SCALE
        target=data["targets"][:,k]
        actual=np.column_stack((target[:,0],np.abs(target[:,0]),target[:,1],target[:,2]))
        mag_report={}
        for j,name in enumerate(MAGNITUDE_NAMES):
            e=np.abs(mag[:,j]-actual[sc,j])
            base=np.abs(np.median(actual[fit,j])-actual[sc,j])
            mag_report[name]={"mae_bps":float(d.m._avg(e,days[sc])),
                              "training_median_mae_bps":float(d.m._avg(base,days[sc])),
                              "minus_median":d.m.paired_day_interval(e-base,days[sc])}
        result["magnitude"]=mag_report
        result["passage"]=passage_metrics(data,k,tr,score,sp)
        result["latent_expert_mean_mass"]=d.m._avg(sp["gate"][sm,k],days[sc]).tolist()
        att=sp["bank_attention"][sm]
        n=att.shape[-1]//2
        result["mean_attention_current_and_previous"]={identity:float(value)
            for identity,value in zip(data["bank_identities_frozen_before_first_fold"],d.m._avg(att[:,:n]+att[:,n:],days[sc]))}
        result["availability"]={"banks":float(d.m._avg(data["support"]["C"][sc],days[sc])),
                                "peers":float(d.m._avg(data["support"]["E"][sc],days[sc])),
                                "global":float(d.m._avg(data["support"]["F"][sc],days[sc]))}
        result["mean_predictive_entropy_nats"]=float(d.m._avg(-np.sum(p*np.log(np.maximum(p,1e-12)),axis=1),days[sc]))
        reports[str(h)]=result
    return reports,calibrators


def run(root,manifest_path,audit_path,*,horizons,epochs,batch,width,threads,device,progress=print):
    if not horizons or len(set(horizons))!=len(horizons) or any(h not in v5.HORIZONS for h in horizons):
        raise ValueError("Invalid horizons")
    if not 1<=epochs<=60 or not 16<=batch<=512 or width not in (64,96,128) or not 1<=threads<=4:
        raise ValueError("Invalid bounded training configuration")
    # Check optional PyTorch before assembling a large data grid.
    torch,_=d.seq._torch()
    device_for(torch,device)
    service.DATA=root/"data"
    if not service.DATA.is_dir():
        raise ValueError("Shared data directory unavailable")
    manifest,mhash=fg.read_json(manifest_path)
    audit,ahash=fg.read_json(audit_path)
    if "calendar" not in audit:
        raise ValueError("Underlying audit missing calendar evidence")
    parts=v5.development_scope(manifest)
    split=partitions(parts)
    start=date.fromisoformat(manifest["from_inclusive"])
    stop=date.fromisoformat(parts[2][0])
    if not 120<=(stop-start).days<=hist.MAX_HISTORY_DAYS or stop>datetime.now(d.h.IST).date():
        raise ValueError("Invalid historical interval")
    progress("CUSTOM V5 excludes all previously evaluated dates from "+str(stop))
    index,stocks,membership,_,peers,_,source=d.m.load_sources(start,stop,wings=None,index_only=False,progress=progress)
    if sorted(index)!=parts[0]+parts[1]:
        raise ValueError("Observed dates differ from frozen V4 development scope")
    archive=hist.load_global(start,stop,sorted(index),progress)
    data=fg.assemble(index,stocks,membership,{}, {},peers,archive,parts,progress,horizons=horizons,stride=STRIDE)
    if set(data["days"])&set(split["excluded"]):
        raise ValueError("Excluded dates entered feature assembly")
    attach_passage(data,index)
    source["all_global"]=archive.evidence
    source["all_global"]["factor_receipt_hashes"]=sorted(archive.receipts)
    with threadpool_limits(limits=threads):
        checkpoint,log,best,tr,cal,score,cp,sp,actual_device=train_network(
            data,split,epochs=epochs,batch=batch,width=width,threads=threads,device_name=device,progress=progress)
        results,calibrators=assess(data,tr,cal,score,cp,sp,threads,progress)
    checkpoint.update(version=VERSION,calibrators=calibrators,manifest_sha256=mhash,
                      audit_sha256=ahash,fit_dates=split["fit"],early_dates=split["early"],
                      calibration_dates=split["calibration"],last_historical_date=parts[1][-1])
    out=root/"results"/("banknifty_custom_v5_"+uuid.uuid4().hex)
    out.mkdir(parents=True,exist_ok=False)
    path=out/"checkpoint.pt"
    torch.save(checkpoint,path)
    digest=sha256(path.read_bytes()).hexdigest()
    report={"version":VERSION,"state":"retrospective_research_only",
            "device":actual_device,"architecture":checkpoint["architecture"],"training_log":log,
            "parameter_count":sum(x.numel() for x in checkpoint["model"].values()),
            "best_epoch":best,"split_dates":split,"manifest_sha256":mhash,"underlying_audit_sha256":ahash,
            "source_evidence":source,"input_fingerprint":checkpoint["input_fingerprint"],"results":results,"checkpoint_sha256":digest,
            "checkpoint":"checkpoint.pt","calibrators":calibrators,
            "horizons_minutes":list(horizons),"barrier_bps":BARRIER_BPS,
            "decision_stride_minutes":STRIDE,"entry_delay_minutes":d.DELAY,
            "deadband_bps":d.DEADBAND_BPS,"provider_requests":0,"broker_orders_enabled":False,
            "trade_qualified":False,
            "limitations":["Old validation is a reused retrospective check, not a new holdout.",
                "Single fixed architecture/seed; latent expert routing is not a validated named regime or causal attribution.",
                "Predictive entropy is not epistemic uncertainty; passage probabilities are uncalibrated.",
                "First passage uses symmetric bps barriers; simultaneous ambiguous OHLC hits are withheld, not inferred.",
                "Median magnitude forecasts are not a coherent joint price distribution.",
                "No live inference recorder, futures, verified weight inputs, options or execution."]}
    with (out/"report.json").open("x",encoding="utf-8") as f:
        json.dump(report,f,indent=2,allow_nan=False)
    progress("CUSTOM V5 RESULTS "+json.dumps({h:{"direction_accuracy":r.get("conditional_sign_accuracy"),
        "direction_brier":r.get("conditional_sign_brier"),"movement_brier":r.get("movement_brier"),
        "selective":r.get("selective"),"passage":r.get("passage"),"magnitude":r.get("magnitude"),
        "lightgbm_direction_brier":r.get("lightgbm_reference",{}).get("conditional_sign_brier"),
        "state":r.get("state","scored")} for h,r in results.items()},indent=2,allow_nan=False))
    progress("REPORT "+str(out/"report.json"))
    progress("CHECKPOINT "+str(path))
    return report


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--shared-root",type=Path,default=service.ROOT)
    p.add_argument("--v4-manifest",type=Path,required=True)
    p.add_argument("--underlying-report",type=Path,required=True)
    p.add_argument("--horizons",default="5,15,30")
    p.add_argument("--epochs",type=int,default=12)
    p.add_argument("--batch",type=int,default=128)
    p.add_argument("--width",type=int,default=96)
    p.add_argument("--threads",type=int,default=2)
    p.add_argument("--device",choices=("auto","cpu","cuda"),default="auto")
    a=p.parse_args()
    run(a.shared_root.resolve(),a.v4_manifest,a.underlying_report,
        horizons=tuple(int(x) for x in a.horizons.split(",")),epochs=a.epochs,batch=a.batch,
        width=a.width,threads=a.threads,device=a.device,progress=lambda s:print(s,flush=True))


if __name__=="__main__":
    main()
