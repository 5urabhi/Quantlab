"""Source-safe, read-only plans for the unified Market Data Workspace.

A GET only inspects the existing local catalog and source receipts. No broker
or public-source download happens until an explicit approved POST. The legacy
Dhan batch engine remains the one and only original-candle writer.
"""
from __future__ import annotations

from datetime import date, timedelta
from hashlib import sha256
import json
import math
import os
import re

from .india_market_clock import india_today
from . import dhan_auth, dhan_workspace, model_data_manager, model_registry, pit_index, service

SELECTIONS = frozenset({"nifty50_pit", "banknifty_pit", "watchlist", "all_nse", "all_bse"})
INTERVALS = frozenset({None, 1, 5, 15, 25, 60})
SYMBOL = re.compile(r"^[A-Z0-9][A-Z0-9._-]{0,29}$")
MAX_STOCKS = 6000
LARGE_HISTORY_BYTES = 1024 * 1024 * 1024
MAX_HISTORY_BYTES = 40 * LARGE_HISTORY_BYTES


def _model_followup(model_id: str, count: int, interval: int | None) -> dict:
    """Model run is offered only when exact, selected stock inputs can be verified.

    Single-series and TRI models require explicit ticker/benchmark selection
    after the dataset exists; never choose a stock or convert spot into TRI.
    """
    if not model_id:
        return {"eligible": False, "params": {}, "note": "No model selected."}
    spec = model_registry.CATALOG[model_id]
    if spec["mode"] != "historical":
        return {"eligible": False, "params": {}, "note":
                "This model uses another input type; use Model Laboratory."}
    if model_id in {"gbm_fit", "ou_fit", "merton_fit", "heston_proxy"}:
        return {"eligible": False, "params": {}, "note":
                "Select an exact stock (or original TRI, if applicable) in Model Laboratory after download."}
    if interval is not None:
        return {"eligible": False, "params": {}, "note":
                "This research model requires daily observed inputs; intraday bars are aggregated but must be reviewed."}
    names = {p["key"] for p in spec["parameters"]}
    params = {}
    if "assets" in names:
        if count < 2:
            return {"eligible": False, "params": {}, "note":
                    "This model needs at least two distinct mapped stocks; one cannot be silently substituted."}
        params["assets"] = min(8, count)
    return {"eligible": count > 0, "params": params,
            "note": "Run only after the saved dataset has enough actual aligned returns; "
                    "the preferred +20% sample is not inferred from calendar dates."}


def _size_estimate(start: date, stop: date, instruments: int,
                   interval: int | None) -> dict:
    """Conservative rough budgeting, NOT a provider quote or measured disk."""
    days = max(0, (stop - start).days)
    whole_weeks, trailing_days = divmod(days, 7)
    # Every complete calendar week has five potential market weekdays.
    # A partial week can have at most min(5, remainder) trading weekdays.
    # Unlike ceil(days*5/7), this cannot undercount a Mon-Thu window.
    weekdays = 5 * whole_weeks + min(5, trailing_days)
    per_day = 1 if interval is None else math.ceil(375 / interval)
    rows = int(instruments * weekdays * per_day)
    bytes_ = rows * (160 if interval is not None else 128)
    return {"rows_upper_estimate": rows, "bytes_upper_estimate": bytes_,
            "large": bytes_ >= LARGE_HISTORY_BYTES,
            "over_limit": bytes_ > MAX_HISTORY_BYTES,
            "note": "Uncached upper-bound approximation across all matched securities, "
                    "without subtracting holidays or verified local windows. "
                    "Actual disk size, request limits and provider availability differ."}



def _names(tickers: list[str] | None) -> list[str]:
    if tickers is None:
        tickers = []
    if not isinstance(tickers, list) or len(tickers) > MAX_STOCKS:
        raise ValueError("Choose at most 6000 stock symbols.")
    names = list(dict.fromkeys(str(t).strip().upper() for t in tickers))
    if any(not SYMBOL.fullmatch(name) for name in names):
        raise ValueError("Enter exact exchange trading symbols, separated by commas or lines.")
    return names


