"""Paired custom-V5 domestic versus repaired global context experiment.

Same train-only scaling, architecture, seeds, epochs, targets and score
rows. Global ablation removes both numerical values and availability masks.
Two chronological development folds, no original validation/evaluation data.
Optional masked cross-bank pretraining comparison (both arms domestic).
No provider requests, trading, or production model promotion.
"""
import argparse
from datetime import date, datetime
from pathlib import Path
import json
import uuid

import numpy as np
from threadpoolctl import threadpool_limits

from scripts import benchmark_banknifty_feature_groups as fg
from scripts import benchmark_banknifty_v5 as v5
from scripts import benchmark_market_dynamics as d
from scripts import market_dynamics_history as hist
from scripts import train_banknifty_custom_v5 as custom
from scripts import diagnose_banknifty_custom_v5 as diag
from scripts import v5_input_fingerprint as fp
from scripts import v5_masked_pretraining as ssl
from workstation_api import service

VERSION="custom_v5_repaired_global_ablation_v1"
HORIZONS=(5,15,30)
ARMS=("domestic_only","repaired_global")


def folds(training,count):
    if count not in (1,2) or len(training)<200 or sorted(set(training))!=list(training):
        raise ValueError("Need at least 200 unique ordered original training sessions")
    output=[]
    for offset in range((count-1)*40,-1,-40):
        end=len(training)-offset
        output.append({"fit":training[:end-80],"early":training[end-80:end-60],
                       "calibration":training[end-60:end-40],"score":training[end-40:end]})
    return output


def domestic_inputs(prepared):
    values,valid,ix,hv,fits,known=prepared
    # Keep the exact same model dimensions and initialization. No global
    # information, including missingness, enters this comparison arm.
    values=dict(values)
    values["global_features"]=np.zeros_like(values["global_features"])
    return values,valid,ix,hv,fits,known


def global_coverage(data,split):
    names=data["names"]["F"]
    result={}
    for part,dates in split.items():
        rows=np.flatnonzero(np.isin(data["days"],dates))
        finite=np.isfinite(data["blocks"]["F"][rows]).mean(0)
        result[part]={"mean_finite_fraction":float(finite.mean()),
                      "never_observed_columns":int((finite==0).sum()),
                      "per_column":dict(zip(names,finite.tolist()))}
    return result


def combine_pairs(data,pairs):
    result={}
    for k,h in enumerate(data["horizons"]):
        all_rows=[];deltas=[]
        for domestic,global_ in pairs:
            a,p=domestic[str(h)];b,q=global_[str(h)]
            if not np.array_equal(a,b):
                raise ValueError("Global and domestic comparison rows differ")
            y=(data["classes_by_horizon"][a,k]==2).astype(int)
            all_rows.append(a)
            deltas.append((q-y)**2-(p-y)**2)
        rows=np.concatenate(all_rows)
        if len(np.unique(rows))!=len(rows):
            raise ValueError("Overlapping score windows")
        result[str(h)]=d.m.paired_day_interval(np.concatenate(deltas),data["days"][rows])
    return result


