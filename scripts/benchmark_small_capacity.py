"""Read-only, receipt-backed cross-sectional cash-equity research.

Fixed long-only residual mean-reversion and momentum hypotheses. No broker,
shorts, fitted model, synthetic bars, or assertion of institutional activity.
Each policy has a separate non-overlapping hypothetical account.
"""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import date, datetime, timedelta
import json
import math
from pathlib import Path
from statistics import mean, median
import uuid
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
IST = ZoneInfo("Asia/Kolkata")
POLICIES = ("residual_reversion", "residual_momentum")
SLIPPAGE_BPS = (5, 10, 20)


def valid_price(x):
    return math.isfinite(float(x)) and float(x) > 0


def window_fingerprint(rows, start, end):
    """Hash the normalized observed input grid, not unrelated file append bytes.

    Include the exact interval, session keys, shape, OHLCV values and missing
    slots. Canonicalize NaN payloads and signed zero across platforms.
    This is supplementary to, never a replacement for, raw receipt validation.
    """
    from hashlib import sha256
    import numpy as np
    left, right = start.isoformat(), end.isoformat()
    h = sha256(("quantlab-equity-window-v1|" + left + "|" + right + "\n").encode())
    for day, a in sorted(rows.items()):
        if not left <= day < right:
            continue
        x = np.array(a, dtype="<f8", order="C", copy=True)
        x[np.isnan(x)] = np.nan
        x[x == 0] = 0.
        h.update((json.dumps([day, list(x.shape)], separators=(",", ":")) + "\n").encode())
        h.update(x.tobytes(order="C"))
    return h.hexdigest()


def signals(panel, day, minute, lookback, min_peers):
    """Causal: only the current completed close and earlier close are used.
    Require the whole observed formation window, not forward-filled prices.
    """
    values = {}
    for identity, sessions in panel.items():
        a = sessions.get(day)
        if a is None or minute >= len(a) or minute < lookback:
            continue
        closes = a[minute-lookback:minute+1, 3]
        if not all(valid_price(x) for x in closes):
            continue
        values[identity] = (float(closes[-1])/float(closes[0])-1)*10000
    if len(values) < min_peers:
        return {}
    benchmark = median(values.values())
    return {identity: r-benchmark for identity,r in values.items()}


def choose(residuals, policy, threshold):
    if not residuals:
        return None
    identity, value = (min if policy=="residual_reversion" else max)(
        residuals.items(), key=lambda item:(item[1],item[0]))
    if (policy=="residual_reversion" and value<=-threshold or
            policy=="residual_momentum" and value>=threshold):
        return identity, value
    return None