def _dates(start: str, stop: str, interval: int | None) -> tuple[date, date]:
    try:
        first, last = date.fromisoformat(start), date.fromisoformat(stop)
    except (TypeError, ValueError) as exc:
        raise ValueError("Choose valid start and end dates.") from exc
    if first >= last or last > india_today() + timedelta(days=1):
        raise ValueError("The end date must follow the start and cannot be in the future.")
    if (last - first).days > 365 * 30:
        raise ValueError("Select at most 30 calendar years of history.")
    if interval not in INTERVALS:
        raise ValueError("Select daily or a supported Dhan candle interval.")
    if interval is not None and first < india_today() - timedelta(days=365 * 5 + 2):
        raise ValueError("Dhan intraday history supports only the latest five years.")
    return first, last


def _model_requirements(model_id: str) -> dict | None:
    if not model_id:
        return None
    spec = model_registry.CATALOG.get(model_id)
    if spec is None:
        raise ValueError("Choose a registered mathematical model.")
    if spec["mode"] != "historical":
        return {"model_id": model_id, "title": spec["title"], "mode": spec["mode"],
                "note": "This model does not require historical equity candles. "
                        "Use Model Laboratory for its actual input type."}
    req = model_data_manager.requirement(model_id)
    return {"model_id": model_id, "title": spec["title"],
            "mode": spec["mode"], "minimum": req["min_returns"],
            "preferred": req["target_returns"],
            "buffer": req["buffer_fraction"],
            "note": "The +20% target is an observed-return target, not a calendar-day "
                    "guarantee. Exact model readiness is checked after preparation."}