def run(root,manifest_path,audit_path,*,device_name,threads,batch,epochs,width,count,seeds,pretrain_epochs=0,progress=print):
    if not 1<=threads<=4 or not 16<=batch<=256 or not 1<=epochs<=15 or width not in (64,96,128):
        raise ValueError("Invalid bounded ablation settings")
    if not 1<=len(seeds)<=3 or len(set(seeds))!=len(seeds) or any(not 0<=s<2**32 for s in seeds):
        raise ValueError("Select one to three distinct seeds")
    if not 0<=pretrain_epochs<=10:raise ValueError("Use 0..10 pretraining epochs")
    arms=("scratch_domestic","pretrained_domestic") if pretrain_epochs else ARMS
    difference_key="pretrained_minus_scratch_brier" if pretrain_epochs else "global_minus_domestic_brier"
    if not (root/"data").is_dir():raise ValueError("Shared data unavailable")
    torch,_=d.seq._torch()
    torch.set_num_threads(threads)
    device=custom.device_for(torch,device_name)
    service.DATA=root/"data"
    manifest,mhash=fg.read_json(manifest_path)
    audit,ahash=fg.read_json(audit_path)
    if "calendar" not in audit:raise ValueError("Missing underlying calendar evidence")
    parts=v5.development_scope(manifest)
    split_list=folds(parts[0],count)
    start=date.fromisoformat(manifest["from_inclusive"])
    stop=date.fromisoformat(parts[1][0])
    if not 120<=(stop-start).days<=hist.MAX_HISTORY_DAYS or stop>datetime.now(d.h.IST).date():
        raise ValueError("Invalid development date interval")
    progress("ABLATION excludes original validation and evaluation from "+str(stop))
    index,stocks,membership,_,peers,_,source=d.m.load_sources(start,stop,wings=None,index_only=False,progress=progress)
    if sorted(index)!=parts[0]:raise ValueError("Observed dates differ from frozen training calendar")
    archive=hist.load_global(start,stop,sorted(index),progress)
    data=fg.assemble(index,stocks,membership,{}, {},peers,archive,parts,progress,
                     horizons=HORIZONS,stride=custom.STRIDE)
    if set(data["days"])&(set(parts[1])|set(parts[2])):
        raise ValueError("Reserved dates entered assembled inputs")
    custom.attach_passage(data,index)
    source["all_global"]=archive.evidence
    source["all_global"]["factor_receipt_hashes"]=sorted(archive.receipts)
    prefix="banknifty_v5_masked_pretraining_" if pretrain_epochs else "banknifty_v5_global_ablation_"
    out=root/"results"/(prefix+uuid.uuid4().hex+".json")
    out.parent.mkdir(parents=True,exist_ok=True)
    report={"version":"custom_v5_masked_pretraining_v1" if pretrain_epochs else VERSION,"state":"running","device":str(device),"manifest_sha256":mhash,
            "audit_sha256":ahash,"source_evidence":source,"horizons":list(HORIZONS),
            "seeds":list(seeds),"pretrain_epochs":pretrain_epochs,"arms":list(arms),"excluded_from":str(stop),"original_evaluation_from":parts[2][0],
            "folds":[],"pooled_by_seed":[],"provider_requests":0,"trade_qualified":False,
            "broker_orders_enabled":False,
            "limitations":["All score folds are historical development, not independent holdouts.",
                           "Later folds can fit or calibrate on earlier score dates, as in walk-forward research.",
                           ("Both arms receive identical domestic inputs; only the encoder initialization differs." if pretrain_epochs else
                            "This comparison removes all global inputs; it does not isolate each recovered factor."),
                           "Archive publication assumptions differ from actual historical receipt certification.",
                           "Nominal paired day intervals are descriptive and not corrected for repeated experiments.",
                           "Conditional direction scores alone do not establish tradeability."]}
    def save():
        temp=out.with_suffix(".tmp")
        temp.write_text(json.dumps(report,indent=2,allow_nan=False),encoding="utf-8")
        temp.replace(out)
    save()
    progress("REPORT "+str(out))
    pooled={s:[] for s in seeds}
    with threadpool_limits(limits=threads):
        for i,split in enumerate(split_list,1):
            tr=custom.rows_for(data,split["fit"])
            if len(np.unique(data["days"][tr]))<100:
                raise ValueError("Insufficient fit support")
            full=custom.prepare_inputs(data,tr)
            domestic=domestic_inputs(full)
            cfg=diag.config_from(full,HORIZONS,width)
            domestic_fp=fp.fingerprint(data,split,domestic)
            fingerprints={arms[0]:domestic_fp,
                          arms[1]:domestic_fp if pretrain_epochs else fp.fingerprint(data,split,full)}
            fold={"number":i,"split":split,"architecture":cfg,"coverage":global_coverage(data,split),
                  "input_fingerprints":fingerprints,"runs":[],"paired":[],"pretraining":[]}
            report["folds"].append(fold);save()
            progress("FOLD "+str(i)+" INPUT SHA256 "+fold["input_fingerprints"][arms[1]]["sha256"])
            for seed in seeds:
                preds={}
                for arm,prepared in ((arms[0],domestic),(arms[1],domestic if pretrain_epochs else full)):
                    progress(f"FOLD {i}/{count} {arm} seed={seed}")
                    initial=None
                    if pretrain_epochs and arm==arms[1]:
                        initial,pretraining=ssl.pretrain(torch,data,prepared,cfg,split,device,batch,
                                                        pretrain_epochs,seed,progress)
                        fold["pretraining"].append(pretraining);save()
                    record,pred=diag.candidate(torch,data,prepared,cfg,split,device,batch,epochs,
                                               "joint",seed,lambda msg:progress(arm+" "+msg),initial_state=initial)
                    del initial
                    fold["runs"].append({"arm":arm,**record})
                    preds[arm]=pred
                    save()
                paired=combine_pairs(data,[(preds[arms[0]],preds[arms[1]])])
                fold["paired"].append({"seed":seed,difference_key:paired})
                pooled[seed].append((preds[arms[0]],preds[arms[1]]))
                save()
                progress("PAIRED "+json.dumps(fold["paired"][-1],indent=2,allow_nan=False))
            del full,domestic,prepared
    report["pooled_by_seed"]=[{"seed":s,difference_key:combine_pairs(data,pairs)}
                              for s,pairs in pooled.items()]
    report["state"]="historical_pretraining_comparison_complete" if pretrain_epochs else "historical_ablation_complete"
    save()
    progress("SUMMARY "+json.dumps({"folds":[{"number":f["number"],"paired":f["paired"],"pretraining":f["pretraining"],
        "coverage":{k:{"mean_finite_fraction":v["mean_finite_fraction"],"never_observed_columns":v["never_observed_columns"]}
                    for k,v in f["coverage"].items()},
        "runs":[{"arm":r["arm"],"seed":r["seed"],"best_epoch":r["best_epoch"],
            "historical_score":{h:{key:x[key] for key in ("calibrated","clock_prior","calibrated_minus_prior")}
                                for h,x in r["historical_score"].items()}} for r in f["runs"]]} for f in report["folds"]],
        "pooled_by_seed":report["pooled_by_seed"]},indent=2,allow_nan=False))
    progress("REPORT "+str(out))
    return report


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--shared-root",type=Path,required=True)
    p.add_argument("--v4-manifest",type=Path,required=True)
    p.add_argument("--underlying-report",type=Path,required=True)
    p.add_argument("--device",choices=("auto","cpu","cuda"),default="auto")
    p.add_argument("--threads",type=int,default=2)
    p.add_argument("--batch",type=int,default=128)
    p.add_argument("--epochs",type=int,default=8)
    p.add_argument("--width",type=int,default=96)
    p.add_argument("--folds",type=int,choices=(1,2),default=2)
    p.add_argument("--seeds",default="42")
    p.add_argument("--pretrain-epochs",type=int,default=0,help="Compare scratch and masked pretrained domestic encoders instead of global ablation")
    a=p.parse_args()
    run(a.shared_root.resolve(),a.v4_manifest,a.underlying_report,device_name=a.device,
        threads=a.threads,batch=a.batch,epochs=a.epochs,width=a.width,count=a.folds,
        seeds=tuple(int(s) for s in a.seeds.split(",")),pretrain_epochs=a.pretrain_epochs,progress=lambda s:print(s,flush=True))


if __name__=="__main__":
    main()
