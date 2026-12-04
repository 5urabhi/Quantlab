"""Wide read-only BANKNIFTY 20-level capture, adaptive to the full Dhan chain.

The nearest 120 eligible options remain subscribed; 80 bounded slots rotate
across other original listed contracts, without inventing prices or order books.
Original complete CE/PE chain snapshots cover every reported active expiry
separately. These are NOT 20-level books for unsampled contracts.

Dhan permits 50 instruments per twentydepth socket. Four sockets cover up to
200 at once, leaving a fifth connection for an existing live feed. Genuine
received books are stored at bounded rates in the one shared market library.
"""
from __future__ import annotations

from datetime import date, datetime
from queue import Empty, Full, Queue
from threading import Event, RLock
import json
import math
import os
import time

from . import auto_option_depth as auto
from . import market_depth, option_chain_live
from .depth_socket_pool import SocketPool
from uuid import uuid4
import logging

LOG = logging.getLogger('quantlab.depth.slots')
LEDGER_LOCK = RLock()

MODE = "atm_contracts_100_each"
CONTRACTS_PER_WING = 100
STRIKE_LEVELS_PER_WING = CONTRACTS_PER_WING // 2
MAX_CONNECTIONS = 4
PER_CONNECTION = 50
MAX_CONTRACTS = MAX_CONNECTIONS * PER_CONNECTION
NEAR_ATM_FAST_SECONDS = 3
SCALP_FAST_SECONDS = 1
SCALP_FAST_PER_SIDE = 6
SCALP_RESEARCH_CAPITAL = 17000.
SCALP_RESEARCH_PREMIUM = 180.
# Separate bounded collection lane for the Rs 100k / Rs 300 execution study.
# At most eight additional one-second sample opportunities, never sockets.
EXECUTION_FAST_PER_SIDE = 4
EXECUTION_FAST_POOL = 12
EXECUTION_FAST_SECONDS = 1
EXECUTION_RESEARCH_CAPITAL = 100000.
EXECUTION_RESEARCH_FEE = 30.
EXECUTION_RESEARCH_SLIPPAGE = 1.0005
# Keep the nearest 120 genuine contracts continuously subscribed. Rotate the
# remaining 80 slots across EVERY OTHER verified contract of the active expiry.
# No combination of sockets can observe all instruments continuously.
CORE_CONTRACTS = 120
ROTATING_CONTRACTS = MAX_CONTRACTS - CORE_CONTRACTS
MAX_OPPORTUNITY_CONTRACTS = 40
MAX_ACTIVE_DEPTH_CONTRACTS = 60
MIN_EXPLORATION_CONTRACTS = 20
ROTATION_SECONDS = 90
SOCKET_RECV_LIMIT = 1_000_000
QUEUE_MAX = 2500


def _verified(quote: dict, expiry: str) -> bool:
    identity = quote.get("identity")
    lot = quote.get("lot_size")
    ltp = quote.get("ltp")
    strike = quote.get("strike")
    return bool(
        quote.get("contract_master_verified")
        and isinstance(identity, str) and auto.SAFE_ID.fullmatch(identity)
        and quote.get("expiry") == expiry
        and quote.get("option_type") in ("CE", "PE")
        and isinstance(lot, int) and lot > 0
        and isinstance(strike, (int, float)) and math.isfinite(strike) and strike > 0
    )


def select_atm_contracts(chain: dict, cfg: dict, previous_ids=()) -> list[dict]:
    """Select real CE+PE pairs from exactly 50 listed strikes in each direction.

    The nearest *listed* strike is the ATM anchor. Do not assume a constant
    strike increment; some expiries can have different listing intervals.
    Only strikes with both independently verified CE and PE original source
    identities are counted. Missing contracts are reported, not invented.
    """
    spot = chain.get("underlying_spot")
    expiry = chain.get("expiry")
    if (not isinstance(spot, (int, float)) or not math.isfinite(spot)
            or spot <= 0 or not isinstance(expiry, str) or not expiry):
        raise ValueError("BANKNIFTY original chain has no valid spot/expiry")
    pairs: dict[float, dict[str, dict]] = {}
    for q in chain.get("contracts", []):
        if not isinstance(q, dict) or not _verified(q, expiry):
            continue
        strike = float(q["strike"])
        side = q["option_type"]
        # Never select ambiguous duplicate source observations for one term.
        if side not in pairs.setdefault(strike, {}):
            pairs[strike][side] = q
    # Anchor on *official-master-verified listed* strikes (including
    # untraded contracts with missing LTP). An unverified/synthetic strike
    # must never move ATM or shift the above/below wing selection.
    source_strikes = {
        float(q["strike"]) for q in chain.get("contracts", [])
        if isinstance(q, dict) and _verified(q, expiry)
    }
    if not source_strikes or not pairs:
        return []
    atm = min(source_strikes, key=lambda strike: (abs(strike - spot), strike))
    above = sorted((strike for strike, sides in pairs.items()
                    if strike > atm and "CE" in sides and "PE" in sides))
    below = sorted((strike for strike, sides in pairs.items()
                    if strike < atm and "CE" in sides and "PE" in sides),
                   reverse=True)
    chosen_above = above[:STRIKE_LEVELS_PER_WING]
    chosen_below = below[:STRIKE_LEVELS_PER_WING]
    selected = []
    used_ids = set()
    for wing, strikes in (("above", chosen_above), ("below", chosen_below)):
        for rank, strike in enumerate(strikes):
            for side in ("CE", "PE"):
                q = pairs[strike][side]
                identity = q["identity"]
                if identity in used_ids:
                    continue
                used_ids.add(identity)
                selected.append({
                    "identity": identity, "security_id": identity.split(":")[1],
                    "side": side, "strike": strike, "expiry": expiry,
                    "lot_size": q["lot_size"],
                    # A Dhan-verified security can have no last trade yet,
                    # especially far OTM; only original depth can confirm it.
                    "ltp": (float(q["ltp"])
                            if isinstance(q.get("ltp"), (int, float))
                            and math.isfinite(q["ltp"]) and q["ltp"] > 0
                            else None),
                    "bid": q.get("bid"), "ask": q.get("ask"),
                    "volume": q.get("volume") if isinstance(q.get("volume"), int) else 0,
                    "chain_received_utc": chain.get("received_utc"),
                    "wing": wing, "atm_strike": atm,
                    "priority_depth": rank == 0,
                })
    # Deterministic packing and no hidden substitution across wings.
    return selected


