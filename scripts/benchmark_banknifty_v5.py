"""V5 phase 1: chronological nonlinear BANKNIFTY pattern discovery.

Read-only underlying sources, fixed candidate screen, two calibrated binary
heads and retrospective magnitude estimates. The already exposed V4 evaluation
dates are excluded from all V5 fitting/scoring. No live qualification.
"""
import argparse
from datetime import date, datetime
from importlib.util import find_spec
from pathlib import Path
import json
import uuid

import numpy as np
from sklearn.ensemble import HistGradientBoostingClassifier, HistGradientBoostingRegressor
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LogisticRegression, SGDClassifier
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler
from threadpoolctl import threadpool_limits

from scripts import benchmark_banknifty_feature_groups as fg
from scripts import benchmark_market_dynamics as d, market_direction_v4 as v4
from scripts import market_dynamics_history as hist
from workstation_api import service

VERSION = "banknifty_v5_nonlinear_screen_v1"
HORIZONS = (1, 5, 10, 15, 30, 60, 90, 120)
ALGORITHMS = ("linear", "histgb", "lightgbm", "catboost")
SEED = 42
MOVEMENT_GATE = .60
SIGN_GATE = .60
MIN_FIT_DAYS = 40
MIN_CAL_DAYS = 10
MIN_SCORE_DAYS = 15
CONTEXT_GROUPS = ("A", "B", "C", "E", "F")
PATTERN_NAMES = ("return_5m_bps", "return_15bar_bps", "range_5m_bps",
                 "range_15bar_bps", "compression_ratio", "directional_efficiency",
                 "last_body_bps", "upper_wick_bps", "lower_wick_bps",
                 "distance_from_prior_high_bps", "distance_from_prior_low_bps",
                 "bank_minus_index_5m_pct")


def development_scope(manifest):
    parts = manifest["dates"]
    flat = [day for part in parts for day in part]
    fg.split_scope(manifest, flat)
    if len(parts[1]) < MIN_SCORE_DAYS or len(parts[2]) < MIN_SCORE_DAYS:
        raise ValueError("Insufficient frozen chronological scope")
    return parts[0], parts[1], parts[2]


def pattern_features(data):
    """Use only completed candle windows and already timestamped bank context."""
    windows = data["blocks"]["A"][:, :fg.RAW_LOOKBACK * 4].reshape(-1, fg.RAW_LOOKBACK, 4)
    prices = 1. + windows.astype(float) / 100.
    o, h, l, c = prices.transpose(2, 0, 1)
    def ratio(a, b):
        return np.divide(a, b, out=np.full_like(a, np.nan), where=np.isfinite(b) & (b > 0))
    r5 = 10000 * (ratio(c[:, -1], c[:, -6]) - 1)
    r15 = 10000 * (ratio(c[:, -1], o[:, 0]) - 1)
    range5 = 10000 * (ratio(h[:, -5:].max(1), l[:, -5:].min(1)) - 1)
    range15 = 10000 * (ratio(h.max(1), l.min(1)) - 1)
    travel = np.abs(np.diff(c, axis=1)).sum(1)
    efficiency = ratio(np.abs(c[:, -1] - c[:, 0]), travel)
    body = 10000 * (ratio(c[:, -1], o[:, -1]) - 1)
    upper = 10000 * (ratio(h[:, -1], np.maximum(o[:, -1], c[:, -1])) - 1)
    lower = 10000 * (ratio(np.minimum(o[:, -1], c[:, -1]), l[:, -1]) - 1)
    high = 10000 * (ratio(c[:, -1], h[:, :-1].max(1)) - 1)
    low = 10000 * (ratio(c[:, -1], l[:, :-1].min(1)) - 1)
    bank = data["blocks"]["C"][:, data["names"]["C"].index("equal_weight_move_5m")]
    index = data["blocks"]["B"][:, data["names"]["B"].index("return_5m_pct")]
    x = np.column_stack((r5, r15, range5, range15, ratio(range5, range15),
                         efficiency, body, upper, lower, high, low, bank-index))
    return np.where(np.isfinite(x), x, np.nan).astype(np.float32)


def views(data):
    p = pattern_features(data)
    index = np.column_stack((data["blocks"]["A"], data["blocks"]["B"], p[:, :-1]))
    context = np.column_stack((index, data["blocks"]["C"], data["blocks"]["E"],
                               data["blocks"]["F"], p[:, -1]))
    return {"index": index, "context": context, "patterns": p}


