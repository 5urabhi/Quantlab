"""Diagnose V5 direction learning, not a trading backtest.

Audit the frozen checkpoint; test memorization, synthetic nonlinear signal and
shuffled controls; compare joint and sign-only objectives on identical earlier
historical splits. Never load the original V4 evaluation dates. No data writes
outside the new research report; no provider requests or broker orders.
"""
import argparse
from datetime import date, datetime
from hashlib import sha256
from pathlib import Path
import json
import uuid

import numpy as np
from scipy.special import expit
from threadpoolctl import threadpool_limits

from scripts import train_banknifty_custom_v5 as custom
from scripts import benchmark_banknifty_v5 as v5
from scripts import benchmark_banknifty_feature_groups as fg
from scripts import benchmark_market_dynamics as d
from scripts import market_dynamics_history as hist
from workstation_api import service

VERSION="custom_v5_learning_diagnostics_v1"
SEED=42


def digest(path):
    if path.is_symlink() or not path.is_file() or path.stat().st_size>128*1024**2:
        raise ValueError("Expected bounded original checkpoint")
    return sha256(path.read_bytes()).hexdigest()


def load_checkpoint(torch,path,manifest_hash,audit_hash):
    report,_=fg.read_json(path.parent/"report.json")
    if digest(path)!=report["checkpoint_sha256"]:
        raise ValueError("Checkpoint hash does not match original report")
    ck=torch.load(path,map_location="cpu",weights_only=True)
    if ck["version"]!=custom.VERSION or report["version"]!=custom.VERSION:
        raise ValueError("Unsupported checkpoint version")
    if ck["manifest_sha256"]!=manifest_hash or ck["audit_sha256"]!=audit_hash:
        raise ValueError("Checkpoint source manifest or audit differs")
    if ck["architecture"]!=report["architecture"] or ck["calibrators"]!=report["calibrators"]:
        raise ValueError("Checkpoint metadata differs from report")
    if ck["history_steps"]!=custom.HISTORY or ck["stride_minutes"]!=custom.STRIDE:
        raise ValueError("Checkpoint decision grid differs")
    return ck,report


def diagnostic_split(parts):
    training=parts[0]
    if len(training)<160:
        raise ValueError("Need at least 160 original training sessions")
    # New candidate comparisons never inspect the previously reported
    # retrospective block, let alone the excluded original V4 test dates.
    return {"fit":training[:-80],"early":training[-80:-60],
            "calibration":training[-60:-40],"score":training[-40:]}


def direction_metrics(p,y,days):
    from sklearn.metrics import roc_auc_score
    p=np.asarray(p,float);y=np.asarray(y,int)
    if not len(y):
        return {"state":"no_material_rows","rows":0}
    if not np.isfinite(p).all() or (p<0).any() or (p>1).any():
        raise ValueError("Invalid probabilities")
    w=d.m.day_weights(days)
    acc=float(np.average((p>=.5)==y,weights=w))
    q=np.clip(p,1e-8,1-1e-8)
    return {"rows":len(y),"days":len(np.unique(days)),
            "up_rate":float(np.average(y,weights=w)),
            "accuracy":acc,"brier":float(np.average((p-y)**2,weights=w)),
            "log_loss":float(np.average(-y*np.log(q)-(1-y)*np.log1p(-q),weights=w)),
            "auc":float(roc_auc_score(y,p,sample_weight=w)) if len(np.unique(y))==2 else None,
            "probability_std":float(np.std(p)),
            "probability_quantiles":np.quantile(p,[0,.05,.25,.5,.75,.95,1]).tolist(),
            "confidence_ge_60_fraction":float(np.average(np.maximum(p,1-p)>=.6,weights=w)),
            "constant_majority_accuracy_descriptive":max(float(np.average(y,weights=w)),1-float(np.average(y,weights=w)))}


def material_rows(data,rows,k):
    return rows[data["observed_by_horizon"][rows,k]&(data["classes_by_horizon"][rows,k]!=1)]


def config_from(prepared,horizons,width):
    a=prepared[0]
    return {"banks":a["banks"].shape[1],"bank_features":a["banks"].shape[-1],
            "technical":a["technical"].shape[-1],"peers":a["peers"].shape[-1],
            "global_features":a["global_features"].shape[-1],"horizons":list(horizons),
            "width":width,"experts":4}