def select_full_chain_rotation(chain: dict, cfg: dict,
                               rotation_step: int = 0,
                               priority_ids=(), activity_ids=()) -> list[dict]:
    """Cover every Dhan-listed, master-verified option *over time*.

    The original complete option-chain snapshots cover all source strikes and
    expiries independently. This chooses <=200 simultaneous 20-level books,
    retaining the 120 closest verified CE/PE contracts and cyclically
    visiting up to 80 more original contracts. The ATM strike IS included.
    One-sided listings remain eligible; no phantom CE/PE partner is created.
    """
    spot = chain.get("underlying_spot")
    expiry = chain.get("expiry")
    if (not isinstance(spot, (int, float)) or not math.isfinite(spot)
            or spot <= 0 or not isinstance(expiry, str) or not expiry):
        raise ValueError("BANKNIFTY original chain has no valid spot/expiry")
    if not isinstance(rotation_step, int) or rotation_step < 0:
        raise ValueError("Rotation step must be a nonnegative integer")
    by_term: dict[tuple[float, str], list[dict]] = {}
    for row in chain.get("contracts", []):
        if not isinstance(row, dict) or not _verified(row, expiry):
            continue
        term = (float(row["strike"]), row["option_type"])
        by_term.setdefault(term, []).append(row)
    # Do not select ambiguous source terms or a reused exchange security ID.
    unique_terms = [rows[0] for rows in by_term.values() if len(rows) == 1]
    appearances: dict[str, int] = {}
    for row in unique_terms:
        ident = row["identity"]
        appearances[ident] = appearances.get(ident, 0) + 1
    verified = [row for row in unique_terms if appearances[row["identity"]] == 1]
    verified.sort(key=lambda row: (
        abs(float(row["strike"]) - spot), float(row["strike"]),
        row["option_type"]))
    if not verified:
        return []
    core = verified[:CORE_CONTRACTS]
    outer = verified[CORE_CONTRACTS:]
    by_id = {row["identity"]:row for row in outer}
    # Priorities come ONLY from source-backed fresh quote momentum, then must
    # re-match an exact original master-verified Dhan chain identity.
    active_priority = []
    for identity in priority_ids:
        item = by_id.get(identity)
        if item and item not in active_priority:
            active_priority.append(item)
            if len(active_priority) >= MAX_OPPORTUNITY_CONTRACTS:
                break
    prioritized = {row["identity"] for row in active_priority}
    # Separate real recent-trade activity from large % price movement.
    # Stable but genuinely traded options can now occupy depth slots;
    # reserve at least 20 slots for continued distant-strike discovery.
    activity_budget = min(
        MAX_ACTIVE_DEPTH_CONTRACTS,
        max(0, ROTATING_CONTRACTS - MIN_EXPLORATION_CONTRACTS
            - len(active_priority)))
    activity = []
    for identity in activity_ids:
        item = by_id.get(identity)
        if (item is not None and identity not in prioritized
                and item not in activity):
            activity.append(item)
            if len(activity) >= activity_budget:
                break
    activity_set = {row["identity"] for row in activity}
    remaining = [row for row in outer if
                 row["identity"] not in prioritized
                 and row["identity"] not in activity_set]
    free_slots = ROTATING_CONTRACTS - len(active_priority) - len(activity)
    if len(remaining) <= free_slots:
        visiting = remaining
    elif free_slots:
        offset = (rotation_step * free_slots) % len(remaining)
        visiting = (remaining[offset:] + remaining[:offset])[:free_slots]
    else:
        visiting = []
    chosen = (core + active_priority + activity + visiting)[:MAX_CONTRACTS]
    atm = min({float(row["strike"]) for row in verified},
              key=lambda strike: (abs(strike - spot), strike))
    result = []
    for rank, row in enumerate(chosen):
        strike = float(row["strike"])
        ident = row["identity"]
        ltp = row.get("ltp")
        result.append({
            "identity": ident, "security_id": ident.split(":")[1],
            "side": row["option_type"], "strike": strike, "expiry": expiry,
            "lot_size": row["lot_size"],
            "ltp": (float(ltp) if isinstance(ltp, (int, float))
                    and math.isfinite(ltp) and ltp > 0 else None),
            "bid": row.get("bid"), "ask": row.get("ask"),
            "volume": (row.get("volume") if isinstance(row.get("volume"), int)
                       else 0),
            "chain_received_utc": chain.get("received_utc"),
            "wing": ("above" if strike > atm else
                     "below" if strike < atm else "atm"),
            "atm_strike": atm,
            "priority_depth": (rank < 6 or
                               len(core) <= rank < len(core) + 6),
            "coverage_role": (
                "core" if rank < len(core) else
                "opportunity" if rank < len(core)+len(active_priority) else
                "active" if rank < len(core)+len(active_priority)+len(activity)
                else "rotating"),
        })
    return result