def plan(selection: str, from_date: str, to_date: str,
         interval: int | None = None, tickers: list[str] | None = None,
         model_id: str = "") -> dict:
    if selection not in SELECTIONS:
        raise ValueError("Choose NIFTY 50, BANK NIFTY, named stocks, or an advanced exchange universe.")
    first, last = _dates(from_date, to_date, interval)
    names = _names(tickers)
    if selection != "watchlist" and names:
        raise ValueError("Stock symbols are only applicable to a custom stock list.")
    requirements = _model_requirements(model_id)
    actions: list[dict] = []
    warnings: list[str] = []
    blockers: list[str] = []
    resolved = 0
    unresolved: list[dict] = []
    membership: dict = {"state": "not_required"}
    token_present = bool(os.getenv("DHAN_ACCESS_TOKEN", "").strip())
    master = service.DATA / "dhan" / "instrument_master.csv"
    master_ready = master.is_file() and not master.is_symlink()
    source_stamp = (
        str(master.stat().st_mtime_ns) + ":" + str(master.stat().st_size)
        if master_ready else "missing"
    )
    if not token_present:
        blockers.append("Connect Dhan historical Data API before downloading.")
        actions.append({"kind": "connect_dhan", "label": "Connect Dhan"})
    if not master_ready:
        blockers.append("The local stock catalog is not available.")
        actions.append({"kind": "refresh_catalog", "label": "Get instrument catalog"})
    historical = selection in pit_index.MODES
    try:
        current_membership = pit_index.status() if historical else {}
    except (ValueError, OSError, KeyError, json.JSONDecodeError):
        current_membership = {"available": False}
    membership_revision = str(current_membership.get("source_commit", "missing"))
    if historical:
        covered = str(current_membership.get("covered_through") or "")
        earliest = str(current_membership.get("first_date") or "")
        window_covered = bool(current_membership.get("available") and covered and
                              (last <= date.fromisoformat(covered) + timedelta(days=1)) and
                              earliest and first >= date.fromisoformat(earliest))
        membership = {"state": "ready" if window_covered else "needs_source",
                      "covered_through": covered or None, "earliest": earliest or None}
        if not window_covered:
            blockers.append("Historical index membership does not cover the requested dates.")
            actions.append({"kind": "sync_membership", "label": "Update historical index membership"})
        if window_covered and master_ready:
            try:
                index = pit_index.query(selection, from_date, to_date, dhan_workspace.catalog())
                resolved = int(index["resolved_count"])
                unresolved = [
                    {"symbol": item["symbol"], "reason": item["reason"]}
                    for item in index["unresolved"]
                ]
                membership["union_count"] = int(index["union_count"])
                membership["changes"] = int(index["change_count"])
            except (OSError, ValueError, KeyError) as exc:
                blockers.append("Historical constituents could not be matched safely: " + str(exc)[:150])
                actions.append({"kind": "review_mapping", "label": "Review instrument mappings"})
    elif master_ready:
        try:
            instruments = dhan_workspace._choose(
                selection, [], names if selection == "watchlist" else [])
            resolved = len(instruments)
        except (OSError, ValueError, KeyError) as exc:
            blockers.append("Instrument selection needs attention: " + str(exc)[:180])
            actions.append({"kind": "review_tickers", "label": "Review stock symbols"})
    if selection == "watchlist" and not names:
        blockers.append("Add at least one stock before continuing.")
    if resolved == 0 and not blockers:
        blockers.append("No instruments resolved; no download can be started.")
    if len(unresolved) > 0:
        warnings.append(
            str(len(unresolved)) + " historical members have no exact current Dhan Security ID. "
            "You can review gaps or explicitly approve an incomplete dataset.")
    if resolved > 100:
        warnings.append("Large download: " + str(resolved) +
                        " instruments require an additional scope confirmation.")
    if requirements and requirements["mode"] != "historical":
        warnings.append(requirements["note"])
    if requirements and requirements["mode"] == "historical":
        # Conservative calendar estimate, NOT NSE-trading-day validation.
        recommended_days = math.ceil((requirements["preferred"] + 1) * 7 / 5 * 1.25) + 18
        recommended = last - timedelta(days=recommended_days)
        requirements["suggested_from"] = recommended.isoformat()
        if first > recommended:
            warnings.append("Your dates may provide fewer than the model's preferred " +
                            str(requirements["preferred"]) + " observed returns (+20%).")
    followup = _model_followup(model_id, resolved, interval)
    capacity = _size_estimate(first, last, resolved, interval)
    if capacity["large"]:
        warnings.append("Large historical request: approximately " +
                        str(round(capacity["bytes_upper_estimate"] / 2**30, 1)) +
                        " GiB before cache reuse. Review disk capacity before approving.")
    if capacity["over_limit"]:
        blockers.append("Estimated source size exceeds the bounded 40 GiB per-job "
                        "safety limit. Shorten the dates or download fewer instruments.")
    # This intentionally does not claim a precise number of uncached vendor requests.
    # Actual Dhan checkpoint manifests decide which exact ranges are fetched.
    estimate = resolved * math.ceil((last - first).days / (365 if interval is None else 90))
    locked = {
        "selection": selection, "from_date": from_date, "to_date": to_date,
        "interval": interval, "tickers": names, "model_id": model_id,
        "master_stamp": source_stamp, "membership_revision": membership_revision,
        "resolved": resolved, "unresolved": unresolved,
        "model_followup": followup, "capacity": capacity,
        "day": india_today().isoformat(),
    }
    receipt = sha256(json.dumps(locked, sort_keys=True, separators=(",", ":"),
                               ensure_ascii=False).encode("utf-8")).hexdigest()
    return {"selection": selection, "from_date": from_date, "to_date": to_date,
            "interval": interval, "tickers": names, "model_id": model_id,
            "model_requirements": requirements, "membership": membership,
            "instrument_count": resolved, "unresolved": unresolved[:100],
            "unresolved_count": len(unresolved),
            "warnings": warnings, "blockers": blockers, "next_actions": actions,
            "can_start": not blockers, "preview_token": receipt,
            "estimated_request_upper_bound": estimate,
            "model_followup": followup, "capacity": capacity,
            "estimate_note": "Conservative total request upper bound before cache reuse; "
                             "not a vendor quote. Existing verified candles are reused.",
            "dhan": {"token_present": token_present,
                     "catalog_available": master_ready,
                     "credential_verified": False,
                     "note": "Token presence does not prove access. Live Data API preflight "
                             "is required before starting."},
            "provider_policy": "Dhan primary. Zerodha fallback is currently eligible only "
                               "for explicitly approved, source-matched model-data "
                               "extensions, not general universe downloads.",
            "read_only": True}


