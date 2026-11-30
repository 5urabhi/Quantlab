"""Causal mark-triggered exit research on original, saved quote depth.

Reuse the existing deterministic paper exit policy, but preserve the execution
matrix's fixed costs, risk-budget gates, first-receipt windows and deadline.
A mark triggers an exit request; it is never booked as the execution price.
"""
from datetime import timedelta
import sqlite3
from . import depth_replay as r, auto_paper_selection as sel
from . import dynamic_exit_policy as policy, market_context as context

VERSION="banknifty_adaptive_exit_v1"
MODES=("target_stop","trailing","signal_reversal","adaptive")
POLL_SECONDS=policy.POLL_SECONDS


def validate(config):
    if not isinstance(config,dict) or config.get("exit_mode") not in MODES:
        raise ValueError("Choose an explicit supported adaptive research exit mode")
    out={"exit_mode":config["exit_mode"]}
    for name in ("stop_net","target_net","trail_net"):
        out[name]=r.paper._check(config.get(name),1,1e7,name)
    grace=config.get("liquidity_grace_seconds",20)
    if type(grace) is not int or not 5<=grace<=120:
        raise ValueError("Choose a liquidity grace of 5–120 seconds")
    return {**out,"liquidity_grace_seconds":grace}


def _terms(book):
    return book["expiry"],float(book["strike"]),book["option_type"],book["lot_size"]


def _mark(db,now,entry,entries,*,lots,participation,slippage,fee,book_lookup):
    original=tuple(b["identity"] for b in entry)
    books=[book_lookup(db,i,now) for i in original]
    if any(b is None for b in books):
        return None
    if any(b["identity"]!=identity or _terms(b)!=_terms(a)
           for a,b,identity in zip(entry,books,original)):
        return None
    stamps=[b["stamp"] for b in books]
    if (min(stamps)<max(b["stamp"] for b in entry)
            or any(not 0<=(now-t).total_seconds()<=sel.MAX_BOOK_AGE for t in stamps)
            or (max(stamps)-min(stamps)).total_seconds()>sel.MAX_SKEW):
        return None
    units=lots*entry[0]["lot_size"]
    closes=[r._execute(book,"SELL" if e["action"]=="BUY" else "BUY",units,
                       participation,slippage,"zerodha",fixed_fee_per_side=fee)
            for book,e in zip(books,entries)]
    if any(e["displayed_fill_units"]!=units for e in closes):
        return None
    net=r.fees._money(sum(e["cashflow"] for e in entries+closes))
    return {"mark_net_inr":net,"mark_observed_utc":r.paper._iso(now),
            "mark_book_utc":r.paper._iso(max(stamps)),
            "mark_books":[{"identity":b["identity"],"known_utc":b["received_utc"],
                           "sha256":b["digest"]} for b in books],
            "liquidity_bad":any(b["spread_bps"]>250 for b in books)}


def planner(db,candidate,config,*,participation,slippage,fee,
            book_lookup=None,signal_lookup=None):
    cfg=validate(config)
    size=candidate["sizing"]
    kind=candidate["kind"]
    direction="UP" if kind in ("long_ce","bull_call_debit") else "DOWN"
    book_lookup=book_lookup or sel.latest_book
    def signal(now):
        if signal_lookup is not None:
            return signal_lookup(db,now)
        if not context._exists(db,"live_minute_bars"):
            return None
        try:
            return policy.signal_from_db(db,now)
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc):return None
            raise

    def choose(entry,entries,first_clock,maximum_clock):
        row={"config":cfg,"hold_deadline_utc":r.paper._iso(maximum_clock),
             "risk_budget_inr":size["max_modeled_loss_inr"],
             "source":{"direction":direction},"peak_net_inr":None,"trail_armed":False}
        trace=[]
        clock=first_clock
        while True:
            mark=None;sig=None
            if clock<maximum_clock:
                mark=_mark(db,clock,entry,entries,lots=candidate["lots"],
                           participation=participation,slippage=slippage,fee=fee,book_lookup=book_lookup)
                if cfg["exit_mode"] in ("signal_reversal","adaptive"):
                    sig=signal(clock)
            trigger,changes=policy.evaluate(row,clock,mark,sig)
            row.update(changes)
            trace.append({"clock_utc":r.paper._iso(clock),"mark":mark,
                          "ema_direction":policy.ema_direction(sig,clock),
                          "peak_net_inr":row.get("peak_net_inr"),
                          "trail_armed":row.get("trail_armed",False),
                          "trail_floor_inr":row.get("trail_floor_inr"),
                          "trigger":trigger})
            if trigger:
                return clock,{"version":VERSION,"exit_trigger":trigger,
                              "first_monitor_utc":r.paper._iso(first_clock),
                              "maximum_exit_utc":r.paper._iso(maximum_clock),
                              "trigger_clock_utc":r.paper._iso(clock),
                              "poll_seconds":POLL_SECONDS,"config":cfg,"trace":trace,
                              "marks_are_fills":False}
            clock=min(clock+timedelta(seconds=POLL_SECONDS),maximum_clock)
    return choose