def _assign_scalp_sampling(selected, cfg, previous_fast=()):
    """Keep the fast lane inside the existing 200 subscribed identities.

    Prioritize stable, traded, affordable two-sided options by entry cost,
    normalized spread and recent genuine paired receipts. If the preferred
    size is unaffordable, fall back to smaller whole-lot research sizes.
    Chain-based estimates are NOT depth-verified execution or margin.
    """
    from . import paper_execution as paper
    previous_fast=set(previous_fast)|{item["identity"] for item in selected if item.get("scalp_fast_depth")}
    with auto.LOCK:
        observed=dict(auto.STATE.get("observed_by_contract",{}))
    now=auto._now()
    lots=cfg["lots"]
    for item in selected:
        item["scalp_fast_depth"]=False
        item["scalp_affordable_lots"]=0
    for side in ("CE","PE"):
        ranked=[]
        for item in selected:
            if item["side"]!=side or item.get("coverage_role") not in ("core","opportunity","active"):
                continue
            bid,ask=item.get("bid"),item.get("ask")
            if (not isinstance(bid,(int,float)) or not isinstance(ask,(int,float))
                    or not math.isfinite(bid) or not math.isfinite(ask)
                    or not 0<bid<=ask or item.get("volume",0)<=0):
                continue
            affordable=0
            for n in range(lots,0,-1):
                turnover=ask*item["lot_size"]*n*1.0005
                if turnover+paper._fees("BUY",turnover,"zerodha")<=SCALP_RESEARCH_CAPITAL:
                    affordable=n
                    break
            if not affordable:
                continue
            item["scalp_affordable_lots"]=affordable
            try:
                recent=(now-datetime.fromisoformat(observed[item["identity"]])).total_seconds()<=10
            except (KeyError,ValueError,TypeError):
                recent=False
            mid=(bid+ask)/2
            ranked.append((affordable<lots,item.get("coverage_role")!="core",
                           not recent,(ask-bid)/mid,
                           item["identity"] not in previous_fast,-item["volume"],
                           abs(mid-SCALP_RESEARCH_PREMIUM),item["identity"],item))
        for *_,item in sorted(ranked)[:SCALP_FAST_PER_SIDE]:
            item["scalp_fast_depth"]=True
    return selected


def _assign_execution_sampling(selected, cfg, spot):
    """Prioritize two near-premium anchors and nearby debit-spread hedge legs.

    This is collection priority, not a trading recommendation or fill model.
    Use only existing verified subscribed IDs; preserve the broad/core and
    legacy scalp lanes. Each side has a strict four-ID additional cap.
    """
    from . import market_context
    for item in selected:
        item["execution_fast_depth"] = False
        item["execution_fast_roles"] = []
    if not isinstance(spot, (int, float)) or not math.isfinite(spot) or spot <= 0:
        return selected
    target = float(cfg.get("target_premium", 300.))
    if not math.isfinite(target) or target <= 0:
        return selected
    # The replay selects among paired near-spot strikes. Do not invent a
    # counterpart or prioritize a malformed duplicate term.
    pairs = {}
    for item in selected:
        k = item.get("strike")
        side = item.get("side")
        if (not isinstance(k, (int, float)) or not math.isfinite(k)
                or k <= 0 or abs(k / spot - 1) > market_context.OPTION_BAND
                or side not in ("CE", "PE") or item.get("coverage_role") != "core"):
            continue
        key = (item["expiry"], float(k), item["lot_size"])
        pairs.setdefault(key, {}).setdefault(side, []).append(item)
    paired = [r[0] for sides in pairs.values() if set(sides) == {"CE", "PE"}
              and all(len(rows) == 1 for rows in sides.values()) for r in sides.values()]
    for side in ("CE", "PE"):
        # Match the execution study's near-spot candidate pool before
        # ranking premiums. The REST bid/ask is only a recording heuristic.
        pool = sorted((r for r in paired if r["side"] == side),
                      key=lambda r: (abs(r["strike"]-spot), r["identity"]))[:EXECUTION_FAST_POOL]
        valid = []
        for r in pool:
            bid, ask, lot = r.get("bid"), r.get("ask"), r["lot_size"]
            if (type(bid) not in (int, float) or type(ask) not in (int, float)
                    or not math.isfinite(bid) or not math.isfinite(ask)
                    or not 0 < bid <= ask or type(lot) is not int or lot <= 0
                    or r.get("volume", 0) <= 0
                    or ask*lot*EXECUTION_RESEARCH_SLIPPAGE + EXECUTION_RESEARCH_FEE > EXECUTION_RESEARCH_CAPITAL):
                continue
            valid.append(r)
        def spread(r):
            return (r["ask"]-r["bid"])/((r["ask"]+r["bid"])/2)
        ranked = sorted(valid, key=lambda r: (abs(r["ask"]-target), spread(r),
                                             abs(r["strike"]-spot), r["identity"]))
        chosen = {}
        def mark(r, role):
            ident = r["identity"]
            if ident not in chosen and len(chosen) >= EXECUTION_FAST_PER_SIDE:
                return
            chosen[ident] = r
            if role not in r["execution_fast_roles"]:
                r["execution_fast_roles"].append(role)
            r["execution_fast_depth"] = True
        for anchor in ranked[:2]:
            mark(anchor, "directional_anchor")
            hedges = [r for r in valid if r["expiry"] == anchor["expiry"]
                      and r["lot_size"] == anchor["lot_size"]
                      and (r["strike"] > anchor["strike"] if side == "CE"
                           else r["strike"] < anchor["strike"])
                      and r["bid"] < anchor["ask"]]
            if hedges:
                hedge = min(hedges, key=lambda r: (abs(r["strike"]-anchor["strike"]),
                                                   spread(r), r["identity"]))
                mark(hedge, "debit_vertical_hedge")
        for r in ranked:
            if len(chosen) >= EXECUTION_FAST_PER_SIDE:
                break
            mark(r, "backup_directional")
    return selected


