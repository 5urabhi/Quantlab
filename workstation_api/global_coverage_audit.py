"""Read-only sampled coverage of the V4 global information set.

Uses the same factor and BOATS availability functions as the historical
feature builder. Archive availability is an assumption, not a live receipt.
No model weights, network requests, database writes or feature promotion.
"""
from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta, timezone
from math import isfinite

from . import market_context as m, alpaca_overnight as boats
from . import global_market_archive as g

VERSION = "banknifty_global_coverage_v1"
CLOCKS = ("09:10", "09:16", "10:00", "12:00", "15:20")
MODES = ("archive", "receipt")
MAX_DATES = 1830


def scope(audit):
    start, stop = (date.fromisoformat(audit[k]) for k in ("from_inclusive", "to_exclusive"))
    if not 0 < (stop-start).days <= 1830 or stop > datetime.now(g.IST).date():
        raise ValueError("Expected a bounded completed historical audit")
    partitions = audit["partitions"]
    if not isinstance(partitions, dict) or not partitions:
        raise ValueError("Expected dated underlying audit partitions")
    seen = set()
    for name, days in partitions.items():
        if not isinstance(days, list):
            raise ValueError("Invalid dated partition")
        for day in days:
            d = date.fromisoformat(day)
            if d.isoformat() != day or not start <= d < stop or day in seen:
                raise ValueError("Invalid or overlapping audit dates")
            seen.add(day)
    if not seen or len(seen) > MAX_DATES:
        raise ValueError("Invalid audit date count")
    return start, stop, {k: sorted(v) for k, v in partitions.items()}


def _known(detail, cutoff):
    event = m._stamp(detail["event_utc"])
    known = m._stamp(detail["known_utc"])
    prior = m._stamp(detail["prior_event_utc"])
    prior_known = m._stamp(detail["prior_known_utc"])
    return prior < event <= known <= cutoff and prior <= prior_known <= cutoff


def _ratio(n, den):
    return round(n / den, 6) if den else None