def tensor_inputs(torch,prepared,rows,device):
    return tuple(torch.from_numpy(np.ascontiguousarray(x)).to(device) for x in custom.inputs(prepared,rows))


def predict(torch,model,prepared,rows,device,batch):
    model.eval()
    result=[]
    with torch.no_grad():
        for i in range(0,len(rows),batch):
            out=model(*tensor_inputs(torch,prepared,rows[i:i+batch],device))
            result.append(out["sign"].float().cpu().numpy())
    return np.concatenate(result)


def availability(data,prepared,rows):
    if not len(rows):
        return {"rows":0}
    valid=prepared[1][rows]
    counts=valid.sum(1)
    result={"rows":len(rows),"sessions":len(np.unique(data["days"][rows])),
            "mean_available_banks":float(counts.mean()),
            "no_available_banks_fraction":float((counts==0).mean()),
            "bank_observed_fraction_by_identity":dict(zip(data["bank_identities_frozen_before_first_fold"],valid.mean(0).tolist())),
            "history_steps_mean":float(prepared[3][rows].sum(1).mean()),
            "complete_history_fraction":float(prepared[3][rows].all(1).mean()),
            "group_support":{g:float(data["support"][g][rows].mean()) for g in ("A","B","C","E","F")},
            "groups":{}}
    for g in ("A","B","C","E","F"):
        x=data["blocks"][g][rows]
        finite=np.isfinite(x).mean(0)
        result["groups"][g]={"columns":len(finite),"never_observed_columns":int((finite==0).sum()),
                             "columns_ge_95pct_observed":int((finite>=.95).sum()),
                             "mean_finite_fraction":float(finite.mean()),
                             "least_covered_columns":[{"name":data["names"][g][i],"fraction":float(finite[i])}
                                                       for i in np.argsort(finite)[:8]]}
    return result


def direction_strata(data,rows,k,p,fit_rows):
    """Fixed clock bands and range thresholds estimated from fit data only."""
    y=(data["classes_by_horizon"][rows,k]==2).astype(int)
    days=data["days"][rows];minutes=data["minutes"][rows]
    raw=data["blocks"]["B"]
    col=data["names"]["B"].index("vol_15m_pct")
    vol=raw[:,col]
    fit=vol[fit_rows][np.isfinite(vol[fit_rows])]
    strata={"opening_30m":minutes<30,"morning_30_120m":(minutes>=30)&(minutes<120),
            "midday_120_300m":(minutes>=120)&(minutes<300),"late_300m_plus":minutes>=300,
            "bank_context_supported":data["support"]["C"][rows],
            "bank_context_unsupported":~data["support"]["C"][rows]}
    if len(fit)>=20:
        lo,hi=np.quantile(fit,[.25,.75])
        strata.update(low_observed_volatility=vol[rows]<=lo,high_observed_volatility=vol[rows]>=hi)
    result={}
    for name,mask in strata.items():
        if mask.sum()<30 or len(np.unique(days[mask]))<10:
            result[name]={"state":"insufficient_support","rows":int(mask.sum())}
        else:
            result[name]=direction_metrics(p[mask],y[mask],days[mask])
    return result


def audit_existing(torch,model,data,prepared,ck,report,split,device,batch,progress):
    out={"feature_coverage_by_year":{},"partitions":{},
         "frozen_normalization":{g:{"known_channels":int(f["known"].sum()),"channels":len(f["known"])}
                                  for g,f in prepared[4].items()},
         "calibration_parameters":ck["calibrators"]}
    for year in sorted({s[:4] for s in data["days"]}):
        out["feature_coverage_by_year"][year]=availability(data,prepared,np.flatnonzero(np.char.startswith(data["days"],year)))
    fit_rows=custom.rows_for(data,split["fit"])
    for name in ("fit","early","calibration","retrospective"):
        progress("DIAGNOSTIC frozen checkpoint "+name)
        rows=custom.rows_for(data,split[name])
        raw=predict(torch,model,prepared,rows,device,batch)
        result={"coverage":availability(data,prepared,rows),"horizons":{}}
        for k,h in enumerate(data["horizons"]):
            mask=data["observed_by_horizon"][rows,k]&(data["classes_by_horizon"][rows,k]!=1)
            rr=rows[mask];y=(data["classes_by_horizon"][rr,k]==2).astype(int)
            logits=raw[mask,k]
            par=ck["calibrators"][str(h)]["sign"]
            p=expit(logits);q=expit(logits*par["slope"]+par["intercept"])
            result["horizons"][str(h)]={"raw":direction_metrics(p,y,data["days"][rr]),
                                       "calibrated":direction_metrics(q,y,data["days"][rr]),
                                       "calibration_slope":par["slope"],
                                       "raw_logit_std":float(logits.std()) if len(logits) else None}
            if name in ("early","retrospective"):
                result["horizons"][str(h)]["calibrated_strata"]=direction_strata(data,rr,k,q,fit_rows)
        result["interpretation"]="in-sample calibration" if name=="calibration" else "historical diagnostic only"
        out["partitions"][name]=result
    out["original_report_best_epoch"]=report["best_epoch"]
    out["original_training_log"]=report["training_log"]
    out["strata_note"]="Overlapping descriptive strata; never used to select thresholds or candidates."
    return out