def _sample_interval(candidate, broad_seconds):
    if candidate.get("execution_fast_depth"):
        return EXECUTION_FAST_SECONDS
    if candidate.get("scalp_fast_depth"):
        return SCALP_FAST_SECONDS
    return NEAR_ATM_FAST_SECONDS if candidate.get("priority_depth") else broad_seconds


def _full_chain_coverage(chain: dict, selected: list[dict]) -> dict:
    """Source/active subscription coverage, not invented price history."""
    source = [row for row in chain.get("contracts", [])
              if isinstance(row, dict) and _verified(row, chain.get("expiry"))]
    verified_ids = {row["identity"] for row in source}
    selected_ids = {row["identity"] for row in selected}
    strikes = [float(row["strike"]) for row in source]
    active = [row["strike"] for row in selected]
    rotating = sum(row.get("coverage_role") == "rotating" for row in selected)
    opportunities = sum(row.get("coverage_role") == "opportunity"
                        for row in selected)
    activity = sum(row.get("coverage_role") == "active" for row in selected)
    spot = float(chain["underlying_spot"])
    out_of_listed_range = bool(strikes and
                               (spot < min(strikes) or spot > max(strikes)))
    return {
        "source_spot_outside_listed_strikes": out_of_listed_range,
        "source_contracts_reported": len(chain.get("contracts", [])),
        "source_verified_depth_contracts": len(verified_ids),
        "source_strike_min": min(strikes) if strikes else None,
        "source_strike_max": max(strikes) if strikes else None,
        "subscribed_strike_min": min(active) if active else None,
        "subscribed_strike_max": max(active) if active else None,
        "subscribed_contracts": len(selected_ids),
        "rotating_contracts": rotating,
        "opportunity_depth_contracts": opportunities,
        "activity_depth_contracts": activity,
        "not_currently_depth_subscribed": len(verified_ids - selected_ids),
        "depth_is_all_contracts_simultaneously":
            not bool(verified_ids - selected_ids),
        "full_chain_archive_is_separate_from_depth": True,
    }


def _escaped_previous_range(spot: float, previous: list[dict]) -> bool:
    """Detect observed market moves beyond already subscribed strike bounds."""
    strikes = [float(row["strike"]) for row in previous
               if isinstance(row, dict) and isinstance(row.get("strike"), (int, float))
               and math.isfinite(row["strike"])]
    return bool(strikes and isinstance(spot, (int, float))
                and math.isfinite(spot) and
                (spot < min(strikes) or spot > max(strikes)))


def _retain_if_market_inside_core(chain: dict, previous: list[dict]) -> list[dict]:
    """Avoid dropping four healthy sockets for a tiny ATM flicker.

    Only retain a subscription while Dhan's new spot is still inside the
    middle 40% of the previous 120-contract core and every previous ID is
    still independently verified for the same exchange term and lot.
    """
    spot = chain.get("underlying_spot")
    if not isinstance(spot, (int, float)) or not math.isfinite(spot):
        return []
    core = [row for row in previous if row.get("coverage_role") == "core"]
    if not core or any(row.get("expiry") != chain.get("expiry") for row in previous):
        return []
    distances = [float(row["strike"]) for row in core]
    floor, ceiling = min(distances), max(distances)
    if not floor < ceiling or not (floor + .30 * (ceiling - floor)
                                   <= spot <= ceiling - .30 * (ceiling - floor)):
        return []
    by_id = {}
    duplicates = set()
    for option in chain.get("contracts", []):
        if not isinstance(option, dict) or not _verified(option, chain["expiry"]):
            continue
        identity = option["identity"]
        if identity in by_id:
            duplicates.add(identity)
        by_id[identity] = option
    if not previous or any(item["identity"] in duplicates or
          item["identity"] not in by_id or
          float(by_id[item["identity"]]["strike"]) != item["strike"] or
          by_id[item["identity"]]["option_type"] != item["side"] or
          by_id[item["identity"]]["lot_size"] != item["lot_size"]
          for item in previous):
        return []
    kept = []
    for item in previous:
        quote = by_id[item["identity"]]
        last = quote.get("ltp")
        kept.append({
            **item,
            "ltp": (float(last) if isinstance(last, (int, float)) and
                    math.isfinite(last) and last > 0 else None),
            "bid": quote.get("bid"), "ask": quote.get("ask"),
            "volume": (quote.get("volume") if isinstance(quote.get("volume"), int)
                       else 0),
            "chain_received_utc": chain.get("received_utc"),
        })
    return kept


def _coverage_diagnostics(chain: dict, selected: list[dict]) -> dict:
    """Explain source-limited ATM coverage without guessing missing options."""
    atm = selected[0]["atm_strike"] if selected else None
    result = {
        "source_pairs_above": 0, "source_pairs_below": 0,
        "missing_ltp_selected": sum(q.get("ltp") is None for q in selected),
        "rejection_explanations": {},
    }
    if atm is None:
        return result
    raw_pairs: dict[float, set[str]] = {}
    valid_pairs: dict[float, set[str]] = {}
    for q in chain.get("contracts", []):
        if not isinstance(q, dict) or q.get("expiry") != chain.get("expiry"):
            continue
        strike = q.get("strike")
        side = q.get("option_type")
        if (not isinstance(strike, (int, float)) or not math.isfinite(strike)
                or strike <= 0 or side not in ("CE", "PE") or strike == atm):
            continue
        raw_pairs.setdefault(float(strike), set()).add(side)
        if _verified(q, chain["expiry"]):
            valid_pairs.setdefault(float(strike), set()).add(side)
    for wing, test in (("above", lambda k: k > atm), ("below", lambda k: k < atm)):
        source_full = sum(1 for k, sides in raw_pairs.items()
                          if test(k) and sides == {"CE", "PE"})
        verified_full = sum(1 for k, sides in valid_pairs.items()
                            if test(k) and sides == {"CE", "PE"})
        result[f"source_pairs_{wing}"] = source_full
        result["rejection_explanations"][wing] = (
            f"{min(verified_full, 50)}/50 strike pairs verified against the "
            f"official master; {source_full} complete CE/PE strike pairs "
            f"returned by the nearest-expiry chain.")
    return result


