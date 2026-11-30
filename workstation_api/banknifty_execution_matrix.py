"""Read-only latency/hold sensitivity of fixed as-of BANKNIFTY contract choices.

No strategy edge or account simulation is claimed. A selected contract is
frozen before any future replay lookup. Identical entry and exit decision
clocks and contract terms are used across delay scenarios.
"""
from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta, timezone
from statistics import mean

from . import advanced_options as ao, auto_paper_selection as sel
from . import depth_replay as r, market_context as m, paper_execution as p
from . import liquidity_spreads as fees, banknifty_position_sizing as sizing

VERSION = "banknifty_execution_matrix_v1"
CLOCKS = ("09:30", "10:30", "11:30", "12:30", "13:30", "14:30", "15:00")
HOLDS = (1, 5, 10, 15, 30, 60)
DELAYS = (500, 1000, 2000, 5000)
WINDOW_SECONDS = 5
FEE = 30.
PARTICIPATION = 25.
SLIPPAGE = 5.
TARGET_PREMIUM = 300.
MAX_PER_SIDE = 12
KINDS = ("long_ce", "long_pe", "bull_call_debit", "bear_put_debit")


def terms(book):
    return (book["expiry"], float(book["strike"]), book["option_type"], book["lot_size"])


def _same_chain(book, contract):
    return (book["identity"] == contract["identity"] and
            terms(book) == (contract["expiry"], float(contract["strike"]),
                            contract["option_type"], contract["lot_size"]))


def _candidate(kind, books, capital, lots, slippage):
    strategy = "LONG_OPTION" if kind.startswith("long_") else kind
    if len(books) > 1:
        if (max(b["stamp"] for b in books)-min(b["stamp"] for b in books)).total_seconds() > 2:
            return None
        r.studio._validate_structure(strategy, books)
    actions = ("BUY",) if strategy == "LONG_OPTION" else r.studio.STRATEGIES[strategy]["actions"]
    units = lots * books[0]["lot_size"]
    entry = [r._execute(book, action, units, PARTICIPATION, slippage, "zerodha",
                        fixed_fee_per_side=FEE) for book, action in zip(books, actions)]
    if any(e["displayed_fill_units"] != units for e in entry):
        return None
    cash, _, risk = r._entry_risk(strategy, books, actions, entry, units)
    if risk > capital or (strategy != "LONG_OPTION" and cash >= 0):
        return None
    return {"kind": kind, "strategy": strategy, "lots": lots, "predecision_risk_proxy_inr": risk,
            "legs": [{"identity": b["identity"], "terms": list(terms(b)),
                      "known_utc": b["received_utc"], "book_sha256": b["digest"],
                      "bid": b["bid"], "ask": b["ask"]} for b in books]}


def _risk_candidate(kind,books,decision,capital,max_lots,slippage,risk_budget):
    strategy="LONG_OPTION" if kind.startswith("long_") else kind
    size=sizing.choose(strategy,books,decision,capital=capital,max_modeled_loss=risk_budget,
                       max_lots=max_lots,participation_pct=PARTICIPATION,
                       slippage_bps=slippage,fixed_fee_per_side=FEE,
                       max_book_age=sel.MAX_BOOK_AGE)
    if not size["selected_lots"]:
        return None
    return {"kind":kind,"strategy":strategy,"lots":size["selected_lots"],
            "predecision_risk_proxy_inr":size["selected_budget"]["modeled_loss_proxy_inr"],
            "sizing":size,
            "legs":[{"identity":b["identity"],"terms":list(terms(b)),
                     "known_utc":b["received_utc"],"book_sha256":b["digest"],
                     "bid":b["bid"],"ask":b["ask"]} for b in books]}