def balanced_sample(data,rows,k,count,rng):
    r=material_rows(data,rows,k)
    y=data["classes_by_horizon"][r,k]==2
    half=min(count//2,int(y.sum()),int((~y).sum()))
    if half<16:
        raise ValueError("Insufficient balanced memorization sample")
    return rng.permutation(np.r_[rng.choice(r[y],half,replace=False),rng.choice(r[~y],half,replace=False)])


def reset_seed(torch,seed,device):
    torch.manual_seed(seed)
    if device.type=="cuda":
        torch.cuda.manual_seed_all(seed)


def disable_dropout(torch,model):
    for module in model.modules():
        if isinstance(module,torch.nn.Dropout):
            module.p=0.


def small_train(torch,config,args,y,k,device,steps,progress,name,*,test=None):
    """No regularization; full-batch updates are epochs for this tiny set."""
    from workstation_api.market_dynamics_v5 import MarketDynamicsV5
    from torch.nn import functional as F
    reset_seed(torch,SEED,device)
    model=MarketDynamicsV5(**config).to(device)
    disable_dropout(torch,model)
    opt=torch.optim.AdamW(model.parameters(),lr=.002,weight_decay=0.)
    target=torch.as_tensor(y,dtype=torch.float32,device=device)
    trace=[]
    first=None
    marks={1,10,50,100,250,500,steps}
    for step in range(1,steps+1):
        model.train()
        opt.zero_grad(set_to_none=True)
        p=model(*args)["sign"][:,k]
        loss=F.binary_cross_entropy_with_logits(p,target)
        if not torch.isfinite(loss):
            raise RuntimeError("Nonfinite memorization loss")
        loss.backward()
        norm=float(torch.nn.utils.clip_grad_norm_(model.parameters(),10.).detach().cpu())
        if not np.isfinite(norm):
            raise RuntimeError("Nonfinite gradient")
        opt.step()
        with torch.no_grad():
            post=model(*args)["sign"][:,k]
            acc=float(((post>=0)==target.bool()).float().mean().cpu())
        if acc>=.99 and first is None:
            first=step
        if step in marks or first==step:
            row={"epoch":step,"loss":float(loss.detach().cpu()),"training_accuracy":acc,"gradient_norm":norm}
            if test is not None:
                with torch.no_grad():
                    p=model(*test[0])["sign"][:,k]
                    row["synthetic_unseen_accuracy"]=float(((p>=0)==test[1]).float().mean().cpu())
            trace.append(row)
            extra=f" unseen_acc={row['synthetic_unseen_accuracy']:.4f}" if test is not None else ""
            progress(f"DIAGNOSTIC {name} epoch {step}/{steps} acc={acc:.4f} grad={norm:.5g}"+extra)
        if first is not None and step>=max(50,first+10):
            break
    with torch.no_grad():
        final=float(((model(*args)["sign"][:,k]>=0)==target.bool()).float().mean().cpu())
        unseen=None if test is None else float(((model(*test[0])["sign"][:,k]>=0)==test[1]).float().mean().cpu())
    return {"rows":len(y),"epochs_run":step,"first_epoch_ge_99pct":first,
            "final_training_accuracy":final,"synthetic_unseen_accuracy":unseen,
            "trace":trace,"market_generalization_test":False}


def synthetic_inputs(torch,template,count,device,rng):
    # Independent, balanced noisy XOR in a known candle-independent channel
    # of the last technical snapshot. This is a wiring test, not market data.
    args=[torch.zeros((count,*x.shape[1:]),device=device,dtype=x.dtype) for x in template]
    bits=np.tile(np.array([[0,0],[0,1],[1,0],[1,1]]), (count//4,1))
    bits=bits[rng.permutation(count)]
    signal=(2*bits-1).astype(np.float32)+rng.normal(0,.1,bits.shape).astype(np.float32)
    args[1][:,-1,:2]=torch.as_tensor(signal,device=device)
    args[-1][:,-1]=True
    y=(bits[:,0]!=bits[:,1]).astype(np.int64)
    return tuple(args),y


def memorization(torch,config,data,prepared,rows,k,device,steps,count,progress):
    rng=np.random.default_rng(SEED)
    subset=balanced_sample(data,rows,k,count,rng)
    args=tensor_inputs(torch,prepared,subset,device)
    y=(data["classes_by_horizon"][subset,k]==2).astype(int)
    # Independent synthetic features and unseen synthetic labels.
    a,sy=synthetic_inputs(torch,args,128,device,rng)
    b,ty=synthetic_inputs(torch,args,128,device,rng)
    st=(b,torch.as_tensor(ty,dtype=torch.bool,device=device))
    return {"horizon":data["horizons"][k],
            "real_labels":small_train(torch,config,args,y,k,device,steps,progress,"real_labels"),
            "shuffled_labels":small_train(torch,config,args,rng.permutation(y),k,device,steps,progress,"shuffled_labels"),
            "synthetic_xor":small_train(torch,config,a,sy,k,device,steps,progress,"synthetic_xor",test=st)}


def targets(torch,data,rows,device):
    y=data["targets"][rows]
    mag=np.stack((y[:,:,0],np.abs(y[:,:,0]),y[:,:,1],y[:,:,2]),axis=-1)/custom.TARGET_SCALE
    arrays=(data["classes_by_horizon"][rows],mag,data["observed_by_horizon"][rows],
            data["passage"][rows],data["passage_valid"][rows],data["timing"][rows])
    return tuple(torch.from_numpy(np.ascontiguousarray(x)).to(device) for x in arrays)


def gradient_conflict(torch,model,prepared,data,rows,device):
    """Gradient agreement on shared trunk; descriptive minibatch diagnostic."""
    from workstation_api.market_dynamics_v5 import joint_loss
    # cuDNN's GRU inference forward does not retain the training reserve
    # required for backward. This probe needs deterministic eval-mode
    # gradients (dropout off), including repeated per-objective backwards.
    # Use the native autograd implementation for this small probe only.
    # Do not change the CUDA backend used by actual training.
    modes=[(module,module.training) for module in model.modules()]
    try:
        model.eval()
        with torch.enable_grad(), torch.backends.cudnn.flags(enabled=False):
            out=model(*tensor_inputs(torch,prepared,rows,device))
            w=torch.as_tensor(d.m.day_weights(data["days"][rows]),dtype=torch.float32,device=device)
            _,parts=joint_loss(out,*targets(torch,data,rows,device),w)
            prefixes=("bank.","index.","query.","key.","value.","peer.","global_context.","fusion.","temporal.","candle.","state.","router.","experts.","identity","lag","horizon.")
            params=[p for name,p in model.named_parameters() if name.startswith(prefixes)]
            flat={}
            for name,loss in parts.items():
                grads=torch.autograd.grad(loss,params,retain_graph=True,allow_unused=True)
                flat[name]=torch.cat([(g.detach().float() if g is not None else torch.zeros_like(p)).reshape(-1)
                                      for p,g in zip(params,grads)])
            norms={k:float(v.norm().cpu()) for k,v in flat.items()}
            a=flat["sign"]
            cos={k:(float((a@b/(a.norm()*b.norm())).cpu()) if norms["sign"]>0 and norms[k]>0 else None)
                 for k,b in flat.items() if k!="sign"}
            return {"rows":len(rows),"shared_gradient_norms":norms,"cosine_with_direction":cos,
                    "note":"Negative cosine indicates local gradient conflict, not proof of persistent interference."}
    finally:
        for module,training in modes:
            module.training=training


def score_logits(data,rows,raw):
    result={}
    for k,h in enumerate(data["horizons"]):
        mask=data["observed_by_horizon"][rows,k]&(data["classes_by_horizon"][rows,k]!=1)
        y=(data["classes_by_horizon"][rows[mask],k]==2).astype(int)
        result[str(h)]=direction_metrics(expit(raw[mask,k]),y,data["days"][rows[mask]])
    return result


def candidate(torch,data,prepared,config,split,device,batch,epochs,mode,seed,progress,*,initial_state=None):
    from workstation_api.market_dynamics_v5 import MarketDynamicsV5,joint_loss
    reset_seed(torch,seed,device)
    rng=np.random.default_rng(seed)
    tr,early,cal,score=(custom.rows_for(data,split[name]) for name in ("fit","early","calibration","score"))
    model=MarketDynamicsV5(**config).to(device)
    if initial_state is not None:
        model.load_state_dict(initial_state,strict=True)
    optimizer=torch.optim.AdamW(model.parameters(),lr=.0008,weight_decay=.01)
    weights=np.zeros(len(data["days"]),np.float32)
    weights[tr]=d.m.day_weights(data["days"][tr])
    probe=rng.choice(tr,min(4096,len(tr)),replace=False)
    gradient_rows=rng.choice(tr,min(batch,len(tr)),replace=False)
    conflict_start=gradient_conflict(torch,model,prepared,data,gradient_rows,device)
    best=None;best_epoch=0;best_brier=float("inf");trace=[]
    for epoch in range(1,epochs+1):
        model.train()
        order=rng.permutation(tr)
        sums={};grad_sum=0.
        for i in range(0,len(order),batch):
            rr=order[i:i+batch]
            out=model(*tensor_inputs(torch,prepared,rr,device))
            w=torch.as_tensor(weights[rr],device=device)
            joint,components=joint_loss(out,*targets(torch,data,rr,device),w)
            loss=joint if mode=="joint" else components["sign"]
            optimizer.zero_grad(set_to_none=True)
            loss.backward()
            norm=float(torch.nn.utils.clip_grad_norm_(model.parameters(),1.).detach().cpu())
            if not np.isfinite(norm) or not torch.isfinite(loss):
                raise RuntimeError("Nonfinite candidate training")
            optimizer.step()
            grad_sum+=norm*len(rr)
            for name,val in {"objective":loss,**components}.items():
                sums[name]=sums.get(name,0.)+float(val.detach().cpu())*len(rr)
        train_metrics=score_logits(data,probe,predict(torch,model,prepared,probe,device,batch))
        early_metrics=score_logits(data,early,predict(torch,model,prepared,early,device,batch))
        brier=float(np.mean([x["brier"] for x in early_metrics.values()]))
        trace.append({"epoch":epoch,"batch_loss":{k:v/len(tr) for k,v in sums.items()},
                      "mean_gradient_norm_before_clip":grad_sum/len(tr),
                      "fit_fixed_probe":train_metrics,"early":early_metrics,"mean_early_sign_brier":brier})
        accuracy=float(np.mean([x["accuracy"] for x in early_metrics.values()]))
        fit_accuracy=float(np.mean([x["accuracy"] for x in train_metrics.values()]))
        progress(f"DIAGNOSTIC {mode} seed={seed} epoch {epoch}/{epochs} fit_sign={sums['sign']/len(tr):.6f} fit_acc={fit_accuracy:.4f} early_acc={accuracy:.4f} early_sign_brier={brier:.6f} grad={grad_sum/len(tr):.5g}")
        if brier<best_brier-1e-7:
            best_brier=brier;best_epoch=epoch
            best={k:v.detach().cpu().clone() for k,v in model.state_dict().items()}
        elif epoch-best_epoch>=4:
            break
    model.load_state_dict(best)
    conflict_end=gradient_conflict(torch,model,prepared,data,gradient_rows,device)
    cp=predict(torch,model,prepared,cal,device,batch)
    sp=predict(torch,model,prepared,score,device,batch)
    result={};predictions={}
    for k,h in enumerate(data["horizons"]):
        cm=data["observed_by_horizon"][cal,k]&(data["classes_by_horizon"][cal,k]!=1)
        sm=data["observed_by_horizon"][score,k]&(data["classes_by_horizon"][score,k]!=1)
        ca,sc=cal[cm],score[sm]
        y=(data["classes_by_horizon"][:,k]==2).astype(int)
        fit=material_rows(data,tr,k)
        p,params=custom.calibrate(cp[cm,k],y[ca],data["days"][ca],sp[sm,k])
        prior=v5.clock_prior(data["minutes"],data["days"],y,fit,sc)
        predictions[str(h)]=(sc,p)
        result[str(h)]={"raw":direction_metrics(expit(sp[sm,k]),y[sc],data["days"][sc]),
                        "calibrated":direction_metrics(p,y[sc],data["days"][sc]),
                        "clock_prior":direction_metrics(prior,y[sc],data["days"][sc]),
                        "calibrated_minus_prior":d.m.paired_day_interval((p-y[sc])**2-(prior-y[sc])**2,data["days"][sc]),
                        "calibration":params,
                        "descriptive_strata":direction_strata(data,sc,k,p,tr)}
    return {"mode":mode,"seed":seed,"best_epoch":best_epoch,"trace":trace,
            "gradient_conflict_at_initialization":conflict_start,"gradient_conflict_at_selected_epoch":conflict_end,
            "historical_score":result},predictions


def paired_objectives(data,joint,direction):
    """Negative paired Brier difference favors direction-only, same rows."""
    out={}
    for k,h in enumerate(data["horizons"]):
        a,p=joint[str(h)];b,q=direction[str(h)]
        if not np.array_equal(a,b):
            raise ValueError("Candidate scoring rows differ")
        y=(data["classes_by_horizon"][a,k]==2).astype(int)
        out[str(h)]=d.m.paired_day_interval((q-y)**2-(p-y)**2,data["days"][a])
    return out


def run(root,manifest_path,audit_path,checkpoint_path,*,device_name,threads,batch,steps,count,epochs,seeds,progress=print):
    if not 1<=threads<=4 or not 16<=batch<=256 or not 50<=steps<=1000 or count not in (64,128,256) or not 1<=epochs<=30 or not 1<=len(seeds)<=3 or len(set(seeds))!=len(seeds):
        raise ValueError("Invalid bounded diagnostic settings")
    torch,_=d.seq._torch()
    torch.set_num_threads(threads)
    device=custom.device_for(torch,device_name)
    service.DATA=root/"data"
    manifest,mhash=fg.read_json(manifest_path)
    audit,ahash=fg.read_json(audit_path)
    ck,original=load_checkpoint(torch,checkpoint_path,mhash,ahash)
    if "calendar" not in audit:
        raise ValueError("Missing underlying calendar evidence")
    parts=v5.development_scope(manifest)
    old=custom.partitions(parts)
    if ck["fit_dates"]!=old["fit"] or ck["early_dates"]!=old["early"] or ck["calibration_dates"]!=old["calibration"]:
        raise ValueError("Checkpoint chronology differs")
    start=date.fromisoformat(manifest["from_inclusive"]);stop=date.fromisoformat(parts[2][0])
    if not 120<=(stop-start).days<=hist.MAX_HISTORY_DAYS or stop>datetime.now(d.h.IST).date():
        raise ValueError("Invalid historical interval")
    horizons=tuple(ck["architecture"]["horizons"])
    if tuple(original["horizons_minutes"])!=horizons or 15 not in horizons:
        raise ValueError("Expected original 15-minute diagnostic horizon")
    progress("DIAGNOSTIC excludes original evaluation from "+str(stop))
    index,stocks,membership,_,peers,_,source=d.m.load_sources(start,stop,wings=None,index_only=False,progress=progress)
    if sorted(index)!=parts[0]+parts[1]:
        raise ValueError("Observed dates differ from frozen manifest")
    archive=hist.load_global(start,stop,sorted(index),progress)
    data=fg.assemble(index,stocks,membership,{}, {},peers,archive,parts,progress,horizons=horizons,stride=custom.STRIDE)
    custom.attach_passage(data,index)
    source["all_global"]=archive.evidence
    source["all_global"]["factor_receipt_hashes"]=sorted(archive.receipts)
    if data["names"]!=ck["feature_groups"] or data["bank_identities_frozen_before_first_fold"]!=ck["bank_identities"] or list(v5.PATTERN_NAMES)!=ck["pattern_features"]:
        raise ValueError("Checkpoint input schema differs")
    # Stored normalizers and availability, not newly fitted statistics.
    from workstation_api.market_dynamics_v5 import MarketDynamicsV5
    old_rows=custom.rows_for(data,old["fit"])
    prepared=custom.prepare_inputs(data,old_rows,frozen=ck)
    model=MarketDynamicsV5(**ck["architecture"]).to(device)
    model.load_state_dict(ck["model"],strict=True)
    with threadpool_limits(limits=threads):
        audit_result=audit_existing(torch,model,data,prepared,ck,original,old,device,batch,progress)
        del model,prepared
        split=diagnostic_split(parts)
        tr=custom.rows_for(data,split["fit"])
        prepared=custom.prepare_inputs(data,tr)
        config=config_from(prepared,horizons,ck["architecture"]["width"])
        tiny=memorization(torch,config,data,prepared,tr,horizons.index(15),device,steps,count,progress)
        comparisons=[];paired=[]
        for seed in seeds:
            preds={}
            for mode in ("joint","direction_only"):
                record,pred=candidate(torch,data,prepared,config,split,device,batch,epochs,mode,seed,progress)
                comparisons.append(record);preds[mode]=pred
            paired.append({"seed":seed,"direction_only_minus_joint_brier":paired_objectives(data,preds["joint"],preds["direction_only"])})
    report={"version":VERSION,"state":"historical_diagnostic_only","device":str(device),
            "checkpoint_sha256":original["checkpoint_sha256"],"manifest_sha256":mhash,"audit_sha256":ahash,
            "source_evidence_matches_original":json.dumps(source,sort_keys=True)==json.dumps(original.get("source_evidence"),sort_keys=True),
            "source_evidence":source,"original_checkpoint_audit":audit_result,
            "memorization":tiny,"controlled_split":split,"comparisons":comparisons,"paired_objectives":paired,
            "excluded_dates":parts[2],"reused_old_validation_not_used_for_new_candidates":True,
            "trade_qualified":False,"provider_requests":0,"broker_orders_enabled":False,
            "limitations":["All scoring is historical development; no independent market holdout.",
                           "Synthetic signal is injected to check wiring, not evidence of market predictability.",
                           "Real and shuffled tiny-sample memorization are capacity diagnostics only.",
                           "Joint/direction-only comparison uses identical architecture and sign-based early selection.",
                           "A single historical fold is diagnostic; additional seeds and prospective data are required."]}
    out=root/"results"/("banknifty_custom_v5_diagnostics_"+uuid.uuid4().hex+".json")
    out.parent.mkdir(parents=True,exist_ok=True)
    with out.open("x",encoding="utf-8") as f:
        json.dump(report,f,indent=2,allow_nan=False)
    compact={"source_evidence_matches_original":report["source_evidence_matches_original"],
             "checkpoint":{name:{h:{k:x[k] for k in ("raw","calibrated","calibration_slope","raw_logit_std")} for h,x in r["horizons"].items()} for name,r in audit_result["partitions"].items()},
             "coverage_by_year":{year:{"mean_available_banks":r["mean_available_banks"],"group_support":r["group_support"]}
                                 for year,r in audit_result["feature_coverage_by_year"].items()},
             "memorization":tiny,"paired_objectives":paired,"comparisons":[{"mode":x["mode"],"seed":x["seed"],"best_epoch":x["best_epoch"],
                 "historical_score":{h:{k:r[k] for k in ("raw","calibrated","clock_prior","calibrated_minus_prior","calibration")} for h,r in x["historical_score"].items()},
                 "gradient_conflict_at_selected_epoch":x["gradient_conflict_at_selected_epoch"]} for x in comparisons]}
    progress("DIAGNOSTIC RESULTS "+json.dumps(compact,indent=2,allow_nan=False))
    progress("REPORT "+str(out))
    return report


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--shared-root",type=Path,default=service.ROOT)
    p.add_argument("--v4-manifest",type=Path,required=True)
    p.add_argument("--underlying-report",type=Path,required=True)
    p.add_argument("--checkpoint",type=Path,required=True)
    p.add_argument("--device",choices=("auto","cpu","cuda"),default="auto")
    p.add_argument("--threads",type=int,default=2)
    p.add_argument("--batch",type=int,default=128)
    p.add_argument("--memorize-epochs",type=int,default=1000)
    p.add_argument("--memorize-samples",type=int,default=128)
    p.add_argument("--comparison-epochs",type=int,default=10)
    p.add_argument("--seeds",default="42")
    a=p.parse_args()
    run(a.shared_root.resolve(),a.v4_manifest,a.underlying_report,a.checkpoint,
        device_name=a.device,threads=a.threads,batch=a.batch,steps=a.memorize_epochs,
        count=a.memorize_samples,epochs=a.comparison_epochs,seeds=tuple(int(s) for s in a.seeds.split(",")),
        progress=lambda s:print(s,flush=True))


if __name__=="__main__":
    main()
