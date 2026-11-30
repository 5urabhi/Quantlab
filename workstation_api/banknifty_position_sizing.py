"""Whole-lot risk-budget sizing from verified contemporaneous debit books.

No signal, expected return, actual margin, or broker order is inferred.
The maximum-loss input is an explicit research constraint, not a stop-loss
promise. Choose a size once and freeze it for all delay/hold comparisons.
"""
from . import depth_replay as replay, paper_execution as paper

VERSION="banknifty_debit_sizing_v1"
MAX_LOTS=10


def choose(strategy,books,decision,*,capital,max_modeled_loss,max_lots,
           participation_pct,slippage_bps,fixed_fee_per_side,
           max_book_age=8.,max_skew=2.,broker_profile="zerodha"):
    paper._check(capital,1000,1e7,"capital")
    paper._check(max_modeled_loss,0,capital,"modeled loss budget")
    paper._check(participation_pct,1,100,"depth participation")
    paper._check(slippage_bps,0,100,"slippage")
    paper._check(fixed_fee_per_side,0,1000,"fixed total fee per side")
    paper._check(max_book_age,0,60,"book age")
    paper._check(max_skew,0,30,"book skew")
    if type(max_lots) is not int or not 1<=max_lots<=MAX_LOTS:
        raise ValueError("Choose 1–10 maximum whole lots")
    if strategy not in replay.DEBIT_RISK_STRATEGIES or broker_profile not in replay.fees.BROKER_PROFILES:
        raise ValueError("Unsupported risk-budget debit strategy or fee profile")
    base={"version":VERSION,"selected_lots":0,"capital_inr":capital,
          "max_modeled_loss_inr":max_modeled_loss,"max_lots":max_lots,
          "fixed_fee_per_leg_side_inr":fixed_fee_per_side,"ladder":[],
          "selected_budget":None,"broker_margin_verified":False,
          "actual_max_loss_certified":False,"broker_orders_enabled":False}
    if max_modeled_loss==0:
        return {**base,"reason":"modeled_loss_budget_exhausted"}
    if not books or (strategy=="LONG_OPTION" and len(books)!=1):
        raise ValueError("Invalid debit leg count")
    if strategy!="LONG_OPTION":
        replay.studio._validate_structure(strategy,books)
    actions=("BUY",) if strategy=="LONG_OPTION" else replay.studio.STRATEGIES[strategy]["actions"]
    lot=books[0]["lot_size"]
    if type(lot) is not int or lot<=0:
        raise ValueError("Require verified whole-lot size")
    stamps=[book["stamp"] for book in books]
    if any(not 0<=(decision-stamp).total_seconds()<=max_book_age for stamp in stamps):
        return {**base,"reason":"missing_or_stale_predecision_book"}
    if (max(stamps)-min(stamps)).total_seconds()>max_skew:
        return {**base,"reason":"unsynchronized_predecision_legs"}
    rows=[]
    for lots in range(1,max_lots+1):
        units=lot*lots
        entry=[replay._execute(b,a,units,participation_pct,slippage_bps,broker_profile,
                               fixed_fee_per_side=fixed_fee_per_side)
               for b,a in zip(books,actions)]
        budget=replay.debit_budget(strategy,books,actions,entry,units,capital=capital,
                                  max_modeled_loss=max_modeled_loss,participation_pct=participation_pct,
                                  slippage_bps=slippage_bps,broker_profile=broker_profile,
                                  fixed_fee_per_side=fixed_fee_per_side)
        rows.append({"lots":lots,**budget})
    selected=next((r for r in reversed(rows) if r["accepted"]),None)
    return {**base,"lot_size":lot,"ladder":rows,"selected_budget":selected,
            "selected_lots":selected["lots"] if selected else 0,
            "reason":"largest_supported_whole_lot_size" if selected else "no_lot_within_modeled_budgets"}