def available_algorithms(requested):
    available, blocked = [], {}
    for name in requested:
        if name not in ALGORITHMS:
            raise ValueError("Unsupported algorithm: " + name)
        if name in ("lightgbm", "catboost") and find_spec(name) is None:
            blocked[name] = "optional dependency not installed; no automatic installation"
        else:
            available.append(name)
    if not available:
        raise ValueError("No requested learners are installed")
    return available, blocked


def candidates(algorithms):
    # Freeze candidates before observing any scoring outcomes.
    result = {"clock_prior": ("prior", "index")}
    for name in algorithms:
        result[name+"_context"] = (name, "context")
        if name in ("linear", "histgb"):
            result[name+"_index"] = (name, "index")
    return result


def estimator(name, threads):
    if name == "linear":
        return make_pipeline(SimpleImputer(strategy="median", add_indicator=True),
                             StandardScaler(),
                             SGDClassifier(loss="log_loss", alpha=.001, average=True,
                                           max_iter=25, tol=None, random_state=SEED))
    if name == "histgb":
        return HistGradientBoostingClassifier(max_iter=60, max_leaf_nodes=15,
                 min_samples_leaf=80, learning_rate=.06, l2_regularization=2.,
                 max_bins=63, early_stopping=False, random_state=SEED)
    if name == "lightgbm":
        from lightgbm import LGBMClassifier
        return LGBMClassifier(n_estimators=100, num_leaves=15, min_child_samples=80,
                 learning_rate=.05, reg_lambda=2., max_bin=63, n_jobs=threads,
                 random_state=SEED, verbosity=-1, deterministic=True, force_col_wise=True)
    if name == "catboost":
        from catboost import CatBoostClassifier
        return CatBoostClassifier(iterations=100, depth=5, learning_rate=.06,
                 l2_leaf_reg=5, thread_count=threads, random_seed=SEED,
                 verbose=False, allow_writing_files=False, task_type="CPU")
    raise ValueError(name)


def supported_columns(x, rows):
    keep = np.isfinite(x[rows]).mean(axis=0) >= .05
    if not keep.any():
        raise ValueError("No train-supported feature columns")
    return keep


def logit(p):
    p = np.clip(p, 1e-6, 1-1e-6)
    return np.log(p/(1-p)).reshape(-1, 1)


def require_binary(y, days, minimum, label):
    if len(np.unique(days)) < minimum or set(np.unique(y)) != {0, 1}:
        raise ValueError("Insufficient binary support: " + label)


