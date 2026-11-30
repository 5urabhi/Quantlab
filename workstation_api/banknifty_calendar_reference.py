"""Sourced cash-market holiday exceptions, not a complete exchange calendar.

Annual NSE circulars are initial schedules. Later notices and observed
market activity can contradict them. Never suppress a conflicting observation
or infer a regular session solely from the absence of a listed holiday.
"""
from datetime import date
from collections import Counter

VERSION="nse_cm_annual_exceptions_2021_2026_v1"
BASE="https://nsearchives.nseindia.com/content/circulars/"
# Dates transcribed from the annual capital market circulars. Muhurat dates
# are separate, not closed dates. June 2023 Bakri Id was subsequently revised.
ANNUAL={
    2021:("CMTR46623","01-26 03-11 03-29 04-02 04-14 04-21 05-13 07-21 08-19 09-10 10-15 11-05 11-19","11-04"),
    2022:("CMTR50560","01-26 03-01 03-18 04-14 04-15 05-03 08-09 08-15 08-31 10-05 10-26 11-08","10-24"),
    2023:("CMTR54757","01-26 03-07 03-30 04-04 04-07 04-14 05-01 08-15 09-19 10-02 10-24 11-14 11-27 12-25","11-12"),
    2024:("CMTR59722","01-26 03-08 03-25 03-29 04-11 04-17 05-01 06-17 07-17 08-15 10-02 11-15 12-25","11-01"),
    2025:("CMTR65587","02-26 03-14 03-31 04-10 04-14 04-18 05-01 08-15 08-27 10-02 10-22 11-05 12-25","10-21"),
    2026:("CMTR71775","01-26 03-03 03-26 03-31 04-03 04-14 05-01 05-28 06-26 09-14 10-02 10-20 11-10 11-24 12-25","11-08"),
}
# June 29 and January 22 sourced from linked exchange/clearing notices;
# these are candidates, not independently verified realized closures.
AMENDMENTS={
    "2023-06-29":("scheduled_closed","CMPT57296","Revised Bakri Id; NCL notice references NSE/CMTR/57285"),
    "2024-01-22":("scheduled_closed","CMPT60343","Revised clearing notice references NSE/CMTR/60338"),
    "2024-05-20":("scheduled_closed","CMTR61518","Election holiday"),
    "2024-11-20":("scheduled_closed","CMTR64960","Election holiday"),
    "2026-01-15":("scheduled_closed","CMTR72260","Election holiday"),
    "2025-02-01":("scheduled_regular_weekend","CMTR65729","Budget session 09:15-15:30"),
    "2026-02-01":("scheduled_regular_weekend","CMTR72349","Budget session 09:15-15:30"),
}
def exceptions():
    out={}
    for year,(ref,closed,special) in ANNUAL.items():
        for suffix in closed.split():
            day=f"{year}-{suffix}";date.fromisoformat(day)
            out[day]={"state":"scheduled_closed","source_url":BASE+ref+".pdf","reference":ref}
        out[f"{year}-{special}"]={"state":"scheduled_special","source_url":BASE+ref+".pdf","reference":ref,"note":"Muhurat; exact trading grid not supplied"}
    for day,(state,ref,note) in AMENDMENTS.items():
        out[day]={"state":state,"source_url":BASE+ref+".pdf","reference":ref,"note":note}
    return out

def review_saved_calendar(report):
    """Classify saved audit dates without downloading or changing any source."""
    start=date.fromisoformat(report["from_inclusive"])
    stop=date.fromisoformat(report["to_exclusive"])
    if not 0<(stop-start).days<=2200:raise ValueError("Invalid historical calendar audit scope")
    cal=report["calendar"]
    regular=set(cal["regular_expected_dates"])
    unknown=set(cal["unclassified_weekdays"])
    activity=set(cal["observed_nonregular_or_special_dates"])|set(cal["partial_target_dates_without_regular_evidence"])
    registry=exceptions();rows=[]
    for day in sorted(regular|unknown|activity|{d for d in registry if start.isoformat()<=d<stop.isoformat()}):
        if not start.isoformat()<=day<stop.isoformat():raise ValueError("Calendar date outside audit scope")
        event=registry.get(day)
        if event:
            typ=event["state"]
            if typ=="scheduled_closed":
                state="scheduled_closure_conflicts_with_observations" if day in regular or day in activity else "scheduled_closure_candidate"
            elif typ=="scheduled_special":state="documented_special_session"
            else:state="documented_full_weekend_session_observed" if day in regular or day in activity else "documented_full_weekend_session_missing_review"
        else:
            state="unclassified_weekday" if day in unknown else "observed_nonregular_review" if day in activity else "observed_regular"
        if day in unknown or day in activity or event:
            rows.append({"date":day,"classification":state,"saved_regular":day in regular,
                         "saved_unknown":day in unknown,"saved_activity":day in regular or day in activity,"evidence":event})
    return {"version":VERSION,"classifications":dict(Counter(r["classification"] for r in rows)),
            "remaining_unclassified_weekdays":[r["date"] for r in rows if r["classification"]=="unclassified_weekday"],
            "rows":rows,"calendar_certified":False,"price_mutations":0,
            "warning":"Annual circulars are scheduled exceptions, not proof of realized sessions; review amendments and all contradictions before changing repair denominators."}