def select_at(db, decision, capital, lots, slippage, *, risk_budget=None):
    """Use only the contemporaneous chain and verified fresh original depth."""
    if not m._exists(db, "option_chain_observations") or not m._exists(db, "live_depth_books"):
        return [], "source_tables_unavailable"
    evidence = m._chain(db, decision)
    if evidence is None:
        return [], "no_fresh_verified_predecision_chain"
    chain, digest = evidence
    spot = ao.positive(chain.get("underlying_spot"))
    if spot is None:
        return [], "invalid_chain_spot"
    pairs = m._pairs(chain, spot)
    pool = [c for pair in pairs.values() for c in pair.values()]
    fresh, universe = sel.historical_universe(db, pool, spot, decision)
    by_side = {"CE": [], "PE": []}
    for side in by_side:
        contracts = sorted((c for c in fresh if c["option_type"] == side),
                           key=lambda c: (abs(float(c["strike"])-spot), c["identity"]))[:MAX_PER_SIDE]
        for c in contracts:
            book = sel.latest_book(db, c["identity"], decision)
            if book and book["stamp"] <= decision and _same_chain(book, c):
                by_side[side].append(book)
        by_side[side].sort(key=lambda b: (abs(b["ask"]-TARGET_PREMIUM), b["spread_bps"],
                                         abs(b["strike"]-spot), b["identity"]))
    candidates = []
    for side, long_kind, vertical in (("CE", "long_ce", "bull_call_debit"),
                                      ("PE", "long_pe", "bear_put_debit")):
        books = by_side[side]
        if risk_budget is None:
            # Preserve the original fixed-lot comparator exactly.
            long = next((b for b in books if _candidate(long_kind,[b],capital,lots,slippage)),None)
            if long is None:
                continue
            candidates.append(_candidate(long_kind,[long],capital,lots,slippage))
            anchors=[long]
        else:
            for book in books:
                candidate=_risk_candidate(long_kind,[book],decision,capital,lots,slippage,risk_budget)
                if candidate:
                    candidates.append(candidate)
                    break
            # A lower-net-debit vertical can be eligible even when the
            # preferred standalone long exceeds the modeled loss budget.
            anchors=books
        spread=None
        for long in anchors:
            hedges=[b for b in books if b["expiry"]==long["expiry"] and b["lot_size"]==long["lot_size"]
                    and (b["strike"]>long["strike"] if side=="CE" else b["strike"]<long["strike"])]
            for hedge in sorted(hedges,key=lambda b:(abs(b["strike"]-long["strike"]),b["spread_bps"],b["identity"])):
                if risk_budget is None:
                    spread=_candidate(vertical,[long,hedge],capital,lots,slippage)
                else:
                    spread=_risk_candidate(vertical,[long,hedge],decision,capital,lots,slippage,risk_budget)
                if spread:
                    candidates.append(spread)
                    break
            if spread:
                break
    for candidate in candidates:
        candidate.update(chain_sha256=digest, chain_known_utc=chain["received_utc"],
                         decision_utc=p._iso(decision), universe=universe)
    return candidates, "selected" if candidates else "no_affordable_fresh_depth_candidate"


def exit_clock(decision, hold):
    """Reserve the same worst-delay observation window for all comparisons."""
    deadline = datetime.combine(decision.astimezone(p.IST).date(), time(15, 20), p.IST).astimezone(timezone.utc)
    last = deadline-timedelta(milliseconds=max(DELAYS), seconds=WINDOW_SECONDS, microseconds=1)
    return min(decision+timedelta(minutes=hold), last), deadline


def breakdown(result):
    if result.get("net_pnl_inr") is None or not result.get("exit_complete"):
        return None
    midpoint = spread = impact = slippage = charge = 0.
    for order in result["entries"]+result["exits"]:
        units = order["requested_units"]
        if units != order["displayed_fill_units"]:
            raise ValueError("Incomplete depth must not be scored")
        buy = order["action"] == "BUY"
        sign = 1 if buy else -1
        bid, ask = order["original_best_bid"], order["original_best_ask"]
        mid = (bid+ask)/2
        best = ask if buy else bid
        midpoint -= sign*mid*units
        spread += sign*(best-mid)*units
        impact += sign*(order["observed_depth_turnover"]-best*units)
        slippage += sign*(order["turnover"]-order["observed_depth_turnover"])
        charge += order["fees"]
    implied = midpoint-spread-impact-slippage-charge
    if abs(implied-result["net_pnl_inr"]) > .02:
        raise ValueError("Replay cost reconciliation failed")
    return {"midpoint_gross_inr": fees._money(midpoint), "spread_cost_inr": fees._money(spread),
            "depth_impact_inr": fees._money(impact), "residual_slippage_inr": fees._money(slippage),
            "fees_inr": fees._money(charge), "net_inr": result["net_pnl_inr"]}