def clock_prior(minutes, days, y, train, score):
    weights = d.m.day_weights(days[train])
    base = float(np.average(y[train], weights=weights))
    out = np.full(len(score), base)
    for bucket in np.unique(minutes[train]//30):
        m = minutes[train]//30 == bucket
        # Shrink sparse clock buckets toward the historical unconditional prior.
        out[minutes[score]//30 == bucket] = (
            np.dot(weights[m], y[train][m]) + 30*base)/(weights[m].sum()+30)
    return out


def predict_head(name, x, data, y, train, cal, score, threads):
    days, minutes = data["days"], data["minutes"]
    require_binary(y[train], days[train], MIN_FIT_DAYS, "fit")
    require_binary(y[cal], days[cal], MIN_CAL_DAYS, "calibration")
    if name == "prior":
        return clock_prior(minutes, days, y, train, score)
    keep = supported_columns(x, train)
    model = estimator(name, threads)
    kwargs = {"sgdclassifier__sample_weight" if name == "linear" else "sample_weight":
              d.m.day_weights(days[train])}
    with threadpool_limits(limits=threads):
        model.fit(x[train][:, keep], y[train], **kwargs)
        raw_cal = model.predict_proba(x[cal][:, keep])[:, 1]
        raw_score = model.predict_proba(x[score][:, keep])[:, 1]
        # Platt calibration exclusively on the earlier inner calibration block.
        calibration = LogisticRegression(C=1., random_state=SEED)
        calibration.fit(logit(raw_cal), y[cal], sample_weight=d.m.day_weights(days[cal]))
        p = calibration.predict_proba(logit(raw_score))[:, 1]
    if not np.isfinite(p).all():
        raise ValueError("Nonfinite calibrated predictions")
    return p


def compose(movement, sign):
    p = np.column_stack((movement*(1-sign), 1-movement, movement*sign))
    if not np.isfinite(p).all() or (p < 0).any() or not np.allclose(p.sum(1), 1):
        raise ValueError("Invalid joint probabilities")
    return p


def two_heads(name, x, data, y, train, cal, score, threads):
    material = y != 1
    movement = predict_head(name, x, data, material.astype(int),
                            train, cal, score, threads)
    sign = predict_head(name, x, data, (y == 2).astype(int),
                        train[material[train]], cal[material[cal]], score, threads)
    return movement, sign, compose(movement, sign)


def observed_rows(data, dates, k):
    return np.flatnonzero(np.isin(data["days"], dates) & data["observed_by_horizon"][:, k])


def gate_metrics(move, sign, y, days):
    call = (move >= MOVEMENT_GATE) & (np.maximum(sign, 1-sign) >= SIGN_GATE)
    predicted = np.where(sign >= .5, 2, 0)
    material = call & (y != 1)
    return {"calls": int(call.sum()), "call_days": len(np.unique(days[call])),
            "coverage": float(d.m._avg(call, days)),
            "mean_calls_per_observed_session": float(call.sum()/len(np.unique(days))),
            "all_call_directional_hit_rate": float(d.m._avg(predicted[call] == y[call], days[call])) if call.any() else None,
            "conditional_material_sign_accuracy": float(d.m._avg(predicted[material] == y[material], days[material])) if material.any() else None,
            "material_calls": int(material.sum()),
            "flat_calls": int((call & (y == 1)).sum())}


def base_rates(y, days, train):
    material = train[y[train] != 1]
    return (float(d.m._avg(y[train] != 1, days[train])),
            float(d.m._avg(y[material] == 2, days[material])))


def scores(move, sign, prob, y, days, ref, rates):
    material = y != 1
    result = fg.metrics(prob, y, days)
    result["movement_brier"] = float(d.m._avg((move-material)**2, days))
    result["movement_reliability"] = d.m.probability_metrics(move, material, days, rates[0])
    if material.any():
        actual = y[material] == 2
        result["conditional_sign_reliability"] = d.m.probability_metrics(
            sign[material], actual, days[material], rates[1])
        result["conditional_sign_minus_clock_prior"] = d.m.paired_day_interval(
            (sign[material]-actual)**2-(ref[1][material]-actual)**2, days[material])
    else:
        result["conditional_sign_reliability"] = None
        result["conditional_sign_minus_clock_prior"] = None
    result["three_class_minus_clock_prior"] = fg.paired(prob, ref[2], y, days)
    result["selective"] = gate_metrics(move, sign, y, days)
    return result


def regime_summary(patterns, data, y, train, score, pred, ref, rates):
    """Ex ante descriptive regime strata, not a fitted HMM or selection gate."""
    vol, efficiency = patterns[:, 3], patterns[:, 5]
    fit = vol[train][np.isfinite(vol[train])]
    if len(fit) < 20:
        return {"state": "insufficient_training_ranges"}
    low, high = np.quantile(fit, [.25, .75])
    strata = {"compressed_range": vol[score] <= low,
              "expanded_range": vol[score] >= high,
              "directional_path": efficiency[score] >= .60,
              "choppy_path": efficiency[score] <= .25}
    result = {}
    for name, mask in strata.items():
        if len(np.unique(data["days"][score][mask])) < MIN_SCORE_DAYS:
            result[name] = {"state": "insufficient_sessions", "rows": int(mask.sum())}
        else:
            result[name] = scores(*(p[mask] for p in pred), y[score][mask],
                                  data["days"][score][mask], tuple(p[mask] for p in ref), rates)
    return {"range_15bar_training_quartiles_bps": [float(low), float(high)],
            "overlapping_strata": True, "used_for_selection": False, "strata": result}


def evaluate_horizon(data, matrices, parts, k, algorithms, threads, progress=print):
    training, retrospective, excluded = parts
    if set(data["days"]) & set(excluded):
        raise ValueError("Previously exposed evaluation dates must not enter V5 data")
    y = data["classes_by_horizon"][:, k]
    configs = candidates(algorithms)
    records = {name: {"folds": []} for name in configs}
    for fold_id, split in enumerate(v4.folds(training), 1):
        train, cal, score = [observed_rows(data, s, k) for s in split]
        if len(np.unique(data["days"][score])) < MIN_SCORE_DAYS or set(y[score]) != {0,1,2}:
            raise ValueError("Insufficient historical fold score support")
        prior = two_heads("prior", matrices["index"], data, y, train, cal, score, threads)
        for name, (algorithm, view) in configs.items():
            progress(f"V5 horizon {data['horizons'][k]} fold {fold_id} {name}")
            pred = prior if algorithm == "prior" else two_heads(
                algorithm, matrices[view], data, y, train, cal, score, threads)
            records[name]["folds"].append(scores(*pred, y[score], data["days"][score], prior, base_rates(y, data["days"], train)))
    # Rank by conditional sign probability quality; joint Brier breaks ties.
    # These are development folds, not independent final evidence.
    def rank(name):
        rows = records[name]["folds"]
        return (float(np.mean([r["conditional_sign_brier"] for r in rows])),
                float(np.mean([r["three_class_brier"] for r in rows])))
    ranking = sorted(configs, key=rank)
    for name in configs:
        records[name]["mean_fold_conditional_sign_brier"], records[name]["mean_fold_three_class_brier"] = rank(name)
    winner = ranking[0]
    train, cal, score = [observed_rows(data, s, k) for s in (training[:-20], training[-20:], retrospective)]
    if len(np.unique(data["days"][score])) < MIN_SCORE_DAYS:
        raise ValueError("Insufficient retrospective score support")
    algorithm, view = configs[winner]
    prior = two_heads("prior", matrices["index"], data, y, train, cal, score, threads)
    pred = prior if algorithm == "prior" else two_heads(
        algorithm, matrices[view], data, y, train, cal, score, threads)
    progress(f"V5 horizon {data['horizons'][k]} retrospective {winner}")
    rates = base_rates(y, data["days"], train)
    return {"candidates": records, "development_ranking": ranking, "selected": winner,
            "retrospective_selected": scores(*pred, y[score], data["days"][score], prior, rates),
            "retrospective_clock_prior": scores(*prior, y[score], data["days"][score], prior, rates),
            "descriptive_regimes": regime_summary(matrices["patterns"], data, y, train, score, pred, prior, rates),
            "magnitude": magnitude(matrices[view], data, k, train, score, threads),
            "coverage": {label: {"scheduled": int((np.isin(data["days"], dates) & data["scheduled_by_horizon"][:, k]).sum()),
                                 "observed": len(observed_rows(data, dates, k))}
                         for label, dates in (("development", training), ("reused_validation", retrospective))}}


def magnitude(x, data, k, train, score, threads):
    """Separate conditional median forecasts; no execution or target leakage."""
    keep = supported_columns(x, train)
    target = data["targets"][:, k, :]
    columns = {"signed_return": target[:,0], "absolute_return": np.abs(target[:,0]),
               "upward_excursion": target[:,1], "downward_excursion": target[:,2]}
    days = data["days"]
    result = {}
    for label, actual in columns.items():
        model = HistGradientBoostingRegressor(loss="quantile", quantile=.5, max_iter=60,
                  max_leaf_nodes=15, min_samples_leaf=80, learning_rate=.06,
                  l2_regularization=2., max_bins=63, early_stopping=False, random_state=SEED)
        with threadpool_limits(limits=threads):
            model.fit(x[train][:,keep], actual[train], sample_weight=d.m.day_weights(days[train]))
            p = model.predict(x[score][:,keep])
        if label != "signed_return":
            p = np.maximum(p, 0)
        baseline = np.full(len(score), np.median(actual[train]))
        result[label] = {"mae_bps": float(d.m._avg(np.abs(actual[score]-p), days[score])),
                         "prior_median_mae_bps": float(d.m._avg(np.abs(actual[score]-baseline), days[score])),
                         "mae_minus_prior": d.m.paired_day_interval(
                             np.abs(actual[score]-p)-np.abs(actual[score]-baseline), days[score])}
    return result


def run(root, manifest_path, audit_path, horizons, requested, threads, progress=print):
    if not horizons or len(set(horizons)) != len(horizons) or any(h not in HORIZONS for h in horizons):
        raise ValueError("Unsupported horizon list")
    if not 1 <= threads <= 4:
        raise ValueError("Threads must be between 1 and 4")
    algorithms, blocked = available_algorithms(requested)
    service.DATA = root/"data"
    if not service.DATA.is_dir():
        raise ValueError("Shared data directory unavailable")
    manifest, manifest_hash = fg.read_json(manifest_path)
    audit, audit_hash = fg.read_json(audit_path)
    if "calendar" not in audit:
        raise ValueError("Expected underlying audit evidence")
    parts = development_scope(manifest)
    start = date.fromisoformat(manifest["from_inclusive"])
    stop = date.fromisoformat(parts[2][0])
    if not 120 <= (stop-start).days <= hist.MAX_HISTORY_DAYS or stop > datetime.now(d.h.IST).date():
        raise ValueError("Invalid completed development interval")
    progress("V5 excludes all previously evaluated dates starting " + str(stop))
    index, stocks, membership, _, peers, _, source = d.m.load_sources(
        start, stop, wings=None, index_only=False, progress=progress)
    if sorted(index) != parts[0]+parts[1]:
        raise ValueError("Current development dates differ from frozen V4 manifest")
    archive = hist.load_global(start, stop, sorted(index), progress)
    # Weight/futures groups remain blocked; no estimate is substituted.
    data = fg.assemble(index, stocks, membership, {}, {}, peers, archive, parts,
                       progress, horizons=horizons, stride=5)
    matrices = views(data)
    source["all_global"] = archive.evidence
    source["all_global"]["factor_receipt_hashes"] = sorted(archive.receipts)
    reports = {}
    for k, horizon in enumerate(horizons):
        try:
            reports[str(horizon)] = evaluate_horizon(data, matrices, parts, k, algorithms, threads, progress)
        except ValueError as exc:
            if not str(exc).startswith("Insufficient "):
                raise
            reports[str(horizon)] = {"state": "blocked_insufficient_support", "reason": str(exc)}
            progress(f"V5 horizon {horizon} blocked: {exc}")
    return {"version": VERSION, "state": ("retrospective_development_screen_completed" if all("selected" in r for r in reports.values()) else "retrospective_development_screen_partial"),
            "manifest_sha256": manifest_hash, "underlying_audit_sha256": audit_hash,
            "from_inclusive": str(start), "to_exclusive": str(stop),
            "development_dates": parts[0], "reused_validation_dates": parts[1],
            "excluded_previously_evaluated_dates": parts[2],
            "horizons_minutes": list(horizons), "decision_stride_minutes": 5,
            "entry_delay_minutes": d.DELAY, "deadband_bps": d.DEADBAND_BPS,
            "candidate_selection": "mean conditional sign Brier across three inner historical scoring blocks; joint Brier tie-break",
            "context_groups": list(CONTEXT_GROUPS), "pattern_features": list(PATTERN_NAMES),
            "blocked_algorithms": blocked, "blocked_sources": ["dated verified/estimated weights", "historical futures roll"],
            "fixed_gates": {"movement": MOVEMENT_GATE, "conditional_sign": SIGN_GATE},
            "source_evidence": source, "group_columns": data["names"], "results": reports,
            "limitations": ["Previously studied historical development and validation, not independent prospective data.",
                            "Five-minute decision stride and delayed open-to-open labels; no executable option prices.",
                            "Handcrafted causal pattern descriptors, not a fitted latent-regime or first-passage timing model.",
                            "Return and excursion medians in bps, not a joint OHLC distribution.",
                            "No fitted model artifact or prospective prediction recorder in phase 1.",
                            "No tuning on the excluded evaluation period, no trading qualification."],
            "provider_requests": 0, "trade_qualified": False, "broker_orders_enabled": False}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--shared-root", type=Path, default=service.ROOT)
    p.add_argument("--v4-manifest", type=Path, required=True)
    p.add_argument("--underlying-report", type=Path, required=True)
    p.add_argument("--horizons", default="5,15,30", help="Comma-separated subset of 1,5,10,15,30,60,90,120")
    p.add_argument("--algorithms", default=",".join(ALGORITHMS))
    p.add_argument("--threads", type=int, default=2)
    a = p.parse_args()
    root = a.shared_root.resolve()
    horizons = tuple(int(x) for x in a.horizons.split(","))
    report = run(root, a.v4_manifest, a.underlying_report, horizons,
                 tuple(a.algorithms.split(",")), a.threads, lambda s: print(s, flush=True))
    out = root/"results"/("banknifty_v5_"+uuid.uuid4().hex+".json")
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("x", encoding="utf-8") as f:
        json.dump(report, f, indent=2, allow_nan=False)
    summary = {h: ({"selected": r["selected"], "ranking": r["development_ranking"],
                    "retrospective": r["retrospective_selected"], "magnitude": r["magnitude"]}
                   if "selected" in r else r) for h, r in report["results"].items()}
    print("V5 RESULTS "+json.dumps(summary, indent=2, allow_nan=False), flush=True)
    print("REPORT "+str(out), flush=True)


if __name__ == "__main__":
    main()
