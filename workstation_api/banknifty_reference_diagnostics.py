"""Read-only diagnostics: exact normal-grid gap signatures and action boundaries.

These are retrospective source comparisons, not automatic repair approvals,
certified calendars or a complete historical corporate-action ledger.
"""
from collections import Counter
import math
import re

def spans(slots):
    runs=[]
    for slot in sorted(set(slots)):
        if not 0<=slot<375:raise ValueError("Outside normal comparison grid")
        if runs and runs[-1][1]==slot:runs[-1][1]+=1
        else:runs.append([slot,slot+1])
    def clock(n):
        n+=555;return f"{n//60:02d}:{n%60:02d}"
    return [[clock(a),clock(b)] for a,b in runs]

def summarize_gaps(by_identity,failed):
    """Only observed index sources contribute to common missing evidence."""
    expected=set(range(375))
    present={k:set(v) for k,v in by_identity.items()}
    if any(not v<=expected for v in present.values()):raise ValueError("Invalid slot")
    active={k:expected-v for k,v in present.items() if v}
    common=set.intersection(*active.values()) if active else set()
    counts=Counter(tuple(sorted(v)) for v in active.values())
    target=present.get("INDEX:BANKNIFTY")
    return {"target_slots":len(target) if target is not None else None,
            "target_missing_ist_end_exclusive":spans(expected-target) if target is not None else None,
            "active_index_count":len(active),"unavailable_or_failed_indices":sorted(set(failed)|{k for k,v in present.items() if not v}),
            "common_missing_ist_end_exclusive":spans(common) if len(active)>=2 else [],
            "common_missing_count":len(common) if len(active)>=2 else None,
            "exact_identical_missing_sets":len(counts)==1 and len(active)>=2,
            "missing_patterns":[{"count":n,"intervals_ist_end_exclusive":spans(pattern)} for pattern,n in counts.most_common()],
            "per_index_slots":{k:len(v) for k,v in present.items()},"repair_authorized":False}

def multiplier(purpose):
    """Parse only explicit unambiguous face-value reductions or bonus ratios."""
    if re.fullmatch(r"\s*Bonus\s+\d+\s*:\s*\d+\s*",purpose,re.I):
        a,b=map(int,re.findall(r"\d+",purpose))
        return (a+b)/b if a>0 and b>0 else None
    m=re.fullmatch(r"\s*Face Value Split\s*\(Sub-Division\)\s*-\s*From\s+Rs\.?\s*(\d+(?:\.\d+)?)/-\s*Per Share\s*To\s*R(?:s|e)\.?\s*(\d+(?:\.\d+)?)/-\s*Per Share\s*",purpose,re.I)
    if m:
        a,b=map(float,m.groups())
        return a/b if a>b>0 else None
    return None

def boundary(before,after,factor):
    if before is None or after is None or factor is None or factor<=1:return {"state":"insufficient_evidence","ratio":None}
    if not all(math.isfinite(x) and x>0 for x in (before,after,factor)):
        return {"state":"invalid_boundary","ratio":None}
    ratio=after/before
    # 15% relative tolerance is a diagnostic threshold, not proof. Daily
    # closes also contain intraday returns, so compare both clocks separately.
    raw=abs(ratio*factor-1)<=.15
    continuous=abs(ratio-1)<=.15
    state=("raw_like_discontinuity" if raw and not continuous else
           "continuous_like_boundary" if continuous and not raw else "ambiguous_review")
    return {"state":state,"ratio":ratio,"relative_tolerance":.15,
            "raw_expected_ratio":1/factor,"adjustment_certified":False}
