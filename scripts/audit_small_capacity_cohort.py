"""Read-only cohort-composition diagnostic for small-capacity signal research.

The common cohort uses availability in BOTH already inspected windows, not
future returns. It is explicitly retrospective and is NOT an investable
point-in-time universe or an independent test. No provider calls or orders.
"""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import date
import json
from pathlib import Path
from statistics import mean
import uuid

from scripts import study_small_capacity_signals as s
from scripts.benchmark_small_capacity import ROOT, valid_price

MIN_FRACTION = .90
MIN_NAMES = 10


def formation_available(a, t):
    return (a is not None and t >= s.LOOKBACK and t < len(a)
            and all(valid_price(x) for x in a[t-s.LOOKBACK:t+1,3]))


def coverage(panel, dates):
    """Count formation-only eligibility by identity, date and scheduled decision."""
    per_identity = {i: {} for i in sorted(panel)}
    per_day = {}
    for part, days in dates.items():
        eligible = Counter()
        per_day[part] = {}
        total = len(days)*len(s.schedule())
        for day in days:
            sizes=[]
            for t in s.schedule():
                ids=[i for i, sessions in panel.items()
                     if formation_available(sessions.get(day),t)]
                eligible.update(ids)
                sizes.append(len(ids))
            per_day[part][day]={"mean_eligible_names":round(mean(sizes),4),
                                "min_eligible_names":min(sizes),
                                "max_eligible_names":max(sizes)}
        for i in per_identity:
            per_identity[i][part]={"eligible_decisions":eligible[i],
                "scheduled_decisions":total,
                "fraction":eligible[i]/total if total else 0.}
    return per_identity,per_day


def select_common(per_identity, min_fraction=MIN_FRACTION):
    if not 0 < min_fraction <= 1:
        raise ValueError("Invalid formation coverage fraction")
    return sorted(i for i, windows in per_identity.items()
                  if set(windows)=={"earlier","later"} and
                  all(v["fraction"]>=min_fraction for v in windows.values()))


def compact(studies):
    return {part:{name:{k:v for k,v in r.items() if k!="outcomes"}
                  for name,r in results.items()} for part,results in studies.items()}


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--reference",type=Path,required=True,
                   help="Original small-capacity benchmark report, not the signal-study report")
    a=p.parse_args()
    ref=json.loads(a.reference.read_text())
    if ref.get("version")!=1 or ref.get("broker_orders_enabled") is not False or "source_evidence" not in ref:
        p.error("Expected original read-only small-capacity benchmark v1")
    start,end=map(date.fromisoformat,(ref["start"],ref["end_exclusive"]))
    if not 1<=(end-start).days<=365:
        p.error("Reference interval outside bound")
    dates={k:ref[k+"_dates"] for k in ("earlier","later")}
    if (any(not days or days!=sorted(set(days)) for days in dates.values())
            or set(dates["earlier"]) & set(dates["later"])
            or dates["earlier"][-1]>=dates["later"][0]
            or any(not start.isoformat()<=d<end.isoformat() for ds in dates.values() for d in ds)):
        p.error("Invalid reference date windows")
    from scripts.audit_banknifty_underlying import read_equity
    from workstation_api.nse_session_policy import BANK_CAS_IDENTITIES
    panel,evidence,drift={},{},[]
    for i,old in sorted(ref["source_evidence"].items()):
        if not i.startswith("NSE_EQ:") or old.get("state")!="verified":
            continue
        bars,meta=read_equity(i,start,end)
        evidence[i]=meta
        if meta.get("state")!="verified" or meta.get("sha256")!=old.get("sha256"):
            drift.append(i)
            continue
        panel[i]=bars
    if drift:
        raise SystemExit("Original source hash/state changed for: "+",".join(drift)+
                         "; do not compare changed evidence as identical")
    per_identity,per_day=coverage(panel,dates)
    common=select_common(per_identity)
    earlier_only=[i for i,v in per_identity.items()
                  if v["earlier"]["fraction"]>=MIN_FRACTION and v["later"]["fraction"]<MIN_FRACTION]
    later_only=[i for i,v in per_identity.items()
                if v["later"]["fraction"]>=MIN_FRACTION and v["earlier"]["fraction"]<MIN_FRACTION]
    fixed={i:panel[i] for i in common}
    studies={}
    state="insufficient_common_cohort"
    if len(common)>=MIN_NAMES:
        # Require every selected identity in each formation window AND all
        # other cohort members as observed controls for each matched outcome.
        studies={part:s.study(fixed,days,min_peers=len(common))
                 for part,days in dates.items()}
        state="complete_retrospective"
    result={"version":1,"state":state,"reference":str(a.reference),
        "broker_orders_enabled":False,"source_hash_drift":drift,
        "source_evidence":evidence,"dates":dates,"min_formation_fraction":MIN_FRACTION,
        "minimum_common_names":MIN_NAMES,"common_identities":common,
        "common_known_bank_identities":{i:BANK_CAS_IDENTITIES[i] for i in common if i in BANK_CAS_IDENTITIES},
        "earlier_eligible_not_later":earlier_only,"later_eligible_not_earlier":later_only,
        "coverage_by_identity":per_identity,"coverage_by_session":per_day,
        "studies":studies,
        "limitations":["Retrospective selection on availability in both already examined windows; not PIT membership or independent validation.",
          "Identical identities and complete formation/control requirements, but different market dates and selected signals.",
          "Bank labels are from the reviewed historical bank union, not a current sector or index membership master.",
          "No fill, brokerage, liquidity capacity, account P&L, or competition inference. No imputed data or provider requests."]}
    folder=ROOT/"results"
    folder.mkdir(exist_ok=True)
    path=folder/("small_capacity_cohort_audit_"+uuid.uuid4().hex+".json")
    with path.open("x",encoding="utf-8") as fd:
        json.dump(result,fd,indent=2,allow_nan=False)
    print(json.dumps({k:v for k,v in result.items()
                      if k not in ("source_evidence","studies","coverage_by_session","dates")}
                     | {"studies":compact(studies)},indent=2,allow_nan=False))
    print("REPORT",path)


if __name__=="__main__":
    main()