def _record_original_pairs(index: int, books: list[tuple[dict, dict]],
                           received: datetime) -> None:
    """Track actual original packet receipt regardless of disk sampling."""
    if not books:
        return
    stamp = received.isoformat()
    with auto.LOCK:
        auto.STATE["received_pairs"] += len(books)
        auto.STATE["last_packet_utc"] = stamp
        timestamps = auto.STATE.setdefault("observed_by_contract", {})
        for _, candidate in books:
            timestamps[candidate["identity"]] = stamp
        socket_times = auto.STATE.setdefault("socket_last_paired_utc", {})
        socket_times[str(index)] = stamp


def _group_expiry_cutoff(group):
    """Earliest exact index-expiry cutoff, independent of segment close."""
    expiries = {date.fromisoformat(row["expiry"]) for row in group}
    return min(datetime.combine(day, auto.sessions.index_expiry_close(day), auto.IST)
               for day in expiries)


def _stalled_socket(now: float, last_original_pair: float, timeout: int = 120) -> bool:
    """Reconnect a socket with no original book pairs, even if peers are busy."""
    return now - last_original_pair > timeout


def socket_groups(selected: list[dict]) -> list[list[dict]]:
    """Four bounded 50-contract subscriptions, no duplicate IDs."""
    if len(selected) > MAX_CONTRACTS:
        raise ValueError("200-contract limit exceeded")
    ids = [c["security_id"] for c in selected]
    if len(ids) != len(set(ids)):
        raise ValueError("Duplicate Dhan security ID in 20-level subscription")
    if any(not isinstance(x, str) or not x.isdigit() for x in ids):
        raise ValueError("Unverified Dhan security ID")
    return [selected[i:i + PER_CONNECTION]
            for i in range(0, len(selected), PER_CONNECTION)]


def subscription(group: list[dict]) -> dict:
    """Provider documented RequestCode=23, maximum 50 instruments."""
    if not 1 <= len(group) <= PER_CONNECTION:
        raise ValueError("Dhan twentydepth supports 1-50 IDs per socket")
    return {"RequestCode": 23, "InstrumentCount": len(group),
            "InstrumentList": [
                {"ExchangeSegment": "NSE_FNO", "SecurityId": item["security_id"]}
                for item in group]}


def _read_socket(index: int, group: list[dict], url: str,
                 stop: Event, abort: Event, inbox: Queue,
                 connected: set[int], connected_lock: RLock,
                 sample_seconds: int, research=None, research_epoch=None, on_event=None,
                 connection_id=None) -> None:
    """Read one WebSocket, pair original book halves, enqueue sampled pairs.

    DB writes are performed exclusively by the coordinator to prevent four
    WebSocket readers fighting over SQLite write locks.
    """
    from websockets.sync.client import connect
    chosen = {c["security_id"]: c for c in group}
    pending: dict = {}
    last_emitted: dict[str, float] = {}
    last_pair = time.monotonic()
    first_pair = True
    failure = None
    cutoff = _group_expiry_cutoff(group)
    try:
        if stop.is_set() or abort.is_set() or auto._now() >= cutoff:
            return
        with connect(url, open_timeout=12, close_timeout=3,
                     max_size=SOCKET_RECV_LIMIT) as socket:
            if stop.is_set() or abort.is_set() or auto._now() >= cutoff:
                return
            socket.send(json.dumps(subscription(group)))
            if on_event:
                on_event('subscription_sent')
            with connected_lock:
                connected.add(index)
                auto._status_update(sockets_connected=len(connected),
                                    connected_socket_indices=sorted(connected),
                                    connected=True,
                                    state="connected_waiting_for_packets")
            while not stop.is_set() and not abort.is_set() and auto._market_open():
                try:
                    raw = socket.recv(timeout=1)
                    received_ns = time.perf_counter_ns()
                except TimeoutError:
                    if _stalled_socket(time.monotonic(), last_pair):
                        raise TimeoutError("No source book pairs on Dhan socket")
                    continue
                if not isinstance(raw, bytes):
                    continue
                now = auto._now()
                if now >= cutoff:
                    break  # No original continuous-session books after exact expiry.
                side_observations: dict[str, set[str]] = {}
                diagnostics: dict[str, int] = {}
                books = auto._paired_books(
                    raw, chosen, pending, now,
                    observed_sides=side_observations,
                    diagnostics=diagnostics)
                if side_observations or diagnostics:
                    # Only timestamps/counters: no original bids, asks,
                    # securities outside this socket, or credentials.
                    stamp = now.isoformat()
                    with auto.LOCK:
                        side_history = auto.STATE.setdefault(
                            "observed_sides_by_contract", {})
                        for identity, sides in side_observations.items():
                            observed = side_history.setdefault(identity, {})
                            for side in sides:
                                observed[side] = stamp
                        totals = auto.STATE.setdefault(
                            "depth_parser_diagnostics", {})
                        for name, count in diagnostics.items():
                            totals[name] = totals.get(name, 0) + count
                if not books:
                    if _stalled_socket(time.monotonic(), last_pair):
                        raise TimeoutError("No original book pairs on Dhan socket")
                    continue
                last_pair = time.monotonic()
                _record_original_pairs(index, books, now)
                if first_pair:
                    first_pair = False
                    if on_event:
                        on_event("first_valid_pair")
                stamp = time.monotonic()
                for book, candidate in books:
                    if connection_id is not None:
                        # Local capture provenance; original packet hashes
                        # and provider prices are unchanged.
                        book = {**book, "capture_connection_id": connection_id,
                                "capture_socket": index + 1}
                    if research is not None and research_epoch is not None:
                        research.offer(research_epoch,book,candidate,received_ns)
                    interval = _sample_interval(candidate, sample_seconds)
                    key = candidate["identity"]
                    if stamp - last_emitted.get(key, 0) < interval:
                        continue
                    try:
                        # Freeze per-receipt terms and cadence before the next chain update.
                        inbox.put_nowait((book, {**candidate, "requested_sample_seconds": interval}))
                        last_emitted[key] = stamp
                    except Full:
                        with auto.LOCK:
                            auto.STATE["dropped_depth_samples"] = (
                                auto.STATE.get("dropped_depth_samples", 0) + 1)
    except Exception as exc:
        # The WebSocket URL contains an access token: never log exception text.
        failure = type(exc).__name__
        if not stop.is_set() and auto._market_open():
            auto._status_update(last_error="Dhan 20-level socket " +
                                str(index + 1) + " interrupted (" +
                                type(exc).__name__ + "); reconnecting",
                                state="connection_or_source_error")
            abort.set()
    finally:
        with auto.LOCK:
            for row in group:
                identity = row["identity"]
                auto.STATE.get("observed_by_contract", {}).pop(identity, None)
                auto.STATE.get("observed_sides_by_contract", {}).pop(identity, None)
            auto.STATE.get("socket_last_paired_utc", {}).pop(str(index), None)
        with connected_lock:
            connected.discard(index)
            auto._status_update(sockets_connected=len(connected),
                                connected_socket_indices=sorted(connected),
                                connected=bool(connected))
        if on_event:
            on_event("ended", failure or ("retired" if stop.is_set() else
                     "contract_cutoff" if auto._now() >= cutoff else "market_closed"))