def simulate(panel, days, *, policy, slippage_bps, capital=100000.,
             allocation=10000., fee=60., threshold=40., lookback=15,
             hold=15, min_peers=10, entry_delay=1, minutes_for=None):
    """One position max; no future-based selection or replacement.
    Decision follows close of bar t. Entry is bar t+1+delay open, exit is
    open hold minutes later. Any unknown exit blocks the account rather than
    discarding the trade. This is an OHLC price proxy, not a fill simulator.
    """
    if (policy not in POLICIES or min(capital,allocation,threshold)<=0
            or allocation>capital or fee<0 or not 0<=slippage_bps<10000
            or min(lookback,hold,min_peers,entry_delay)<1):
        raise ValueError("Invalid strategy parameters")
    equity = capital
    trades, daily, counts = [], [], Counter()
    peak, drawdown = equity, 0.
    blocked = False
    slip = slippage_bps/10000
    for day in days:
        start_equity = equity
        if blocked:
            counts["days_after_unresolved_exit"]+=1
            continue
        available_at = 0
        day_count = 0
        # 09:15 IST is minute 0, 15:20 is minute 365.
        # Fixed schedule; no daily trade quota. Stop before possible close.
        for t in range(lookback, 366, 15):
            entry = t+1+entry_delay
            exit_ = entry+hold
            if exit_>365:
                break
            if t<available_at:
                counts["position_busy"]+=1
                continue
            counts["scheduled_decisions"]+=1
            residuals = signals(panel,day,t,lookback,min_peers)
            if not residuals:
                counts["insufficient_peer_coverage"]+=1
                continue
            chosen = choose(residuals,policy,threshold)
            if chosen is None:
                counts["no_signal"]+=1
                continue
            identity, residual = chosen
            counts["signals"]+=1
            if minutes_for and exit_>=minutes_for(identity,day):
                counts["outside_known_session"]+=1
                continue
            a = panel[identity][day]
            if entry>=len(a) or not valid_price(a[entry,0]):
                counts["entry_price_missing"]+=1
                available_at = entry
                continue
            # Size using only the completed decision price; gap risk at entry
            # cannot be cured by silently resizing with future prices.
            budget = min(allocation,equity)
            planned_buy = float(a[t,3])*(1+slip)
            shares = max(0,math.floor((budget-fee)/planned_buy))
            buy = float(a[entry,0])*(1+slip)
            if shares<1:
                counts["unaffordable"]+=1
                continue
            if shares*buy+fee>budget:
                counts["entry_budget_exceeded"]+=1
                available_at = entry
                continue
            available_at = exit_
            if exit_>=len(a) or not valid_price(a[exit_,0]):
                counts["unresolved_exit"]+=1
                trades.append({"day":day,"identity":identity,"decision_minute":t,
                               "entry_minute":entry,"planned_exit_minute":exit_,
                               "buy":buy,"shares":shares,"residual_bps":residual,
                               "state":"unresolved_exit"})
                blocked=True
                break
            sell = float(a[exit_,0])*(1-slip)
            net = (sell-buy)*shares-fee
            equity += net
            peak = max(peak,equity)
            drawdown = max(drawdown,(peak-equity)/peak)
            counts["resolved"]+=1
            day_count+=1
            gap = any(not valid_price(x) for x in a[entry:exit_+1,3])
            counts["resolved_with_path_gap"]+=int(gap)
            trades.append({"day":day,"identity":identity,"decision_minute":t,
                           "entry_minute":entry,"exit_minute":exit_,
                           "buy":buy,"sell":sell,"shares":shares,
                           "residual_bps":residual,"net":round(net,6),
                           "path_gap":gap,"state":"resolved"})
        daily.append({"day":day,"resolved_trades":day_count,
                      "realized_net":round(equity-start_equity,6),
                      "unresolved_position":blocked})
    nets = [x["net"] for x in trades if x["state"]=="resolved"]
    return {"policy":policy,"slippage_bps_per_side":slippage_bps,
            "state":"blocked_unresolved_exit" if blocked else "complete_proxy",
            "counts":dict(counts),"resolved_net":round(sum(nets),2),
            "mean_resolved_net":round(mean(nets),2) if nets else None,
            "positive_resolved":sum(n>0 for n in nets),
            "realized_equity":round(equity,2),
            "realized_drawdown_pct":round(drawdown*100,4),
            "daily":daily,"trades":trades}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--days",type=int,default=90)
    p.add_argument("--end-exclusive",type=date.fromisoformat,
                   default=datetime.now(IST).date())
    p.add_argument("--capital",type=float,default=100000)
    p.add_argument("--allocation",type=float,default=10000)
    p.add_argument("--round-trip-cost",type=float,default=60)
    p.add_argument("--threshold-bps",type=float,default=40)
    p.add_argument("--min-peers",type=int,default=10)
    p.add_argument("--entry-delay-minutes",type=int,default=1)
    a = p.parse_args()
    if not 14<=a.days<=365 or a.end_exclusive>datetime.now(IST).date():
        p.error("Use 14-365 calendar days ending no later than today's IST date")
    if (not all(math.isfinite(x) for x in (a.capital,a.allocation,a.round_trip_cost,a.threshold_bps))
            or not 0<a.allocation<=a.capital or a.round_trip_cost<0
            or a.threshold_bps<=0 or not 2<=a.min_peers<=500
            or not 1<=a.entry_delay_minutes<=10):
        p.error("Invalid account or strategy settings")
    # Reuse original receipt/hash verification and observed minute grid.
    from scripts.audit_banknifty_underlying import equity_ids, read_equity, minutes_for
    start=a.end_exclusive-timedelta(days=a.days)
    panel, evidence={},{}
    identities=[i for i in equity_ids({}) if i.startswith("NSE_EQ:")]
    for identity in identities:
        rows, meta = read_equity(identity,start,a.end_exclusive)
        if meta.get("state")=="verified":
            meta={**meta,"window_fingerprint_v1":window_fingerprint(rows,start,a.end_exclusive)}
        evidence[identity] = meta
        if meta.get("state")=="verified" and rows:
            panel[identity]=rows
    days=sorted(set().union(*(set(x) for x in panel.values())))
    if len(panel)<a.min_peers or len(days)<10:
        raise SystemExit("Insufficient receipt-verified NSE equity history; no result fabricated")
    # A fixed-date split is for descriptive stability, not a held-out claim:
    # all dates are evaluated with identical ex-ante rules, no fitted parameters.
    cut=max(1,int(len(days)*.7))
    params=dict(capital=a.capital,allocation=a.allocation,fee=a.round_trip_cost,
                threshold=a.threshold_bps,min_peers=a.min_peers,
                entry_delay=a.entry_delay_minutes,minutes_for=minutes_for)
    report={"version":1,"source":"receipt-verified local NSE cash-equity minute OHLC",
            "start":start.isoformat(),"end_exclusive":a.end_exclusive.isoformat(),
            "observed_sessions":len(days),"source_evidence":evidence,
            "universe_count":len(panel),"requested_identity_count":len(identities),
            "parameters":{"capital":a.capital,"allocation":a.allocation,
                "round_trip_cost":a.round_trip_cost,"threshold_bps":a.threshold_bps,
                "min_peers":a.min_peers,"lookback_minutes":15,"hold_minutes":15,
                "entry_delay_minutes":a.entry_delay_minutes},
            "earlier_dates":days[:cut],"later_dates":days[cut:],
            "runs":{},"broker_orders_enabled":False,
            "limitations":["Observed archive universe, not point-in-time market-wide membership; survivorship and selection bias remain.",
                           "Cross-sectional median of available equities, not sector-relative or a tradable market-neutral hedge.",
                           "Fixed rules, not trained or independently validated. Later period is descriptive, not untouched if repeatedly inspected.",
                           "OHLC open price with assumed slippage and flat cost, not actual fills, bid/ask, taxes or current tariff certification.",
                           "Long-only cash equity proxies; no options, short sales, derivatives settlement or real order calls.",
                           "No proof of lower institutional competition, corporate-action-adjusted returns, exact liquidity or tradable capacity.",
                           "Drawdown uses realized trade-close equity, not intratrade mark-to-market. Missing exits block that simulated account."]}
    for policy in POLICIES:
        for slip in SLIPPAGE_BPS:
            key=policy+"_"+str(slip)+"bps"
            report["runs"][key]={label:simulate(panel,subset,policy=policy,
                slippage_bps=slip,**params) for label,subset in
                (("earlier",days[:cut]),("later",days[cut:]))}
    folder=ROOT/"results"
    folder.mkdir(exist_ok=True)
    target=folder/("small_capacity_"+uuid.uuid4().hex+".json")
    with target.open("x",encoding="utf-8") as fd:
        json.dump(report,fd,indent=2,allow_nan=False)
    compact={k:{part:{x:y for x,y in r.items() if x not in ("daily","trades")}
                for part,r in run.items()} for k,run in report["runs"].items()}
    print(json.dumps({"universe_count":len(panel),"observed_sessions":len(days),
                      "runs":compact},indent=2,allow_nan=False))
    print("REPORT",target)


if __name__=="__main__":
    main()
