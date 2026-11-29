"""Bounded retrospective membership reconstruction, not a new NSE price feed.

The October 13 anchor must come from the checked local historical archive.
The public press-release index was reviewed on 2026-11-29 for the interval.
General equity replacements and corporate-action exclusions were examined;
the other listed announcements concern IPO, SME, fixed income, or new indices.
The independent November 24 constituent list corroborates the same symbols.
No extension past November 26, no replacement of pinned evidence, and no live
subscription authority. The public archive's completeness is not certified.
"""
ANCHOR="2026-10-13"
FIRST="2026-10-14"
LAST="2026-11-26"
SYMBOLS=frozenset(("AUBANK","AXISBANK","BANKBARODA","CANBK","FEDERALBNK",
    "HDFCBANK","ICICIBANK","IDFCFIRSTB","INDUSINDBK","KOTAKBANK",
    "PNB","SBIN","UNIONBANK","YESBANK"))
SOURCES=(
    "https://niftyindices.com/press-release?date=2026",
    "https://niftyindices.com/Press_Release/ind_prs12102026.pdf",
    "https://niftyindices.com/Press_Release/ind_prs23102026_1.pdf",
    "https://niftyindices.com/Press_Release/ind_prs28102026.pdf",
    "https://niftyindices.com/Press_Release/ind_prs12112026_1.pdf",
    "https://niftyindices.com/Press_Release/ind_prs13112026.pdf",
    "https://www.niftyindices.com/Press_Release/ind_prs20112026.pdf",
    "https://tipsheet.markets/indices/nifty-bank/",
)


def reconstruct(dates, anchor, observed, conflicts):
    """Return only bounded, uncontradicted days using the exact anchor IDs."""
    candidates=sorted(d for d in set(dates) if FIRST<=d<=LAST and d not in observed)
    meta={"state":"not_needed","anchor":ANCHOR,"covered_through":LAST,
          "sources":list(SOURCES),"reviewed_on":"2026-11-29",
          "independently_certified":False,"recovered_dates":[],
          "warning":"Retrospective no-change reconstruction; not proof of historical packet receipt or exchange-certified continuity."}
    if not candidates:return {},meta
    if not anchor or set(anchor)!=SYMBOLS or len(set(anchor.values()))!=len(SYMBOLS):
        meta["state"]="anchor_missing_or_mismatch";return {},meta
    contradictory=sorted(set(d for d in conflicts if ANCHOR<=d<=LAST) |
                         {d for d,v in observed.items() if ANCHOR<=d<=LAST and v!=anchor})
    if contradictory:
        meta.update(state="overlap_conflict",conflicting_dates=contradictory)
        return {},meta
    meta.update(state="reviewed_reconstruction",recovered_dates=candidates)
    return {d:dict(anchor) for d in candidates},meta
