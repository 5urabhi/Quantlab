"""Self-supervised masked cross-bank reconstruction for the V5 encoder.

No return-direction, passage, or future labels are read during pretraining.
Hide a subset of observed bank identities at every historical step, including
their feature availability, and reconstruct their current normalized 5-minute
return and 15-minute volatility using the remaining causal market inputs.
Bank aggregates and derived pattern channels are withheld to avoid shortcuts.
"""
import numpy as np

from scripts import diagnose_banknifty_custom_v5 as diag
from scripts import benchmark_banknifty_feature_groups as fg

TARGET_FIELDS=("return_5m","vol_15m")
# Actual bank feature positions in V5: first 8 numeric, then 3 raw flags.
# Use positions checked against the canonical schema at runtime.
TARGET_COLUMNS=(1,5)


def choose_hidden(eligible,rng):
    eligible=np.asarray(eligible,bool)
    count=eligible.sum(1)
    order=np.argsort(np.where(eligible,rng.random(eligible.shape),2.),axis=1)
    rank=np.argsort(order,axis=1)
    return eligible & (rank<np.maximum(1,count//3)[:,None]) & (count>=2)[:,None]


def mask_batch(torch,args,rng,technical_offset):
    candle,technical,banks,bank_valid,peers,global_features,history_valid=args
    numeric=banks.shape[-1]//2
    width=technical.shape[-1]//2
    if banks.shape[-1]!=16 or technical.shape[-1]!=2*width or not 0<=technical_offset<=width:
        raise ValueError("Unexpected V5 packed feature schema")
    cols=torch.as_tensor(TARGET_COLUMNS,device=banks.device)
    target=banks[:,-1].index_select(-1,cols)
    available=(banks[:,-1].index_select(-1,cols+numeric)>0)&bank_valid[:,-1,:,None]
    hidden=torch.as_tensor(choose_hidden(available.any(-1).cpu().numpy(),rng),device=banks.device)
    loss_mask=available&hidden[:,:,None]
    masked_banks=banks.masked_fill(hidden[:,None,:,None],0.)
    masked_valid=bank_valid&~hidden[:,None,:]
    # All post-B/clock technical columns are bank aggregates or derived
    # candle/bank pattern features. Withhold both value and presence halves.
    masked_technical=technical.clone()
    masked_technical[:,:,technical_offset:width]=0.
    masked_technical[:,:,width+technical_offset:]=0.
    return (candle,masked_technical,masked_banks,masked_valid,peers,global_features,history_valid),target,loss_mask


def eligible_rows(data,prepared,fit_dates):
    # Never use the supervised future-target eligibility mask here.
    bank=prepared[0]["banks"]
    seen=(bank[:,:,np.asarray(TARGET_COLUMNS)+bank.shape[-1]//2]>0).any(-1)&prepared[1]
    return np.flatnonzero(np.isin(data["days"],fit_dates)&(seen.sum(1)>=2))


def pretrain(torch,data,prepared,config,split,device,batch,epochs,seed,progress):
    from workstation_api.market_dynamics_v5 import MarketDynamicsV5
    from torch.nn import functional as F
    if not 1<=epochs<=10:raise ValueError("Use 1..10 fixed pretraining epochs")
    if fg.BANK_FIELDS[1]!="return_5m" or "vol" not in fg.BANK_FIELDS[5]:
        raise ValueError("Bank reconstruction target schema changed")
    fit_dates=split["fit"]
    if len(fit_dates)<40:raise ValueError("Need at least 40 fit sessions for masked reconstruction")
    train=eligible_rows(data,prepared,fit_dates[:-20])
    check=eligible_rows(data,prepared,fit_dates[-20:])
    if len(np.unique(data["days"][train]))<20 or len(np.unique(data["days"][check]))<10:
        raise ValueError("Insufficient observed banks for pretraining")
    offset=len(data["names"]["B"])+1
    diag.reset_seed(torch,seed,device)
    model=MarketDynamicsV5(**config).to(device)
    # Prediction heads are initialized exactly as in the scratch control and
    # receive no gradient or weight decay because encode() bypasses them.
    head=torch.nn.Linear(config["width"],config["banks"]*len(TARGET_COLUMNS)).to(device)
    optimizer=torch.optim.AdamW(list(model.parameters())+list(head.parameters()),lr=.0008,weight_decay=.01)
    rng=np.random.default_rng(seed+1741)
    trace=[]

    def pass_rows(rows,random,train_mode):
        model.train(train_mode);head.train(train_mode)
        total=baseline=count=0.
        with torch.set_grad_enabled(train_mode):
            for i in range(0,len(rows),batch):
                rr=rows[i:i+batch]
                args,target,mask=mask_batch(torch,diag.tensor_inputs(torch,prepared,rr,device),random,offset)
                n=int(mask.sum().item())
                if not n:continue
                state,_=model.encode(*args)
                pred=head(state).reshape_as(target)
                loss=F.smooth_l1_loss(pred[mask],target[mask],reduction="sum")
                prior=F.smooth_l1_loss(torch.zeros_like(target[mask]),target[mask],reduction="sum")
                if not torch.isfinite(loss):raise RuntimeError("Nonfinite reconstruction")
                if train_mode:
                    optimizer.zero_grad(set_to_none=True)
                    (loss/n).backward()
                    norm=torch.nn.utils.clip_grad_norm_(list(model.parameters())+list(head.parameters()),1.)
                    if not torch.isfinite(norm):raise RuntimeError("Nonfinite reconstruction gradient")
                    optimizer.step()
                total+=float(loss.detach().cpu());baseline+=float(prior.detach().cpu());count+=n
        if not count:raise ValueError("No masked observed bank targets")
        return {"huber":total/count,"zero_normalized_prior_huber":baseline/count,
                "masked_targets":int(count)}

    # Fixed reconstruction-check masks across epochs. Check is within fit
    # dates and shares fit-only normalizers; not an independent holdout.
    initial=pass_rows(check,np.random.default_rng(seed+813),False)
    for epoch in range(1,epochs+1):
        tr=pass_rows(rng.permutation(train),rng,True)
        va=pass_rows(check,np.random.default_rng(seed+813),False)
        trace.append({"epoch":epoch,"fit_reconstruction":tr,"fit_check_reconstruction":va})
        progress(f"PRETRAIN seed={seed} epoch {epoch}/{epochs} fit_huber={tr['huber']:.6f} check_huber={va['huber']:.6f} zero_prior={va['zero_normalized_prior_huber']:.6f}")
    # Only fixed-epoch encoder initialization transfers. The auxiliary
    # reconstruction head and its optimizer are discarded.
    state={k:v.detach().cpu().clone() for k,v in model.state_dict().items()}
    return state,{"task":"masked_cross_bank_current_snapshot","target_columns":list(TARGET_COLUMNS),
                  "target_field_names":[fg.BANK_FIELDS[k] for k in TARGET_COLUMNS],
                  "seed":seed,"epochs":epochs,"fit_sessions":len(fit_dates)-20,"fit_check_sessions":20,
                  "train_rows":len(train),"check_rows":len(check),"initial_check":initial,"trace":trace,
                  "supervised_targets_used":False,"selection":"fixed_epoch",
                  "check_limit":"Inside fit normalization scope; diagnostic only"}
