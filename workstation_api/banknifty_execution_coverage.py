"""Explain missing execution evidence and prepare a regime-conditioned cohort.

This is a retrospective diagnostic of a saved execution matrix, not an
execution engine, a trained strategy, or an RL transition dataset. Wider
quote windows are diagnostics only and never replace the original result.
"""
from bisect import bisect_right
from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta, timezone
from math import isfinite
from statistics import mean

from . import banknifty_execution_matrix as matrix
from . import advanced_options as ao, market_context as m, paper_execution as p
from . import cpr_regime_research as regime, replay_storage

VERSION = "banknifty_execution_coverage_v1"
WINDOWS = (5, 15, 30, 60)
MAX_CASES = 6720
MAX_SELECTION_ROWS_PER_DAY = 100000


def validate(report):
    if report.get("version") != matrix.VERSION or report.get("trade_qualified") is not False:
        raise ValueError("Choose an original research-only execution matrix")
    cases = report["cases"]
    if (not isinstance(cases,list) or len(cases)>MAX_CASES
            or len(cases)!=report["scenario_count"]
            or report["window_seconds"]!=matrix.WINDOW_SECONDS
            or report["delays_ms"]!=list(matrix.DELAYS)
            or report["holds_minutes"]!=list(matrix.HOLDS)):
        raise ValueError("Invalid execution matrix dimensions")
    decisions = {}
    dates = report["dates"]
    if not 1<=len(dates)<=10 or dates!=sorted(set(dates)):
        raise ValueError("Invalid execution matrix date scope")
    for row in report["decisions"]:
        key = (row["date"],row["clock_ist"])
        if key in decisions or key[0] not in dates or key[1] not in matrix.CLOCKS:
            raise ValueError("Unexpected execution decision")
        if len(set(row["candidate_kinds"]))!=len(row["candidate_kinds"]) or set(row["candidate_kinds"])-set(matrix.KINDS):
            raise ValueError("Invalid selected action list")
        decisions[key]=row
    if set(decisions)!={(day,clock) for day in dates for clock in matrix.CLOCKS}:
        raise ValueError("Incomplete reserved decision grid")
    seen=set()
    expected={(day+":"+clock+":"+kind,hold,delay)
              for (day,clock),row in decisions.items() for kind in row["candidate_kinds"]
              for hold in matrix.HOLDS for delay in matrix.DELAYS}
    frozen={}
    for case in cases:
        key=(case["case_id"],case["hold_minutes"],case["delay_ms"])
        if key not in expected or key in seen:
            raise ValueError("Duplicate or unexpected execution scenario")
        seen.add(key)
        candidate=case["candidate"]
        decision=ao.timestamp(candidate["decision_utc"])
        local=decision.astimezone(p.IST)
        kind=case["kind"]
        if (kind!=candidate["kind"] or case["case_id"]!=f"{local.date()}:{local:%H:%M}:{kind}"
                or local.second or local.microsecond or candidate["strategy"]!=("LONG_OPTION" if kind.startswith("long_") else kind)):
            raise ValueError("Invalid frozen candidate identity")
        legs=candidate["legs"]
        if len(legs)!=(1 if kind.startswith("long_") else 2) or len({b["identity"] for b in legs})!=len(legs):
            raise ValueError("Invalid frozen leg count")
        for leg in legs:
            if not matrix.fees.ID.fullmatch(leg["identity"]) or ao.timestamp(leg["known_utc"])>decision or len(leg["terms"])!=4:
                raise ValueError("Invalid predecision leg receipt")
        if ao.timestamp(candidate["chain_known_utc"])>decision:
            raise ValueError("Future option-chain receipt")
        old=frozen.setdefault(case["case_id"],candidate)
        if candidate!=old:
            raise ValueError("Candidate changed across delay or holding horizon")
        result=case["result"]
        if result.get("net_pnl_inr") is not None:
            if (not result.get("entry_complete") or not result.get("exit_complete")
                    or not isfinite(result["net_pnl_inr"])):
                raise ValueError("Incomplete or invalid scored execution")
    if seen!=expected or sum(c["result"].get("net_pnl_inr") is not None for c in cases)!=report["complete_scenarios"]:
        raise ValueError("Incomplete saved matrix")
    return decisions,frozen