def approve(expected_token: str, selection: str, from_date: str, to_date: str,
            interval: int | None, tickers: list[str] | None,
            model_id: str, *, allow_incomplete: bool, confirm_bulk: bool,
            confirm_large_history: bool = False,
            run_model_after_prepare: bool = False) -> dict:
    current = plan(selection, from_date, to_date, interval, tickers, model_id)
    if not isinstance(expected_token, str) or expected_token != current["preview_token"]:
        raise ValueError("The source plan changed. Review it again before downloading.")
    if not current["can_start"]:
        raise ValueError("Resolve the listed source requirements before downloading.")
    if current["unresolved_count"] and not allow_incomplete:
        raise ValueError("Confirm that historical instrument gaps make this dataset incomplete.")
    if current["instrument_count"] > 100 and not confirm_bulk:
        raise ValueError("Confirm the scope of this large download.")
    if current["capacity"]["large"] and not confirm_large_history:
        raise ValueError("Confirm the estimated large historical storage requirement.")
    if run_model_after_prepare and not current["model_followup"]["eligible"]:
        raise ValueError(current["model_followup"]["note"])
    return current



def store_verified_dhan_access_token(token: str, *, confirm_local_storage: bool,
                                     client_id: str = "") -> dict:
    # Manual replacement and automatic rotation must never race on .env.
    from . import dhan_session_maintenance
    with dhan_session_maintenance.credential_lock():
        result = _store_verified_dhan_access_token(
            token, confirm_local_storage=confirm_local_storage, client_id=client_id)
    dhan_session_maintenance.wake()
    return result


def _store_verified_dhan_access_token(token: str, *, confirm_local_storage: bool,
                                      client_id: str = "") -> dict:
    """Persist *verified* read-only Dhan access into ignored local .env only.

    The UI's one-time password field never persists in browser state or reports.
    Keep existing .env settings and refuse symlinks, newline injection, unknown
    credentials, or a network-uncertain profile response. Exact token values
    are never returned or sent to application logs.
    """
    if not confirm_local_storage:
        raise ValueError("Confirm local-only credential storage before connecting Dhan.")
    if not isinstance(token, str) or not 16 <= len(token) <= 8192 or (
        token != token.strip() or
        any(ord(ch) < 33 or ord(ch) > 126 for ch in token)
    ):
        raise ValueError("Enter the exact, nonempty one-line Dhan access token.")
    if client_id and (not client_id.isdigit() or not 4<=len(client_id)<=20):
        raise ValueError("Use your exact numeric Dhan client ID.")
    checked = dhan_auth.check_profile(
        token_override=token, **({"client_id_override":client_id} if client_id else {}))
    if not checked.get("ok"):
        raise ValueError(str(checked.get("message") or
                             "Dhan credentials could not be verified."))
    target = service.ROOT / ".env"
    if target.is_symlink() or target.parent.is_symlink():
        raise ValueError("Local .env path is a symbolic link; refusing credential storage.")
    if not target.parent.is_dir():
        raise ValueError("QuantLab project root is unavailable.")
    if target.exists() and not target.is_file():
        raise ValueError("Local .env is not a regular file.")
    if not target.exists():
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        handle = os.open(target, flags, 0o600)
        os.close(handle)
    # set_key quotes values and preserves other local keys. Dhan credentials
    # never go into user-facing JSON receipts or tracked repository content.
    from dotenv import set_key
    os.chmod(target, 0o600)
    try:
        set_key(str(target), "DHAN_ACCESS_TOKEN", token, quote_mode="always")
        if client_id:
            set_key(str(target), "DHAN_CLIENT_ID", client_id, quote_mode="always")
        os.chmod(target, 0o600)
    except (OSError, ValueError) as exc:
        raise ValueError("Could not save Dhan access to the private local configuration.") from None
    os.environ["DHAN_ACCESS_TOKEN"] = token
    if client_id:
        os.environ["DHAN_CLIENT_ID"] = client_id
    return {"connected": True, "data_plan_active": True,
            "message": "Dhan Data API verified and saved in the ignored local .env.",
            "token_present": True, "client_id_configured":bool(os.getenv("DHAN_CLIENT_ID","").strip())}
