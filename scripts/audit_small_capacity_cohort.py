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
from scripts.benchmark_small_capacity import ROOT, valid_price, window_fingerprint
from hashlib import sha256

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


def compare_revision(old, meta):
    """Compare verified inputs. Legacy whole-file drift has unknown scope."""
    if meta.get("state")!="verified":
        return "unverified"
    previous=old.get("window_fingerprint_v1")
    current=meta.get("window_fingerprint_v1")
    if previous is not None and previous!=current:
        return "window_changed"
    if old.get("sha256")==meta.get("sha256"):
        return "whole_file_unchanged"
    if previous is not None and previous==current:
        return "window_unchanged"
    return "legacy_window_unknown"


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--reference",type=Path,required=True,
                   help="Original small-capacity benchmark report, not the signal-study report")
    p.add_argument("--rebaseline",action="store_true",
                   help="Recompute a separate retrospective study on the same dates and identities, accepting explicitly changed verified inputs")
    a=p.parse_args()
    ref_bytes=a.reference.read_bytes()
    ref=json.loads(ref_bytes)
    if ref.get("version")!=1 or ref.get("broker_orders_enabled") is not False or "source_evidence" not in ref:
        p.error("Expected original read-only small-capacity benchmark v1")
    start,end=map(date.fromisoformat,(ref["start"],ref["end_exclusive"]))
    if not 1<=(end-start).days<=365:
        p.error("Reference interval outside bound")
    dates=(ref["dates"] if ref.get("reference_kind")=="cohort_audit" else
           {k:ref[k+"_dates"] for k in ("earlier","later")})
    if (any(not days or days!=sorted(set(days)) for days in dates.values())
            or set(dates["earlier"]) & set(dates["later"])
            or dates["earlier"][-1]>=dates["later"][0]
            or any(not start.isoformat()<=d<end.isoformat() for ds in dates.values() for d in ds)):
        p.error("Invalid reference date windows")
    from scripts.audit_banknifty_underlying import read_equity
    from workstation_api.nse_session_policy import BANK_CAS_IDENTITIES
    panel,evidence,drift={},{},[]
    comparisons,unverified,changed={},{},[]
    for i,old in sorted(ref["source_evidence"].items()):
        if not i.startswith("NSE_EQ:") or old.get("state")!="verified":
            continue
        bars,meta=read_equity(i,start,end)
        if meta.get("state")=="verified":
            meta={**meta,"window_fingerprint_v1":window_fingerprint(bars,start,end)}
        evidence[i]=meta
        status=compare_revision(old,meta)
        if meta.get("sha256")!=old.get("sha256") or status=="unverified":
            drift.append(i)
        comparisons[i]={"status":status,"prior_sha256":old.get("sha256"),
                        "current_sha256":meta.get("sha256"),
                        "prior_window_fingerprint_v1":old.get("window_fingerprint_v1"),
                        "current_window_fingerprint_v1":meta.get("window_fingerprint_v1")}
        if status=="unverified":
            unverified[i]=meta.get("reason",meta.get("state"))
        elif status in ("window_changed","legacy_window_unknown"):
            changed.append(i)
        else:
            panel[i]=bars
        if a.rebaseline and status!="unverified":
            panel[i]=bars
    if unverified:
        raise SystemExit("Unverified original sources (cannot rebaseline): "+str(unverified))
    if changed and not a.rebaseline:
        raise SystemExit("Research window changed or legacy interval hash unavailable: "+",".join(changed)+
                         "; use --rebaseline for a NEW study on the same dates and identities")
    if not panel:
        raise SystemExit("No verified original identities in the reference")
    revision=("rebaselined_verified_inputs" if changed else
              "same_window_verified" if drift else "unchanged")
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
    result={"version":1,"state":state,"reference_kind":"cohort_audit","reference":str(a.reference),
        "reference_sha256":sha256(ref_bytes).hexdigest(),"start":start.isoformat(),"end_exclusive":end.isoformat(),
        "source_revision":revision,"source_window_comparisons":comparisons,
        "broker_orders_enabled":False,"source_hash_drift":drift,
        "source_evidence":evidence,"dates":dates,"min_formation_fraction":MIN_FRACTION,
        "minimum_common_names":MIN_NAMES,"common_identities":common,
        "common_known_bank_identities":{i:BANK_CAS_IDENTITIES[i] for i in common if i in BANK_CAS_IDENTITIES},
        "earlier_eligible_not_later":earlier_only,"later_eligible_not_earlier":later_only,
        "coverage_by_identity":per_identity,"coverage_by_session":per_day,
        "studies":studies,
        "limitations":["Retrospective selection on availability in both already examined windows; not PIT membership or independent validation.",
          "Identical identities and complete formation/control requirements, but different market dates and selected signals.",
          "A rebaseline uses revised verified inputs; it cannot establish whether legacy in-window observations changed. Equal window fingerprints establish equal normalized observed grids, not equal provider file bytes.",
          "Bank labels are from the reviewed historical bank union, not a current sector or index membership master.",
          "No fill, brokerage, liquidity capacity, account P&L, or competition inference. No imputed data or provider requests."]}
    folder=ROOT/"results"
    folder.mkdir(exist_ok=True)
    path=folder/("small_capacity_cohort_audit_"+uuid.uuid4().hex+".json")
    with path.open("x",encoding="utf-8") as fd:
        json.dump(result,fd,indent=2,allow_nan=False)
    print(json.dumps({k:v for k,v in result.items()
                      if k not in ("source_evidence","source_window_comparisons","studies","coverage_by_session","dates")}
                     | {"studies":compact(studies)},indent=2,allow_nan=False))
    print("REPORT",path)


if __name__=="__main__":
    main()