def load_selections(db, days):
    """Saved selection events are intentions, not proof of socket connectivity."""
    if not m._exists(db,"auto_banknifty_depth_selections"):
        return {}
    result={}
    for day in days:
        prefix="auto20_"+day.replace("-","")+"_"
        # Primary key starts with session ID. Read bounded date-local metadata.
        rows=replay_storage.fetchall(db,"""SELECT session_id,changed_utc,identity
            FROM auto_banknifty_depth_selections WHERE session_id>=? AND session_id<?
            LIMIT ?""",(prefix,prefix+"~",MAX_SELECTION_ROWS_PER_DAY+1))
        if len(rows)>MAX_SELECTION_ROWS_PER_DAY:
            result[day]=None
            continue
        events=defaultdict(set)
        for session,stamp,identity in rows:
            if not session.startswith(prefix) or not matrix.fees.ID.fullmatch(identity):
                continue
            try:when=ao.timestamp(stamp)
            except (ValueError,TypeError):continue
            if when.astimezone(p.IST).date().isoformat()==day:
                events[(when,session)].add(identity)
        # Tied timestamps across restarted sessions are ambiguous.
        grouped=defaultdict(list)
        for (when,session),ids in events.items():grouped[when].append(ids)
        times=sorted(grouped)
        result[day]=(times,[grouped[t][0] if len(grouped[t])==1 else None for t in times])
    return result


def selected_at(selections, identity, ready):
    day=ready.astimezone(p.IST).date().isoformat()
    evidence=selections.get(day)
    if not evidence:return "selection_evidence_unavailable"
    times,groups=evidence
    pos=bisect_right(times,ready)-1
    if pos<0 or groups[pos] is None:return "selection_evidence_unavailable"
    return "listed_in_latest_selection" if identity in groups[pos] else "not_listed_in_latest_selection"


def diagnose_window(db, identity, expected, ready, end, deadline, selections, now):
    """Find the first original receipt, never a better subsequent price."""
    upper=min(ready+timedelta(seconds=max(WINDOWS)),deadline-timedelta(microseconds=1),now)
    state=selected_at(selections,identity,ready)
    base={"identity":identity,"ready_utc":p._iso(ready),"original_end_utc":p._iso(end),
          "selection_evidence":state,"first_original_book_delay_seconds":None,
          "wider_window_support":{str(w):False for w in WINDOWS}}
    if upper<ready:
        return {**base,"state":"no_time_before_deadline"}
    row,error=matrix.r._first_on_db(db,identity,ready,upper,now)
    if row is None:
        return {**base,"state":error or "unobservable"}
    if matrix.terms(row)!=tuple(expected):
        return {**base,"state":"first_book_contract_terms_changed"}
    stamp=row["stamp"]
    if not ready<=stamp<=upper:
        raise ValueError("Out-of-scope first original book")
    lag=(stamp-ready).total_seconds()
    return {**base,"state":"original_window_now_has_book" if stamp<=end else "later_book_outside_original_window",
            "first_original_book_delay_seconds":lag,
            "first_original_book_utc":row["received_utc"],"first_original_book_sha256":row["digest"],
            "wider_window_support":{str(w):lag<=w for w in WINDOWS}}