def scenario(db, candidate, decision, hold, delay, capital, slippage, now, *, exit_config=None):
    due, deadline = exit_clock(decision, hold)
    expected = {b["identity"]: tuple(b["terms"]) for b in candidate["legs"]}
    if due <= decision:
        return {"state": "no_time_before_deadline", "net_pnl_inr": None}
    def lookup(identity, eligible, end, current):
        row, error = r._first_on_db(db, identity, eligible, end, current)
        if row and terms(row) != expected[identity]:
            return None, "first_book_contract_terms_changed"
        return row, error
    risk_args={}
    if "sizing" in candidate:
        size=candidate["sizing"]
        if size["selected_lots"]!=candidate["lots"] or size["capital_inr"]!=capital:
            raise ValueError("Frozen sizing budget mismatch")
        risk_args["max_modeled_loss"]=size["max_modeled_loss_inr"]
    if exit_config is not None:
        from . import banknifty_adaptive_exit_research as adaptive
        if "sizing" not in candidate:
            raise ValueError("Adaptive exit research requires risk-budget candidates")
        risk_args["exit_planner"]=adaptive.planner(db,candidate,exit_config,
             participation=PARTICIPATION,slippage=slippage,fee=FEE)
    replay = r.replay(strategy=candidate["strategy"], identities=list(expected),
                      decision_utc=p._iso(decision), lots=candidate["lots"],
                      capital=capital, hold_minutes=hold, latency_ms=delay,
                      window_seconds=WINDOW_SECONDS, max_skew_seconds=2,
                      participation_pct=PARTICIPATION, slippage_bps=slippage,
                      exit_decision=due, liquidate_by=deadline, fixed_fee_per_side=FEE,
                      now=now, first_book=lookup, **risk_args)
    return {**replay, "cost_breakdown": breakdown(replay),
            "hold_minutes_requested": hold, "forced_exit_clock_capped": due < decision+timedelta(minutes=hold)}


def summarize(cases):
    grouped = defaultdict(list)
    for item in cases:
        grouped[(item["kind"], item["hold_minutes"], item["delay_ms"])].append(item)
    summary = {}
    for kind in KINDS:
        for hold in HOLDS:
            key = f"{kind}:{hold}m"
            per_delay = {}
            common = None
            for delay in DELAYS:
                rows = grouped[(kind, hold, delay)]
                complete = [x for x in rows if x["result"].get("net_pnl_inr") is not None]
                index = {x["case_id"] for x in complete}
                common = index if common is None else common & index
                per_delay[str(delay)] = {
                    "selected_cases": len(rows), "complete": len(complete),
                    "unresolved_after_entry": sum(bool(x["result"].get("entry_complete")) and
                                                  not bool(x["result"].get("exit_complete")) for x in rows),
                    "states": dict(Counter(x["result"]["state"] for x in rows)),
                    "conditional_mean_net_inr": round(mean(x["result"]["net_pnl_inr"] for x in complete),2) if complete else None,
                }
            for delay in DELAYS:
                matched = [x["result"]["net_pnl_inr"] for x in grouped[(kind,hold,delay)] if x["case_id"] in common]
                per_delay[str(delay)]["matched_all_delays_mean_net_inr"] = round(mean(matched),2) if matched else None
            summary[key] = {"matched_all_delays_cases": len(common), "delays_ms": per_delay}
    return summary


