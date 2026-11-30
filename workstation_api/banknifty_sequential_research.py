"""Sequential single-position research environment with optional mark-triggered exits.

This is a semi-Markov macro-action environment, NOT a learned intraposition
policy, actual execution, or live broker account.
Only the chosen action's original quote-depth replay is requested. Unknown
execution terminates the session with a censored reward, not a fictitious fill.
"""
from copy import deepcopy
from collections import Counter
from datetime import date,datetime,time,timezone
from math import isfinite
from statistics import mean

from . import banknifty_execution_matrix as matrix, banknifty_execution_coverage as coverage
from . import paper_execution as p, advanced_options as ao
from . import banknifty_adaptive_exit_research as adaptive

VERSION="banknifty_sequential_macro_v1"
NO_TRADE="NO_TRADE"
POLICIES=("flat","long_ce","long_pe","bull_call_debit","bear_put_debit","observed_regime_direction")
GATE_REJECTIONS=("delayed_entry_budget_rejected","insufficient_hypothetical_risk_budget")


def _money(value):
    return matrix.fees._money(value)


def _number(value):
    if type(value) not in (int,float) or not isfinite(value):
        raise ValueError("Expected finite monetary evidence")
    return float(value)


class Session:
    """One independent historical session; decisions are flat-to-flat.

    The action interface exposes only predecision data. Delay is an
    exogenous experiment parameter. A holding period is committed at entry.
    No concurrent positions, compounding of the starting funding cap,
    reward for unobservable fills, or reward-completion based action mask.
    """
    def __init__(self,db,index,day,regular_dates,*,capital,session_loss_budget,
                 per_position_loss,max_lots,delay_ms,slippage_bps,now=None,exit_config=None):
        self.db=db;self.index=index;self.day=day
        self.now=now or datetime.now(timezone.utc)
        d=date.fromisoformat(day)
        if day not in regular_dates or d.weekday()>=5 or d>=self.now.astimezone(p.IST).date():
            raise ValueError("Expected completed observed regular weekday")
        p._check(capital,1000,1e7,"initial capital")
        p._check(session_loss_budget,0,capital,"session loss allowance")
        p._check(per_position_loss,0,capital,"per-position loss allowance")
        p._check(slippage_bps,0,100,"slippage")
        if type(max_lots) is not int or not 1<=max_lots<=10 or type(delay_ms) is not int or delay_ms not in matrix.DELAYS:
            raise ValueError("Invalid lots or exogenous delay")
        self.initial=float(capital)
        self.cash=float(capital)
        self.loss_limit=float(session_loss_budget)
        self.trade_limit=float(per_position_loss)
        self.max_lots=max_lots;self.delay=delay_ms;self.slippage=slippage_bps
        self.exit_config=adaptive.validate(exit_config) if exit_config is not None else None
        self.regular=sorted(set(regular_dates))
        self.clocks=[datetime.combine(d,time.fromisoformat(c),p.IST).astimezone(timezone.utc)
                     for c in matrix.CLOCKS]
        self.pos=0;self.gross_losses=0.;self.realized=0.
        self.status="active";self.trades=0;self.steps=[]
        self._candidates={};self._obs=None

    def budgets(self):
        funding=_money(max(0.,min(self.initial,self.cash)))
        remaining=_money(max(0.,self.loss_limit-self.gross_losses))
        return funding,remaining,_money(min(funding,remaining,self.trade_limit))

    def observe(self):
        if self.status!="active":
            return None
        if self._obs is not None:
            return deepcopy(self._obs)
        decision=self.clocks[self.pos]
        clock=decision.astimezone(p.IST).strftime("%H:%M")
        funding,remaining,risk=self.budgets()
        if funding<1000 or risk<=0:
            candidates=[];reason="funding_or_loss_budget_exhausted"
        else:
            candidates,reason=matrix.select_at(self.db,decision,funding,self.max_lots,self.slippage,risk_budget=risk)
        self._candidates={}
        public={}
        for c in candidates:
            kind=c["kind"]
            size=c["sizing"];budget=size["selected_budget"]
            if (kind not in matrix.KINDS or kind in self._candidates
                    or ao.timestamp(c["decision_utc"])!=decision
                    or ao.timestamp(c["chain_known_utc"])>decision
                    or any(ao.timestamp(b["known_utc"])>decision for b in c["legs"])
                    or size["selected_lots"]!=c["lots"] or not 1<=c["lots"]<=self.max_lots
                    or size["capital_inr"]!=funding or size["max_modeled_loss_inr"]!=risk
                    or budget is None or budget["accepted"] is not True
                    or _number(budget["gross_buy_funding_with_exit_fee_reserve_inr"])>funding
                    or _number(budget["modeled_loss_proxy_inr"])>risk):
                raise ValueError("Invalid frozen predecision candidate")
            self._candidates[kind]=deepcopy(c)
            # Explicit whitelist: no future scenario results or support flags.
            public[kind]={"lots":c["lots"],"legs":[{k:b[k] for k in
                ("identity","terms","bid","ask","known_utc","book_sha256")} for b in c["legs"]],
                "modeled_loss_proxy_inr":budget["modeled_loss_proxy_inr"],
                "funding_with_fee_reserve_inr":budget["gross_buy_funding_with_exit_fee_reserve_inr"],
                "immediate_roundtrip_net_inr":budget["immediate_roundtrip_net_inr"]}
        label=coverage.describe_at(self.index,self.day,clock,self.regular)
        self._obs={"session_date":self.day,"decision_utc":p._iso(decision),"clock_ist":clock,
                   "position":"flat","cash_inr":self.cash,"realized_prefix_net_inr":self.realized,
                   "available_funding_inr":funding,"remaining_session_loss_allowance_inr":remaining,
                   "per_position_modeled_loss_allowance_inr":risk,
                   "regime":label,"selection_state":reason,"candidates":public,
                   "actions":[NO_TRADE]+[f"{kind}:{h}" for kind in matrix.KINDS
                                         if kind in public for h in matrix.HOLDS]}
        return deepcopy(self._obs)

    def _advance(self,known):
        # The next flat decision must be strictly later than evidence of exit
        # (or of a conditional non-entry). Never overlap inventory.
        self.pos+=1
        while self.pos<len(self.clocks) and self.clocks[self.pos]<=known:
            self.pos+=1
        if self.pos==len(self.clocks):self.status="completed_flat"
        self._obs=None;self._candidates={}

    def _settled_net(self,result,candidate,decision,hold):
        """Check clocks, frozen units, original terms, fees and cashflows."""
        due,deadline=matrix.exit_clock(decision,hold)
        entry_stamp=ao.timestamp(result["entry_received_utc"])
        exit_stamp=ao.timestamp(result["exit_received_utc"])
        exit_ready=ao.timestamp(result["exit_ready_utc"])
        exit_end=ao.timestamp(result["exit_window_end_utc"])
        from datetime import timedelta
        ready=decision+timedelta(milliseconds=self.delay)
        actual_due=ao.timestamp(result["exit_decision_utc"])
        if self.exit_config is None:
            if actual_due!=due:
                raise ValueError("Fixed holding decision changed")
        else:
            plan=result["exit_plan"]
            first=ao.timestamp(result["entry_window_end_utc"])
            if (first!=ready+timedelta(seconds=matrix.WINDOW_SECONDS)
                    or not first<=actual_due<=due
                    or ao.timestamp(result["maximum_exit_decision_utc"])!=due
                    or ao.timestamp(plan["trigger_clock_utc"])!=actual_due
                    or ao.timestamp(plan["first_monitor_utc"])!=first
                    or ao.timestamp(plan["maximum_exit_utc"])!=due
                    or plan["config"]!=self.exit_config
                    or plan["marks_are_fills"] is not False):
                raise ValueError("Adaptive trigger outside verified decision bounds")
        if not (ready<=entry_stamp<=ready+timedelta(seconds=matrix.WINDOW_SECONDS)
                and entry_stamp<actual_due
                and exit_ready==actual_due+timedelta(milliseconds=self.delay)
                and exit_ready<=exit_stamp<=exit_end<deadline
                and exit_end<=exit_ready+timedelta(seconds=matrix.WINDOW_SECONDS)):
            raise ValueError("Incompatible sequential replay clocks")
        if (result.get("state")!="complete_conditional_quote_replay" or not result["entry_complete"]
                or not result["exit_complete"] or result["fixed_fee_per_side"]!=matrix.FEE
                or result["delayed_entry_budget_check"]["accepted"] is not True):
            raise ValueError("Incomplete sequential settlement")
        expected=candidate["legs"]
        actions=("BUY",) if candidate["strategy"]=="LONG_OPTION" else matrix.r.studio.STRATEGIES[candidate["strategy"]]["actions"]
        total=0.
        for stage,orders,lo,hi in (("entry",result["entries"],ready,entry_stamp),
                                  ("exit",result["exits"],exit_ready,exit_stamp)):
            if len(orders)!=len(expected):raise ValueError("Incomplete sequential legs")
            for leg,action,order in zip(expected,actions,orders):
                units=candidate["lots"]*leg["terms"][3]
                if stage=="exit":action="SELL" if action=="BUY" else "BUY"
                if (order["identity"]!=leg["identity"] or matrix.terms(order)!=tuple(leg["terms"])
                        or order["action"]!=action or order["requested_units"]!=units
                        or order["displayed_fill_units"]!=units or order["fees"]!=matrix.FEE
                        or not lo<=ao.timestamp(order["received_utc"])<=hi):
                    raise ValueError("Changed contract, units or receipt in sequential settlement")
                turnover=_number(order["turnover"])
                cashflow=_number(order["cashflow"])
                if turnover<=0 or abs(cashflow-((1 if action=="SELL" else -1)*turnover-matrix.FEE))>.011:
                    raise ValueError("Invalid leg cashflow")
                total+=cashflow
        net=_number(result["net_pnl_inr"])
        if abs(_money(total)-net)>.011:
            raise ValueError("Sequential cashflow reconciliation failed")
        return net,exit_end

    def step(self,action):
        obs=self.observe()
        if obs is None:raise ValueError("Session already terminal")
        if action not in obs["actions"]:raise ValueError("Action unavailable at decision time")
        decision=self.clocks[self.pos]
        row={"observation":obs,"action":action,"reward_inr":None,
             "execution_state":None,"next_observation":None}
        if action==NO_TRADE:
            row.update(reward_inr=0.,execution_state="flat_wait")
            self._advance(decision)
        else:
            kind,h=action.split(":");hold=int(h)
            candidate=self._candidates[kind]
            funding,_,risk=self.budgets()
            kwargs={"exit_config":self.exit_config} if self.exit_config is not None else {}
            result=matrix.scenario(self.db,candidate,decision,hold,self.delay,funding,self.slippage,self.now,**kwargs)
            row.update(execution_state=result["state"],entry_complete=bool(result.get("entry_complete")),
                       exit_complete=bool(result.get("exit_complete")),execution=result)
            if result["state"] in GATE_REJECTIONS and not result.get("entry_complete"):
                # Only an explicit full-book conditional model gate may yield
                # zero; missing or skewed/partial baskets remain unknown.
                row["reward_inr"]=0.
                self._advance(ao.timestamp(result["entry_received_utc"]))
            elif result.get("net_pnl_inr") is None:
                self.status="censored_unresolved_execution"
                self._obs=None;self._candidates={}
            else:
                delayed=result["delayed_entry_budget_check"]
                if (_number(delayed["gross_buy_funding_with_exit_fee_reserve_inr"])>funding
                        or _number(delayed["modeled_loss_proxy_inr"])>risk):
                    raise ValueError("Delayed entry exceeded frozen account budget")
                net,known=self._settled_net(result,candidate,decision,hold)
                self.realized=_money(self.realized+net)
                self.cash=_money(self.initial+self.realized)
                self.gross_losses=_money(self.gross_losses+max(0.,-net))
                self.trades+=1;row["reward_inr"]=net
                self._advance(known)
        row["terminated"]=self.status=="completed_flat"
        row["truncated"]=self.status=="censored_unresolved_execution"
        row["next_observation"]=self.observe()
        self.steps.append(row)
        return deepcopy(row)

    def result(self):
        return {"date":self.day,"state":self.status,"completed_trades":self.trades,
                "known_realized_prefix_net_inr":self.realized,
                "known_gross_losses_inr":self.gross_losses,
                "session_net_inr":self.realized if self.status=="completed_flat" else None,
                "ending_cash_inr":self.cash if self.status=="completed_flat" else None,
                "remaining_loss_allowance_for_known_prefix_inr":self.budgets()[1],
                "steps":self.steps}