def missing_windows(db, report, selections, now):
    windows={}
    skipped=Counter()
    for case in report["cases"]:
        result=case["result"]
        expected={b["identity"]:b["terms"] for b in case["candidate"]["legs"]}
        decision=ao.timestamp(case["candidate"]["decision_utc"])
        due,deadline=matrix.exit_clock(decision,case["hold_minutes"])
        for miss in result.get("missing",[]):
            stage=miss["stage"];identity=miss["identity"]
            if stage not in ("entry","exit") or identity not in expected:
                raise ValueError("Unknown missing leg or stage")
            if miss["reason"]!="no_book_in_fixed_window":
                skipped[miss["reason"]]+=1
                continue
            ready=(decision if stage=="entry" else due)+timedelta(milliseconds=case["delay_ms"])
            end=min(ready+timedelta(seconds=matrix.WINDOW_SECONDS),deadline-timedelta(microseconds=1))
            if stage=="entry":end=min(end,due-timedelta(microseconds=1))
            else:
                if ao.timestamp(result["exit_ready_utc"])!=ready:
                    raise ValueError("Saved exit clock mismatch")
            key=(identity,stage,ready,end,tuple(expected[identity]))
            if key not in windows:
                windows[key]={**diagnose_window(db,identity,expected[identity],ready,end,deadline,selections,now),
                              "stage":stage,"scenario_references":0}
            windows[key]["scenario_references"]+=1
    grouped={}
    for stage in ("entry","exit"):
        rows=[r for r in windows.values() if r["stage"]==stage]
        grouped[stage]={"unique_missing_leg_windows":len(rows),
                        "scenario_references":sum(r["scenario_references"] for r in rows),
                        "states":dict(Counter(r["state"] for r in rows)),
                        "selection_evidence":dict(Counter(r["selection_evidence"] for r in rows)),
                        "first_book_by_seconds":{str(w):sum(r["wider_window_support"][str(w)] for r in rows) for w in WINDOWS}}
    return {"by_stage":grouped,"other_missing_reasons_scenario_counts":dict(skipped),
            "windows":list(windows.values()),
            "note":"Wider windows locate only the first recorded, validated book for that leg. They are not alternative fills or evidence of synchronized multi-leg execution. Selection receipts do not prove uninterrupted subscription."}


def describe_at(index, day, clock, prior):
    t=time.fromisoformat(clock)
    minute=t.hour*60+t.minute-555-1
    bars=index.get(day,{})
    if minute<30:
        return {"state":"warmup","completed_minute":minute}
    # Pass only the completed same-day prefix and earlier observed sessions.
    # This is retrospective latest-retrieved price evidence, not live receipt proof.
    prefix={k:v for k,v in bars.items() if 0<=k<=minute}
    prior=[d for d in prior if d<day and d in index][-20:]
    description=regime.describe({**{d:index[d] for d in prior},day:prefix},day,minute,prior)
    if description is None:
        return {"state":"missing_contiguous_context","completed_minute":minute}
    return {"state":"observed_retrospective_regime","completed_minute":minute,
            "regime":description["regime"],"vol_state":description["vol_state"],
            "pattern":description["pattern"],"features":[float(v) for v in description["regime_features"]],
            "index_receipt_time_certified":False}