def _socket_event(session_id, index, epoch, group, event, reason=None):
    """Persist local connection boundaries, not fabricated market gaps."""
    stamp = auto._now()
    entry = {"version": 1, "session_id": session_id, "socket": index + 1,
             "connection_id": epoch, "at_utc": stamp.isoformat(), "event": event,
             "reason": reason, "identities": [r["identity"] for r in group]}
    try:
        path = auto._root() / ("depth_socket_events_" +
                              stamp.astimezone(auto.IST).strftime("%Y%m%d") + ".jsonl")
        with LEDGER_LOCK:
            if not auto.recorder_storage.allow("auto_depth"):
                raise OSError("Storage reserve")
            if path.is_symlink():
                raise OSError("Unsafe event path")
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(entry, separators=(",", ":")) + "\n")
    except (OSError, ValueError, RuntimeError):
        auto._status_update(socket_event_ledger_error=True)
    with auto.LOCK:
        events = dict(auto.STATE.get("socket_last_events", {}))
        events[str(index)] = entry
        auto.STATE["socket_last_events"] = events
    LOG.info("Depth slot=%s event=%s reason=%s contracts=%s", index+1,
             event, reason, len(group))


def _slot_reader(index, group, retire, cohort, *, url, session_id, inbox,
                 connected, connected_lock, sample_seconds, research):
    """Reconnect only this socket. Each attempt has a distinct research epoch."""
    failures = 0
    cutoff = _group_expiry_cutoff(group)
    while not retire.is_set() and auto._market_open() and auto._now() < cutoff:
        attempt = Event()
        epoch = uuid4().hex
        research_epoch = research.begin_connection(cohort) if research is not None else None
        started = time.monotonic()
        def event(name, reason=None):
            _socket_event(session_id, index, epoch, group, name, reason)
        event("attempt")
        _read_socket(index, group, url, retire, attempt, inbox, connected,
                     connected_lock, sample_seconds, research, research_epoch,
                     on_event=event, connection_id=epoch)
        if retire.is_set() or not auto._market_open() or auto._now() >= cutoff:
            return
        failures = 1 if time.monotonic()-started >= 60 else min(5, failures+1)
        delay = min(auto.MAX_RECONNECT_DELAY_SECONDS, 2**failures)
        with auto.LOCK:
            counts = dict(auto.STATE.get("socket_reconnect_counts", {}))
            counts[str(index)] = counts.get(str(index), 0) + 1
            auto.STATE["socket_reconnect_counts"] = counts
        retire.wait(delay)


def _publish_selection(session_id, pool, *, changed=True):
    selected = [row for group in pool.groups for row in group]
    if changed:
        auto._selection_receipt(session_id, selected)
    active = {r["identity"] for r in selected}
    with auto.LOCK:
        auto.STATE["contracts"] = [dict(row) for row in selected]
        for name in ("observed_by_contract", "observed_sides_by_contract", "latest"):
            auto.STATE[name] = {k:v for k,v in auto.STATE.get(name, {}).items() if k in active}
        auto.STATE["sockets_requested"] = sum(bool(g) for g in pool.groups)
        if changed:
            auto.STATE["selection_events"] += 1
    return selected