def policy_action(policy,obs,hold):
    """Frozen smoke-test policies. Do not optimize using later outcomes."""
    if policy not in POLICIES or hold not in matrix.HOLDS:raise ValueError("Unknown baseline or hold")
    if policy=="flat":return NO_TRADE
    if policy=="observed_regime_direction":
        label=obs["regime"].get("regime")
        kind={"trend_up":"long_ce","reversal_up":"long_ce",
              "trend_down":"long_pe","reversal_down":"long_pe"}.get(label)
        if kind is None:return NO_TRADE
    else:kind=policy
    action=f"{kind}:{hold}"
    return action if action in obs["actions"] else NO_TRADE


def run(db,index,dates,regular_dates,*,capital=100000.,session_loss_budget=10000.,
        per_position_loss=10000.,max_lots=3,delay_ms=2000,hold_minutes=5,
        slippage_bps=matrix.SLIPPAGE,now=None,progress=None,exit_config=None):
    if not 1<=len(dates)<=10 or dates!=sorted(set(dates)) or hold_minutes not in matrix.HOLDS:
        raise ValueError("Choose 1–10 ordered sessions and a supported hold")
    exit_config=adaptive.validate(exit_config) if exit_config is not None else None
    results={}
    for name in POLICIES:
        episodes=[]
        for day in dates:
            if progress:progress(f"SEQUENTIAL {name} {day}")
            env=Session(db,index,day,regular_dates,capital=capital,session_loss_budget=session_loss_budget,
                        per_position_loss=per_position_loss,max_lots=max_lots,delay_ms=delay_ms,
                        slippage_bps=slippage_bps,now=now,exit_config=exit_config)
            while env.status=="active":
                env.step(policy_action(name,env.observe(),hold_minutes))
            episodes.append(env.result())
        known=[e["session_net_inr"] for e in episodes if e["session_net_inr"] is not None]
        results[name]={"episodes":episodes,"states":dict(Counter(e["state"] for e in episodes)),
                       "completed_flat_sessions":len(known),"censored_sessions":len(episodes)-len(known),
                       "completed_trades":sum(e["completed_trades"] for e in episodes),
                       "conditional_mean_completed_session_net_inr":round(mean(known),2) if known else None,
                       "all_session_net_inr":_money(sum(known)) if len(known)==len(episodes) else None,
                       "execution_states":dict(Counter(s["execution_state"] for e in episodes for s in e["steps"])),
                       "adaptive_exit_triggers":dict(Counter(s["execution"]["exit_plan"]["exit_trigger"]
                          for e in episodes for s in e["steps"] if s.get("execution",{}).get("exit_plan")))}
    return {"version":VERSION,"state":"sequential_environment_smoke_test",
            "dates":dates,"initial_capital_per_independent_session_inr":capital,
            "session_loss_allowance_inr":session_loss_budget,"per_position_modeled_loss_inr":per_position_loss,
            "max_lots":max_lots,"delay_ms":delay_ms,"baseline_hold_minutes":hold_minutes,
            "slippage_bps":slippage_bps,"fixed_fee_per_leg_side_inr":matrix.FEE,
            "exit_config":exit_config,"exit_mode":exit_config["exit_mode"] if exit_config else "fixed",
            "liquidation_deadline_ist":"15:20","policies":results,
            "warning":("Independent daily reset, conditional quote-depth macro-action research; no live fills, "
                       "actual margin, guaranteed loss limits or continuous account return. Wins do not restore "
                       "the gross session loss allowance or increase starting funding. Missing execution "
                       "censors the session, so conditional completed-day means are not comparable strategy returns. "
                       "Regime labels are retrospective. Maximum hold is precommitted; optional deterministic "
                       "mark-triggered exits use only observations at or before each five-second poll. "
                       "Marks are not fills; no learned intrahold policy. No fitting or optimization; no RL training readiness claim."),
            "broker_orders_enabled":False,"trade_qualified":False,"rl_training_ready":False}