def audit_mode(db, start, stop, partitions, mode, progress=None):
    if mode not in MODES:
        raise ValueError("Invalid availability mode")
    timelines, evidence = m.load_timelines(
        db, datetime.combine(start, time.min, g.IST),
        datetime.combine(stop, time.min, g.IST), mode)
    receipt_hashes = set()
    sources = defaultdict(set)
    results = {}
    violations = []
    for name, dates in partitions.items():
        factors = {key: {clock: Counter() for clock in CLOCKS} for key in m.FACTORS}
        # Stable schema even when a chronological partition contains no dates.
        groups = {clock: Counter({key: 0 for key in (*m.GLOBAL_GROUPS, "all_three")})
                  for clock in CLOCKS}
        overnight = {symbol: Counter() for symbol in boats.SYMBOLS}
        overnight_slots = {symbol: [0, 0] for symbol in boats.SYMBOLS}
        daily = []
        for i, day in enumerate(dates):
            if progress and (i % 100 == 0 or i+1 == len(dates)):
                progress(f"GLOBAL {mode} {name} {i+1}/{len(dates)}")
            d = date.fromisoformat(day)
            available_by_clock = {}
            for clock in CLOCKS:
                cutoff = datetime.combine(d, time.fromisoformat(clock), g.IST)
                _, details, _ = m.factor_at(timelines, cutoff)
                present = []
                found_groups = set()
                for key, (_, group, _) in m.FACTORS.items():
                    detail = details.get(key, {})
                    state = detail.get("state", "unavailable")
                    if state == "available":
                        if not _known(detail, cutoff):
                            violations.append({"date": day, "clock_ist": clock, "factor": key})
                            state = "invalid_information_time"
                        else:
                            present.append(key)
                            found_groups.add(group)
                            sources[key].update((detail["source"], detail["prior_source"]))
                            receipt_hashes.update((detail["receipt_sha256"], detail["prior_receipt_sha256"]))
                    factors[key][clock][state] += 1
                for group in m.GLOBAL_GROUPS:
                    groups[clock][group] += int(group in found_groups)
                groups[clock]["all_three"] += int(set(m.GLOBAL_GROUPS) <= found_groups)
                available_by_clock[clock] = present
            cutoff = datetime.combine(d, time(9, 10), g.IST)
            proxy = boats.features(db, d, cutoff, mode=mode)
            proxy_present = []
            for symbol in boats.SYMBOLS:
                row = proxy[symbol]
                state = row["state"]
                if state == "observed_proxy":
                    end = m._stamp(row["latest_bar_end_utc"])
                    known = m._stamp(row["latest_known_utc"])
                    if not end <= known <= cutoff:
                        violations.append({"date": day, "clock_ist": "09:10", "factor": "BOATS:"+symbol})
                        state = "invalid_information_time"
                counts = overnight[symbol]
                counts[state] += 1
                overnight_slots[symbol][0] += row["observed_bars"]
                overnight_slots[symbol][1] += row["reference_slots"]
                if state == "observed_proxy":
                    for field in ("session_return_bps", "trailing_30m_bps", "coverage_ratio", "age_minutes"):
                        value = row.get(field)
                        counts[field] += int(value is not None and isfinite(value))
                    if row.get("session_return_bps") is not None or row.get("trailing_30m_bps") is not None:
                        proxy_present.append(symbol)
            daily.append({"date": day, "available_factors": available_by_clock,
                          "overnight_return_symbols": proxy_present})
        n = len(dates)
        results[name] = {
            "sessions": n,
            "factor_coverage": {
                key: {clock: {"available": counts["available"],
                              "coverage_fraction": _ratio(counts["available"], n),
                              "states": dict(counts)}
                      for clock, counts in clocks.items()}
                for key, clocks in factors.items()},
            "economic_group_coverage": {clock: dict(counts) for clock, counts in groups.items()},
            "overnight_coverage_0910": {
                symbol: {**dict(counts), "session_return_fraction": _ratio(counts["session_return_bps"], n),
                         "trailing_return_fraction": _ratio(counts["trailing_30m_bps"], n),
                         "observed_reference_slots": overnight_slots[symbol][0],
                         "reference_slots": overnight_slots[symbol][1],
                         "reference_slot_fraction": _ratio(*overnight_slots[symbol])}
                for symbol, counts in overnight.items()},
            "daily_support": daily,
        }
    return {"mode": mode, "timeline_evidence": evidence,
            "timeline_factors": sorted(timelines),
            "factor_sources": {key: sorted(value) for key, value in sorted(sources.items())},
            "factor_receipt_hashes": sorted(receipt_hashes),
            "information_time_violations": violations, "partitions": results}


def run(db, audit, progress=None):
    start, stop, partitions = scope(audit)
    reports = {mode: audit_mode(db, start, stop, partitions, mode, progress) for mode in MODES}
    invalid = sum(len(r["information_time_violations"]) for r in reports.values())
    return {"version": VERSION, "state": "information_time_failure" if invalid else "sampled_coverage_audited",
            "from_inclusive": str(start), "to_exclusive": str(stop),
            "date_scope": "saved_underlying_observed_target_partitions",
            "sample_clocks_ist": list(CLOCKS),
            "information_time_violations": invalid, "modes": reports,
            "note": ("Coverage uses saved date partitions and five fixed clocks, not every minute or "
                     "an exchange calendar. BOATS is a US-listed ETF proxy; reference slot counts "
                     "are not certified exchange trading hours. Archive mode uses assumed historical "
                     "availability. Receipt mode uses actual locally recorded availability. "
                     "Missing factors are not filled. No trade qualification or model changes."),
            "model_mutated": False, "broker_orders_enabled": False}


def compact(report):
    result = {}
    for mode, evidence in report["modes"].items():
        parts = evidence["partitions"]
        n = sum(p["sessions"] for p in parts.values())
        result[mode] = {
            "sessions": n,
            "ambiguous_factors": evidence["timeline_evidence"]["ambiguous_factors"],
            "factors_at_0910": {
                k: sum(p["factor_coverage"][k]["09:10"]["available"] for p in parts.values())
                for k in m.FACTORS},
            "all_three_groups_by_clock": {
                clock: sum(p["economic_group_coverage"][clock].get("all_three", 0) for p in parts.values())
                for clock in CLOCKS},
            "overnight_session_returns_at_0910": {
                k: sum(p["overnight_coverage_0910"][k].get("session_return_bps", 0) for p in parts.values())
                for k in boats.SYMBOLS},
            "information_time_violations": len(evidence["information_time_violations"]),
        }
    return result