def action_cohort(report, decisions, frozen, index, regular_dates):
    """Separate information available at decision from later scenario outcomes.

    Future outcome support is never a decision-time action mask. A flat
    NO_TRADE reference is zero by definition, not a simulated position exit.
    """
    observations={}
    for (day,clock),row in sorted(decisions.items()):
        label=describe_at(index,day,clock,regular_dates)
        key=day+":"+clock
        observations[key]={"date":day,"clock_ist":clock,"regime":label,
                           "predecision_candidates":[frozen[key+":"+k] for k in row["candidate_kinds"]],
                           "selection_state":row["state"],
                           "flat_no_trade_reference_inr":0.}
    outcomes=[];buckets=defaultdict(list)
    for case in report["cases"]:
        key=case["case_id"].rsplit(":",1)[0]
        result=case["result"]
        outcome={"decision_key":key,"kind":case["kind"],"hold_minutes":case["hold_minutes"],
                 "delay_ms":case["delay_ms"],"state":result["state"],
                 "net_inr":result.get("net_pnl_inr"),
                 "entry_complete":bool(result.get("entry_complete")),
                 "exit_complete":bool(result.get("exit_complete")),
                 "exit_received_utc":result.get("exit_received_utc")}
        outcomes.append(outcome)
        context=observations[key]["regime"]
        group=context.get("regime",context["state"])
        buckets[(group,outcome["kind"],outcome["hold_minutes"],outcome["delay_ms"])].append(outcome)
    groups=[]
    for (label,kind,hold,delay),rows in sorted(buckets.items()):
        completed=[r for r in rows if r["net_inr"] is not None]
        groups.append({"regime":label,"kind":kind,"hold_minutes":hold,"delay_ms":delay,
                       "selected":len(rows),"complete":len(completed),
                       "unresolved_after_entry":sum(r["entry_complete"] and not r["exit_complete"] for r in rows),
                       "distinct_complete_dates":len({observations[r["decision_key"]]["date"] for r in completed}),
                       "conditional_mean_net_inr":round(mean(r["net_inr"] for r in completed),2) if completed else None})
    matched=[]
    for kind in matrix.KINDS:
        for hold in matrix.HOLDS:
            eligible=defaultdict(list)
            for r in outcomes:
                if r["kind"]==kind and r["hold_minutes"]==hold and r["net_inr"] is not None:
                    eligible[r["decision_key"]].append(r)
            common={key for key,rs in eligible.items() if {r["delay_ms"] for r in rs}==set(matrix.DELAYS)}
            by_regime=Counter(observations[key]["regime"].get("regime",observations[key]["regime"]["state"]) for key in common)
            matched.append({"kind":kind,"hold_minutes":hold,"matched_all_delays_decisions":len(common),
                            "distinct_dates":len({observations[key]["date"] for key in common}),
                            "matched_by_regime":dict(by_regime),
                            "conditional_mean_net_by_delay_inr":{
                                str(delay):round(mean(r["net_inr"] for key in common for r in eligible[key]
                                                     if r["delay_ms"]==delay),2) if common else None
                                for delay in matrix.DELAYS}})
    return {"state":"diagnostic_only_not_rl_ready",
            "regime_counts":dict(Counter(v["regime"].get("regime",v["regime"]["state"]) for v in observations.values())),
            "regime_feature_names":list(regime.NAMES),"observations":observations,
            "later_outcomes":outcomes,"conditional_regime_groups":groups,"matched_hold_delay_support":matched,
            "limitations":["Only independent fixed-hold replays; overlapping actions cannot be combined into an account trajectory.",
                           "Missing rewards remain null. Outcome observability is not an ex-ante action filter.",
                           "Retrospective regime labels are not live receipt-time evidence.",
                           "No policy fitting, sequential RL transitions, fill probability model, or trade qualification."]}


def run(db, report, index, regular_dates, *, now=None, progress=None):
    now=now or datetime.now(timezone.utc)
    decisions,frozen=validate(report)
    if any(date.fromisoformat(d)>=now.astimezone(p.IST).date() for d in report["dates"]):
        raise ValueError("Expected completed matrix dates")
    if progress:progress("READING SAVED DEPTH SELECTION EVENTS")
    selections=load_selections(db,report["dates"])
    if progress:progress("DIAGNOSING UNIQUE MISSING LEG WINDOWS")
    gaps=missing_windows(db,report,selections,now)
    if progress:progress("ATTACHING COMPLETED-MINUTE REGIME CONTEXT")
    cohort=action_cohort(report,decisions,frozen,index,sorted(set(regular_dates)))
    return {"version":VERSION,"state":"diagnostics_complete","source_scenarios":report["scenario_count"],
            "source_complete_scenarios":report["complete_scenarios"],
            "source_state_counts":dict(Counter(c["result"]["state"] for c in report["cases"])),
            "missing_window_diagnostics":gaps,"regime_action_cohort":cohort,
            "broker_orders_enabled":False,"trade_qualified":False,"rl_training_ready":False,
            "original_matrix_modified":False,"price_mutations":0}