def run(db, dates, *, capital=100000., lots=1, slippage=SLIPPAGE, risk_budget=None, now=None, progress=None):
    now = now or datetime.now(timezone.utc)
    p._check(capital,1000,1e7,"capital")
    p._check(slippage,0,100,"adverse slippage")
    if risk_budget is not None:
        p._check(risk_budget,0,capital,"per-position modeled loss budget")
    limit=3 if risk_budget is None else sizing.MAX_LOTS
    if type(lots) is not int or not 1<=lots<=limit or not 1<=len(dates)<=10 or len(set(dates))!=len(dates):
        raise ValueError("Choose 1–10 distinct completed sessions and bounded whole lots")
    cases=[]; decisions=[]; selected_sizes=Counter()
    for day in sorted(dates):
        d=date.fromisoformat(day)
        if d.weekday()>=5 or d>=now.astimezone(p.IST).date():
            raise ValueError("Use completed observed regular weekdays")
        if progress:progress("EXECUTION MATRIX "+day)
        for clock in CLOCKS:
            decision=datetime.combine(d,time.fromisoformat(clock),p.IST).astimezone(timezone.utc)
            candidates,state=(select_at(db,decision,capital,lots,slippage) if risk_budget is None else
                              select_at(db,decision,capital,lots,slippage,risk_budget=risk_budget))
            decisions.append({"date":day,"clock_ist":clock,"state":state,
                              "candidate_kinds":[x["kind"] for x in candidates]})
            for candidate in candidates:
                selected_sizes[str(candidate["lots"]) if "lots" in candidate else str(lots)]+=1
                key=day+":"+clock+":"+candidate["kind"]
                for hold in HOLDS:
                    for delay in DELAYS:
                        result=scenario(db,candidate,decision,hold,delay,capital,slippage,now)
                        cases.append({"case_id":key,"kind":candidate["kind"],"hold_minutes":hold,
                                      "delay_ms":delay,"candidate":candidate,"result":result})
    completed=sum(c["result"].get("net_pnl_inr") is not None for c in cases)
    return {"version":VERSION,"state":"conditional_execution_sensitivity" if completed else "insufficient_observed_quote_windows",
            "dates":sorted(dates),"clocks_ist":list(CLOCKS),"holds_minutes":list(HOLDS),
            "delays_ms":list(DELAYS),"window_seconds":WINDOW_SECONDS,"liquidate_by_ist":"15:20",
            "capital_inr":capital,"fixed_lots":lots if risk_budget is None else None,
            "sizing_mode":"fixed_lots" if risk_budget is None else "predecision_modeled_risk_budget",
            "max_lots":lots,"max_modeled_loss_per_position_inr":risk_budget,
            "selected_lot_counts_by_candidate":dict(selected_sizes),
            "fixed_total_fee_per_leg_side_inr":FEE,
            "slippage_bps":slippage,"depth_participation_pct":PARTICIPATION,
            "selected_decisions":sum(bool(x["candidate_kinds"]) for x in decisions),
            "decision_states":dict(Counter(x["state"] for x in decisions)),
            "scenario_count":len(cases),"complete_scenarios":completed,
            "summary":summarize(cases),"decisions":decisions,"cases":cases,
            "warning":("Fixed predecision contract choices near the Rs 300 premium preference; "
                       "not a direction forecast or optimal contract search. One matched conditional "
                       "quote-depth replay per scenario, not a sequential account. Censored windows "
                       "are not zero P&L, and no overnight fill is invented. The Rs 30 fee is a modeling "
                       "assumption per executed leg side, not actual statutory/broker fees. "
                       "A spread's displayed simultaneous fills and funding proxy do not certify actual margin, "
                       "market impact or sequential legging. In risk-budget mode, lots are chosen "
                       "at decision time with current displayed roundtrip depth, separate gross buy "
                       "funding and modeled loss caps including exit fee reserve. Frozen lots are "
                       "conditionally rechecked on the first delayed book; a rejection is not a "
                       "real order cancellation or guaranteed maximum realized loss. No actual orders or live promotion."),
            "broker_orders_enabled":False,"actual_fills_observed":False,"trade_qualified":False}
