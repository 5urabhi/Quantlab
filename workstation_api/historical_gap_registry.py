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


# Exact saved BankNIFTY signatures rechecked by the isolated Dhan probe.
# No valid missing candle was recovered; overlapping valid candles agreed.
# Peer indices were not separately re-requested by that probe.
PROBE_AUDIT_RECEIPT = "banknifty_reference_diagnostics_f700b8b2de5f4342951726090e64f348.json"
PROBE_REPAIR_RECEIPT = "banknifty_minute_gap_probe_2a6cb85fccdd4388a57e971d709cae92.json"
_PROBE_DATES = (
    "2022-04-11","2022-04-12","2022-04-13","2022-04-18","2022-04-19",
    "2022-04-20","2022-04-21","2022-04-22","2022-04-25","2022-04-26",
    "2022-04-27","2022-04-28","2022-04-29","2022-05-02","2022-05-04",
    "2022-05-05","2022-05-06","2022-05-09","2022-05-10","2022-05-11",
    "2022-05-12","2022-05-13","2022-05-16","2022-05-17","2022-05-18",
    "2022-05-19","2022-05-20","2022-05-23","2022-05-24","2022-05-25",
    "2022-05-26","2022-05-27",
)
_PROBE_PATTERN = (("09:30","09:31"),("10:30","10:31"),("11:30","11:31"),
                  ("12:30","12:31"),("13:30","13:31"),("14:14","14:15"),
                  ("14:30","14:31"))
PROBE_REVIEWED = {
    ("INDEX:BANKNIFTY",day):_PROBE_PATTERN for day in _PROBE_DATES
}
PROBE_REVIEWED.update({
    ("INDEX:BANKNIFTY","2022-04-26"):tuple(("14:15","14:16") if a=="14:14" else (a,b) for a,b in _PROBE_PATTERN),
    ("INDEX:BANKNIFTY","2022-05-16"):tuple(r for r in _PROBE_PATTERN if r[0]!="14:14"),
    ("INDEX:BANKNIFTY","2022-05-18"):tuple(r for r in _PROBE_PATTERN if r[0] not in ("10:30","12:30")),
    ("INDEX:BANKNIFTY","2022-05-20"):tuple(("10:14","10:15") if a=="09:30" else (a,b) for a,b in _PROBE_PATTERN),
    ("INDEX:BANKNIFTY","2022-01-27"):(("14:15","14:16"),),
    **{("INDEX:BANKNIFTY",day):(("15:29","15:30"),) for day in (
        "2022-12-15","2023-02-02","2023-04-11","2023-04-26")},
})
REVIEWED.update(PROBE_REVIEWED)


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
        elif reviewed and (identity,day) in PROBE_REVIEWED:
            kind="reviewed_persistent_dhan_gap"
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
            "audit_receipt":(PROBE_AUDIT_RECEIPT if (identity,day) in PROBE_REVIEWED else AUDIT_RECEIPT) if reviewed else None,
            "repair_receipt":(PROBE_REPAIR_RECEIPT if (identity,day) in PROBE_REVIEWED else REPAIR_RECEIPT) if reviewed else None,
            "incident_sources":[INCIDENT_SOURCE,EXCHANGE_REPORT] if incident else [],
            "missing_slots_remain_missing":True,
        }
    return rows
