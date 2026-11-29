"""Reviewed historical Dhan gap signatures; never alter prices or denominators.

The registry records the original November 29, 2026 audit and repair receipts,
not a declaration that the exchange was closed. Only exact, still-observed
signatures that survived a fresh request are suppressed from automatic retry.
Other providers may still recover those minutes.
"""
from collections import Counter

INCIDENT_SOURCE = "https://upstox.com/announcements/system-downtime/industry-wide-outage-market-data-feed-issue-from-nse/"
EXCHANGE_REPORT = "https://www.financialexpress.com/market/share-market-today-live-updates-sensex-nifty-rupee-vs-dollar-sgx-nifty-hints-at-gap-down-start-for-benchmark-indices-nifty-resistance-at-16400-march-7-monday-2452477/lite/"
REPAIR_RECEIPT = "banknifty_underlying_repair_fea918c3540f43c8bc695764985a1ae0.json"
AUDIT_RECEIPT = "banknifty_underlying_audit_6edfcf852027495ca8f21178e31367b7.json"
INCIDENT_INDICES = frozenset("INDEX:"+s for s in (
    "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "NIFTY100", "NIFTYIT",
    "NIFTYNEXT50", "NIFTYPRIVATEBANK", "NIFTYPSUBANK"))
INCIDENT_RANGES = (("09:54", "09:58"), ("10:10", "10:56"))
BANK_IDS = ("1023","10666","11184","1333","1922","21238","2263",
            "3045","4668","4963","5258","5900")
REVIEWED = {
    ("INDEX:BANKNIFTY","2022-03-07"): INCIDENT_RANGES,
    ("INDEX:BANKNIFTY","2022-11-03"): (("15:29","15:30"),),
    ("INDEX:BANKNIFTY","2023-01-03"): (("15:29","15:30"),),
    ("INDEX:BANKNIFTY","2023-03-24"): (("15:29","15:30"),),
    ("INDEX:BANKNIFTY","2024-05-23"): (("14:07","14:08"),),
    ("INDEX:BANKNIFTY","2024-06-24"): (("11:01","11:02"),),
    **{("NSE_EQ:"+sid,"2022-11-23"):(("10:18","10:19"),) for sid in BANK_IDS},
}


def _minute(value):
    hour, minute = map(int, value.split(":"))
    if not 0 <= hour < 24 or not 0 <= minute < 60:
        raise ValueError("Invalid exchange clock")
    return 60*hour+minute-555


def _slots(ranges):
    slots=set()
    for left,right in ranges:
        a,b=_minute(left),_minute(right)
        if not 0<=a<b<=375:
            raise ValueError("Gap outside regular comparison grid")
        slots.update(range(a,b))
    return frozenset(slots)


def known_session(identity, session):
    return (identity,str(session)) in REVIEWED


def suppress_slots(identity, session, missing):
    """Require exact signature; a new/different gap must remain repairable."""
    signature=REVIEWED.get((identity,str(session)))
    return bool(signature and frozenset(missing)==_slots(signature))


def suppress_ranges(identity, session, ranges):
    try:
        return suppress_slots(identity,session,_slots(ranges))
    except (ValueError,TypeError,AttributeError):
        return False


def classify_worklist(rows):
    """Classify every candidate without equating correlation with an outage."""
    by_minute=Counter()
    normalized=[]
    for row in rows:
        slots=_slots(row.get("missing_ranges_ist_end_exclusive",[]))
        normalized.append(slots)
        # Whole-day missing sources are not evidence of a synchronized minute outage.
        if 0<len(slots)<360:
            by_minute.update((row["session"],m) for m in slots)
    for row,slots in zip(rows,normalized):
        identity,day=row["identity"],row["session"]
        shared=max((by_minute[day,m] for m in slots),default=0)
        reviewed=suppress_slots(identity,day,slots)
        incident=(day=="2022-03-07" and
                  ((identity in INCIDENT_INDICES and slots==_slots(INCIDENT_RANGES)) or
                   (identity=="INDEX:NIFTY50" and slots==_slots((("10:22","10:25"),)))))
        if incident:
            kind="confirmed_exchange_feed_incident"
        elif len(slots)>=360:
            kind="whole_session_missing_review"
        elif slots==frozenset({374}) and shared>=2:
            kind="suspected_shared_closing_minute_gap"
        elif shared>=2:
            kind="suspected_shared_feed_gap"
        else:
            kind="isolated_gap_unverified"
        row["gap_review"]={
            "classification":kind,"max_shared_instruments":shared,
            "persistent_dhan_gap_reviewed":reviewed,
            "automatic_dhan_retry_suppressed":reviewed,
            "audit_receipt":AUDIT_RECEIPT if reviewed else None,
            "repair_receipt":REPAIR_RECEIPT if reviewed else None,
            "incident_sources":[INCIDENT_SOURCE,EXCHANGE_REPORT] if incident else [],
            "missing_slots_remain_missing":True,
        }
    return rows