def _select(cfg: dict, previous_ids=(), rotation_step: int = 0,
            previous_contracts=(), hold_if_safe: bool = False) -> list[dict]:
    auto._refresh_master_if_needed()
    expiries = option_chain_live.expiries()
    chain = option_chain_live.chain(expiries["nearest_expiry"], force_refresh=True)
    age = abs((auto._now() - datetime.fromisoformat(chain["received_utc"])).total_seconds())
    if age > 90:
        raise ValueError("Original Dhan BANKNIFTY chain is stale")
    from . import full_option_feed
    ranked = full_option_feed.ranked_depth_candidates(limit=60)
    active = full_option_feed.ranked_active_depth(limit=80)
    priority_ids = [item["identity"] for item in ranked
                    if item["expiry"] == chain["expiry"]]
    activity_ids = [item["identity"] for item in active
                    if item["expiry"] == chain["expiry"]]
    selected = select_full_chain_rotation(
        chain, cfg, rotation_step, priority_ids=priority_ids,
        activity_ids=activity_ids)
    # A genuinely strong option move can enter the 20-level subset at the
    # next 20-second Dhan chain refresh; moderate events wait for rotation.
    old_ids = {row["identity"] for row in previous_contracts}
    urgent = any(item["score"] >= 70 and item["identity"] not in old_ids
                 and item["expiry"] == chain["expiry"] for item in ranked)
    if hold_if_safe and not urgent:
        selected = _retain_if_market_inside_core(chain, previous_contracts) or selected
    selected = _assign_scalp_sampling(selected, cfg,
        previous_fast=[c["identity"] for c in previous_contracts if c.get("scalp_fast_depth")])
    selected = _assign_execution_sampling(selected, cfg, chain["underlying_spot"])
    coverage = _full_chain_coverage(chain, selected)
    coverage["execution_fast_contracts"] = sum(bool(row.get("execution_fast_depth")) for row in selected)
    coverage["one_second_contracts"] = sum(_sample_interval(row, cfg["sample_seconds"]) == 1 for row in selected)
    coverage["scalp_fast_contracts"] = sum(bool(row.get("scalp_fast_depth")) for row in selected)
    diagnostic = _coverage_diagnostics(chain, selected)
    counts = {"above": 0, "below": 0, "atm": 0}
    for c in selected:
        counts[c["wing"]] += 1
    missing_unverified = (coverage["source_contracts_reported"] -
                          coverage["source_verified_depth_contracts"])
    warnings = []
    if missing_unverified > 0:
        warnings.append(str(missing_unverified) + " source entries cannot be "
                        "mapped to unique fresh Dhan instrument IDs")
    if coverage["source_spot_outside_listed_strikes"]:
        warnings.append("BANKNIFTY spot is outside Dhan's verified listed "
                        "strike range; no unlisted options can be invented")
    auto._status_update(
        last_chain_utc=chain["received_utc"],
        chain_spot=chain["underlying_spot"],
        current_expiry=chain["expiry"],
        atm_strike=selected[0]["atm_strike"] if selected else None,
        contracts_above=counts["above"],
        contracts_below=counts["below"],
        source_pairs_above=diagnostic["source_pairs_above"],
        source_pairs_below=diagnostic["source_pairs_below"],
        missing_ltp_selected=diagnostic["missing_ltp_selected"],
        rotation_step=rotation_step,
        **coverage,
        selection_warning="; ".join(warnings) if warnings else None,
    )
    return selected


def run(stop: Event) -> None:
    """Preserve normal recorder behavior unless explicit research is enabled."""
    from . import subsecond_research
    duration=subsecond_research.duration_from_env()
    capture=subsecond_research.Capture(duration) if duration else None
    try:
        _run(stop,capture)
    finally:
        if capture is not None:capture.close()


def _run(stop: Event, research=None) -> None:
    """Record nearby options continuously and visit more verified depth IDs over time."""
    failures = 0
    previous: list[dict] = []
    session_id: str | None = None
    daily_saved = 0
    rotation_step = 0
    next_rotation_due = 0.
    while not stop.is_set():
        cfg = auto._config()
        if not cfg["enabled"] or cfg.get("selection_mode") != MODE:
            auto._status_update(connected=False, state="disabled")
            return
        if not auto._market_open():
            auto._status_update(state="armed_waiting_for_nse_hours",
                                connected=False, sockets_connected=0)
            stop.wait(20)
            continue
        day = auto._now().astimezone(auto.IST).strftime("%Y%m%d")
        if session_id is None or not session_id.startswith("auto20_" + day):
            session_id = "auto20_" + day + "_" + uuid4().hex[:10]
            daily_saved = auto._daily_count(auto._now())
            previous = []
            rotation_step = 0
            next_rotation_due = 0.
            auto._status_update(
                session_id=session_id, snapshots_saved=0, received_pairs=0,
                selection_events=0, invalid_pairs=0, latest={},
                contracts=[], sockets_connected=0, dropped_depth_samples=0,
                contracts_above=0, contracts_below=0, last_error=None,
                observed_by_contract={}, socket_last_paired_utc={},
                observed_sides_by_contract={}, depth_parser_diagnostics={},
                connected_socket_indices=[], socket_last_events={},
                socket_reconnect_counts={}, socket_event_ledger_error=False,
                last_packet_utc=None,
                source_pairs_above=0, source_pairs_below=0,
                missing_ltp_selected=0, boundary_escape_events=0,
                last_boundary_escape_utc=None, coverage_gap_warning=None)
        if not auto.recorder_storage.allow("auto_depth"):
            auto._status_update(state="storage_paused_disk_reserve",
                                connected=False)
            stop.wait(45)
            continue
        try:
            auto._status_update(state="selecting_verified_ce_pe", connected=False)
            selected = _select(cfg, [c["identity"] for c in previous],
                               rotation_step=rotation_step)
            if not selected:
                auto._status_update(state="no_eligible_option_contracts",
                                    contracts=[], last_error=(
                                        "No complete real Dhan CE/PE strike pairs "
                                        "near BANKNIFTY ATM; retrying."))
                stop.wait(30)
                continue
            token, client = option_chain_live._credentials()
            url = market_depth._live_endpoint(20, client, token)
            inbox: Queue = Queue(maxsize=QUEUE_MAX)
            connected: set[int] = set()
            connected_lock = RLock()
            def read_slot(index, group, retire, cohort):
                _slot_reader(index, group, retire, cohort, url=url,
                    session_id=session_id, inbox=inbox, connected=connected,
                    connected_lock=connected_lock, sample_seconds=cfg["sample_seconds"],
                    research=research)
            pool = SocketPool(read_slot)
            pool.update(selected)
            selected = _publish_selection(session_id, pool)
            previous = selected
            started = time.monotonic()
            next_refresh = started + auto.CHAIN_REFRESH_SECONDS
            if not next_rotation_due:
                next_rotation_due = started + ROTATION_SECONDS
            last_seen = started
            try:
                while not stop.is_set() and auto._market_open():
                    if not auto.recorder_storage.allow("auto_depth"):
                        auto._status_update(state="storage_paused_disk_reserve")
                        break
                    if os.getenv("DHAN_ACCESS_TOKEN", "").strip() != token:
                        break  # Reconnect using explicitly renewed Dhan credentials.
                    tick = time.monotonic()
                    updated_cfg = auto._config()
                    if updated_cfg != cfg:
                        break  # Explicit settings change requires a new policy instance.
                    pool.advance()
                    if not pool.retiring and (tick >= next_refresh or tick >= next_rotation_due
                            or (selected and auto._now() >= _group_expiry_cutoff(selected))):
                        rotate = tick >= next_rotation_due
                        requested_step = rotation_step + int(rotate)
                        updated = _select(updated_cfg,
                                          tuple(c["identity"] for c in selected),
                                          rotation_step=requested_step,
                                          previous_contracts=selected,
                                          hold_if_safe=(not rotate and updated_cfg == cfg))
                        rotation_step = requested_step
                        if rotate:
                            next_rotation_due = time.monotonic() + ROTATION_SECONDS
                        with auto.LOCK:
                            observed_spot = auto.STATE.get("chain_spot")
                        if _escaped_previous_range(observed_spot, selected):
                            with auto.LOCK:
                                escaped = auto.STATE.get("boundary_escape_events", 0) + 1
                            auto._status_update(
                                boundary_escape_events=escaped,
                                last_boundary_escape_utc=auto._now().isoformat(),
                                coverage_gap_warning=(
                                    "Actual Dhan BANKNIFTY spot moved outside "
                                    "the preceding 20-level subscribed strike range. "
                                    "Recenter requested; missing historic books "
                                    "are not recoverable from REST chain quotes."))
                        changed_slots = pool.update(updated)
                        # Do not reuse receipt freshness from a retired
                        # subscription, even before the reader exits.
                        with auto.LOCK:
                            for row in selected:
                                if row["socket_index"] in changed_slots:
                                    ident = row["identity"]
                                    auto.STATE.get("observed_by_contract", {}).pop(ident, None)
                                    auto.STATE.get("observed_sides_by_contract", {}).pop(ident, None)
                        selected = _publish_selection(session_id, pool, changed=bool(changed_slots))
                        previous = selected
                        pool.advance()
                        next_refresh = time.monotonic() + auto.CHAIN_REFRESH_SECONDS
                    try:
                        book, candidate = inbox.get(timeout=1)
                    except Empty:
                        if time.monotonic() - last_seen > 35:
                            auto._status_update(state="connected_no_depth_packets",
                                last_error="No fresh paired Dhan 20-level packets "
                                           "in 35 seconds; inspect source access.")
                        continue
                    last_seen = time.monotonic()
                    feature = auto._features(book, candidate, cfg["lots"])
                    feature["requested_sample_seconds"] = candidate["requested_sample_seconds"]
                    feature["execution_fast_depth"] = bool(candidate.get("execution_fast_depth"))
                    feature["execution_fast_roles"] = list(candidate.get("execution_fast_roles", []))
                    feature["scalp_fast_depth"] = bool(candidate.get("scalp_fast_depth"))
                    if auto._store_book(session_id, book, feature):
                        daily_saved += 1
                        with auto.LOCK:
                            auto.STATE["snapshots_saved"] += 1
                            # Retiring workers may have queued an original book.
                            # Archive it, but never present it as current selection.
                            if candidate["identity"] not in {r["identity"] for r in selected}:
                                continue
                            auto.STATE["latest"][candidate["identity"]] = {
                                **feature,
                                "best_bid": book["bid"][0]["price"],
                                "best_ask": book["ask"][0]["price"],
                                "bid_levels": len(book["bid"]),
                                "ask_levels": len(book["ask"]),
                                "source": "original_dhan_twentydepth",
                            }
                            auto.STATE["state"] = "recording_original_depth"
                            if len(connected) == sum(bool(g) for g in pool.groups):
                                auto.STATE["last_error"] = None
            finally:
                pool.close()
                # Preserve an explicit accounting gap for any samples still
                # queued when a full policy/session shutdown interrupts the writer.
                # Ordinary rotations do not abandon the shared inbox.
                abandoned = inbox.qsize()
                if abandoned:
                    with auto.LOCK:
                        auto.STATE["dropped_depth_samples"] = (
                            auto.STATE.get("dropped_depth_samples", 0) + abandoned)
                    auto.recorder_storage.failure("auto_depth",
                        "depth_queue_abandoned_on_policy_stop", dropped=abandoned)
                auto._status_update(connected=False, sockets_connected=0,
                                    connected_socket_indices=[])
            failures = 0
        except Exception as exc:
            failures += 1
            auto._status_update(
                state="connection_or_source_error", connected=False,
                sockets_connected=0,
                last_error="Wide Dhan 20-level capture interrupted (" +
                           type(exc).__name__ + "); retrying safely.")
            stop.wait(min(auto.MAX_RECONNECT_DELAY_SECONDS,
                          3 * (2 ** min(failures, 4))))
