"""V3 preregistered, file-only research. No production DB or strategy wiring.

python -m backend.app.quant.research_selection_v3 {dev|final|export} --out DIR
Specification: docs/quant-selection-v3-plan.md (2026-12-06).
"""
from __future__ import annotations

import argparse
import gzip
from collections import Counter
from contextlib import contextmanager
import hashlib
import importlib.metadata
import json
import math
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from backend.app.quant import research_features as rf, research_models as rm
from backend.app.quant import research_panel as rp, research_selection as rs, tree_model
from backend.app.quant.research_panel import Panel

SPEC_DATE = "2026-12-06"
DEV_END = "20181231"
TOP_N = 30
HOLD_BAND = 60
MAX_PER_INDUSTRY = 4
BOOTSTRAP_SEED = 20261206
BOOTSTRAP_REPS = 5000
BLOCK_DAYS = 60
CANDIDATES = tuple(f"G{i}" for i in range(5)) + tuple(f"M{i}" for i in range(5)) + ("F0", "F1")
COMPLEXITY = CANDIDATES[1:10]
BASE_NAMES = tuple(rm.RANK_MODEL_FEATURES)
NEW_NAMES = ("on_id_div_20", "idio_rv_60", "vol_decay_5_20")
BOOST_ROUNDS = 200
LGB_PARAMS = {**rm._LGB_COMMON, "deterministic": True, "force_col_wise": True,
              "boosting_type": "gbdt", "zero_as_missing": False, "linear_tree": False}
BASE_COSTS = rs.Costs(.0008, .0013)
SUBPERIODS = (("20190101", "20211231"), ("20220101", "20241231"), ("20250101", "20261231"))


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value):
    return hashlib.sha256(_json(value).encode("utf-8")).hexdigest()


def spec_hash():
    root = Path(__file__).resolve().parents[3]
    names = ("research_selection_v3.py", "research_panel.py", "research_features.py", "research_models.py", "research_data.py",
             "research_selection.py", "tree_model.py")
    files = {name: hashlib.sha256(Path(__file__).with_name(name).read_bytes()).hexdigest() for name in names}
    plan = (root/"docs/quant-selection-v3-plan.md").read_text(encoding="utf-8").split("## 5.")[0]
    return digest({"plan": plan, "code": files, "parameters": LGB_PARAMS, "rounds": BOOST_ROUNDS,
                   "bootstrap": [BOOTSTRAP_SEED, BOOTSTRAP_REPS, BLOCK_DAYS], "candidates": CANDIDATES})


def dependencies():
    return {name: importlib.metadata.version(name) for name in ("numpy", "pandas", "lightgbm")}


def prepare_panel_cache(out: Path, *, end: str | None):
    """Invalidate count-only legacy caches on same-name content edits, cutoff first.

    No mutation of raw research data. Only the derived cache manifest is removed;
    Panel rebuilds all matrices if its manifest is absent. Feature caches are unused.
    """
    cache = out/"_cache"
    if end:
        cache /= f"panel_until_{end}"
    cache.mkdir(parents=True, exist_ok=True)
    hashed = hashlib.sha256()
    for dataset in rp.FIELDS:
        for path in sorted((out/dataset).glob("*.tsv.gz")):
            if end and path.name[:8] > end:
                continue
            hashed.update(f"{dataset}/{path.name}".encode())
            with path.open("rb") as fh:
                for chunk in iter(lambda: fh.read(1024*1024), b""):
                    hashed.update(chunk)
    signature = hashed.hexdigest()
    stamp = cache/"v3_content.sha256"
    if not stamp.exists() or stamp.read_text() != signature:
        (cache/"manifest.json").unlink(missing_ok=True)
        stamp.write_text(signature)


load_industry_matrix = rp.industry_pit_matrix


def feature_names(candidate: str) -> list[str]:
    if candidate not in CANDIDATES or candidate.startswith("F"):
        raise ValueError("candidate is not a V3 tree model")
    names = list(BASE_NAMES)
    if candidate in {"M1", "M2", "M3", "M4"}:
        names[names.index("ret_20")] = "size_resid_ret20"
    if candidate in {"M2", "M3", "M4"}:
        names.extend(NEW_NAMES)
    return names


def preprocess_schema(names):
    return {"version": "rank_model_v3.1", "names": list(names),
            "continuous": "full_cross_section_average_rank_pct_float32",
            "missing": "NaN", "zero_as_missing": False,
            "size_residual": "base_pool_PIT_industry_demean_then_size_OLS",
            "market": "base_pool_daily_equal_weight_ex_self",
            "volume": "raw_positive_vol_full_5_and_20",
            "basic_history": "decision_day_only", "tie_break": "ts_code_ascending"}


def _rank(values):
    return pd.DataFrame(values).rank(axis=1, method="average", pct=True).to_numpy(dtype=np.float32)


def _as_numpy_model(doc):
    kinds = {"feature": np.int32, "threshold": np.float64, "default_left": bool, "nan_is_zero": bool,
             "left": np.int32, "right": np.int32, "value": np.float64}
    return {**doc, "trees": [{k: np.asarray(v, dtype=kinds[k]) for k, v in tree.items()} for tree in doc["trees"]]}


def predict_v3_ranks(panel: Panel, model_doc: dict, *, industries: np.ndarray | None = None,
                     rows: np.ndarray | None = None, members: np.ndarray | None = None) -> np.ndarray:
    """Pure NumPy/Pandas inference; returns panel-shaped daily score percentiles.

    Industry matrix is required for size-neutral models. No V1 fallback, DB or LGB.
    A live panel may leave every historical daily_basic row missing except today.
    """
    names = model_doc["names"]
    if model_doc.get("preprocess_schema") != preprocess_schema(names):
        raise ValueError("unsupported V3 preprocess_schema")
    if "size_resid_ret20" in names and industries is None:
        raise ValueError("V3 size residual requires decision-day industry classification")
    rows = np.array([len(panel.dates)-1]) if rows is None else np.asarray(rows)
    features = rf.compute_v3_features(panel, industries=industries)
    x = np.stack([_rank(features[name][rows]) for name in names], axis=2)
    valid = panel.universe[rows] if members is None else members[rows]
    raw = np.full(valid.shape, np.nan)
    if valid.any():
        raw[valid] = tree_model.predict(_as_numpy_model(model_doc), x[valid])
    result = np.full((len(panel.dates), len(panel.codes)), np.nan, dtype=np.float32)
    result[rows] = _rank(raw)
    return result


def fit_model(x, y, candidate, *, weights=None, groups=None):
    import lightgbm as lgb
    objective = "lambdarank" if candidate == "M4" else "regression"
    params = {**LGB_PARAMS, "objective": objective}
    if objective == "lambdarank":
        if groups is None or int(np.sum(groups)) != len(y):
            raise ValueError("LambdaRank groups must exactly partition day-sorted samples")
        y = np.minimum(9, np.floor(np.asarray(y)*10)).astype(np.int32)
        params.update(label_gain=list(range(10)), lambdarank_truncation_level=40, metric="ndcg", ndcg_eval_at=[30])
    dataset = lgb.Dataset(x, label=y, weight=weights, group=groups if objective == "lambdarank" else None)
    return lgb.train(params, dataset, num_boost_round=BOOST_ROUNDS)


def verified_model_document(booster, x, names, candidate, *, trained_until, groups=None):
    dump = booster.dump_model()
    if dump.get("num_tree_per_iteration", 1) != 1 or dump.get("average_output", False):
        raise ValueError("unsupported multi-output or averaged tree model")
    doc = {"names": list(names), "preprocess_schema": preprocess_schema(names), "candidate": candidate,
           "objective": "lambdarank" if candidate == "M4" else "regression", "trained_until": trained_until,
           "trees": [tree_model.flatten_tree(tree["tree_structure"]) for tree in dump["tree_info"]]}
    native = _as_numpy_model(doc)
    max_error = 0.0
    predicted, expected = [], []
    for start in range(0, len(x), 100_000):
        chunk = x[start:start+100_000]
        a = booster.predict(chunk, raw_score=True, num_threads=4)
        b = tree_model.predict(native, chunk)
        max_error = max(max_error, float(np.max(np.abs(a-b), initial=0)))
        predicted.append(b)
        expected.append(a)
    a, b = np.concatenate(expected), np.concatenate(predicted)
    if not np.isfinite(a).all() or not np.isfinite(b).all() or max_error >= 1e-5:
        raise ValueError(f"tree export error {max_error} >= 1e-5")
    groups = [len(x)] if groups is None else groups
    if sum(groups) != len(x):
        raise ValueError("verification group lengths do not match samples")
    begin = 0
    for length in groups:
        stop = begin+int(length)
        left, right = np.argsort(-a[begin:stop], kind="stable"), np.argsort(-b[begin:stop], kind="stable")
        if not np.array_equal(left[:60], right[:60]):
            raise ValueError("export changed Top-30 or hold-band order")
        begin = stop
    doc["verification"] = {"samples": len(x), "max_abs_error": max_error, "top30_equal": True, "top60_equal": True}
    return doc


def _training_arrays(ranked, label, members, rows, candidate, last_train):
    # Preserve V1's target_rank-before-universe-mask contract for every tree.
    y = _rank(label[rows])
    valid = members[rows] & np.isfinite(y)
    counts = valid.sum(axis=1)
    x = np.stack([ranked[name][rows] for name in feature_names(candidate)], axis=2)[valid]
    weights = None
    if candidate.startswith("M"):
        day_weight = np.divide(1., counts, out=np.zeros(len(counts)), where=counts > 0)
        if candidate == "M3":
            day_weight *= np.exp(-np.log(2)*(last_train-rows)/488)
        weights = np.broadcast_to(day_weight[:, None], valid.shape)[valid].copy()
    return x, y[valid], weights, counts[counts > 0]


def model_scores(panel, ranked, label, members, candidate, *, first_year, end):
    scores = np.full(members.shape, np.nan, dtype=np.float64)
    folds = []
    for split in rm.walk_forward(panel.dates, first_year=first_year, end=end, gap=11):
        rows = split.train[::rm.TRAIN_STEP]
        x, y, weights, groups = _training_arrays(ranked, label, members, rows, candidate, split.train[-1])
        if not len(y):
            continue
        model = fit_model(x, y, candidate, weights=weights, groups=groups)
        # Fixed deterministic smoke check per fold; export checks ALL samples.
        # Re-evaluating millions of rows through 200 Python trees at each fold
        # would dominate the bounded development runtime without changing fits.
        probe_count = min(len(x), 2048)
        probe = np.linspace(0, len(x)-1, probe_count, dtype=int)
        training_check = verified_model_document(model, x[probe], feature_names(candidate), candidate,
                                                 trained_until=panel.dates[split.train[-1]])["verification"]
        test = split.test
        test_mask = members[test]
        tx = np.stack([ranked[name][test] for name in feature_names(candidate)], axis=2)[test_mask]
        if len(tx):
            first_day_count = next(int(n) for n in test_mask.sum(axis=1) if n)
            verification = verified_model_document(model, tx[:first_day_count], feature_names(candidate), candidate,
                                                    trained_until=panel.dates[split.train[-1]],
                                                    groups=[first_day_count])["verification"]
            predicted = np.full(test_mask.shape, np.nan, dtype=np.float64)
            predicted[test_mask] = model.predict(tx, raw_score=True, num_threads=4)
            scores[test] = predicted
        else:
            verification = {"samples": 0, "max_abs_error": 0, "top30_equal": True}
        folds.append({"year": split.year, "last_training_decision": panel.dates[rows[-1]],
                      "last_label_exit": panel.dates[rows[-1]+10], "first_test": panel.dates[test[0]],
                      "gap": 11, "samples": len(y), "training_verification": training_check,
                      "oof_verification": verification})
    return scores, folds


def execution_mask(panel):
    good = (panel.field("daily", "vol") > 0) & (panel.field("daily", "amount") > 0) & ~panel.one_price
    for name in ("open", "high", "low", "close"):
        price = panel.field("daily", name)
        good &= np.isfinite(price) & (price > 0)
    return good


def simulate(panel, scores, *, industries, start, end, offset=0, hold_days=10,
             max_per_industry=4, costs=BASE_COSTS, orders=None, execution=None, adv=None, trace=True):
    """Conservative T+1 open fills; stuck inventory consumes seats and industry cap."""
    dates = np.array(panel.dates)
    rows = np.flatnonzero((dates >= start) & (dates <= end))
    execution = execution_mask(panel) if execution is None else execution
    orders = np.argsort(-np.where(np.isfinite(scores), scores, -np.inf), axis=1, kind="stable") if orders is None else orders
    prices, close = panel.adjusted("open"), panel.adj_close_filled
    mv = panel.field("daily_basic", "circ_mv")
    adv = pd.DataFrame(panel.field("daily", "amount")).rolling(20, min_periods=10).mean().to_numpy() if adv is None else adv
    shares, cash, sold = {}, 1.0, 0.0
    nav = np.ones(len(rows))
    holdings = []
    held_indices = np.full((len(rows), TOP_N), -1, dtype=np.int32) if trace else None
    pending = None
    for k, day in enumerate(rows):
        if pending is not None:
            score, industry = scores[pending], industries[pending]
            order = orders[pending, :np.isfinite(score).sum()]
            ranks = np.full(len(panel.codes), len(panel.codes)+HOLD_BAND, dtype=np.int32)
            ranks[order] = np.arange(len(order))
            stuck = {j for j in shares if not execution[day, j]}
            counts = Counter(int(industry[j]) for j in stuck)
            for j in sorted(set(shares)-stuck, key=lambda j: (ranks[j], j)):
                group = int(industry[j])
                if ranks[j] < HOLD_BAND and (not max_per_industry or counts[group] < max_per_industry):
                    counts[group] += 1
                else:
                    proceeds = shares.pop(j)*prices[day, j]
                    cash += proceeds*(1-costs.sell)
                    sold += proceeds
            slots = max(0, TOP_N-len(shares))
            equity = cash + sum(q*(prices[day, j] if np.isfinite(prices[day, j]) else close[day-1, j]) for j, q in shares.items())
            budget = cash/slots if slots else 0
            if hold_days == 20:
                budget = min(budget, equity/TOP_N)
            for j in order:
                j, group = int(j), int(industry[j])
                if not slots or budget <= 0:
                    break
                if j in shares or (max_per_industry and counts[group] >= max_per_industry):
                    continue
                # Each intended new seat is fixed by T's ranking. Failure to
                # fill must leave cash, not select a lower name using T+1 OHLC.
                slots -= 1
                counts[group] += 1
                if execution[day, j]:
                    shares[j] = budget/(prices[day, j]*(1+costs.buy))
                    cash = max(0.0, cash-budget)
        js = list(shares)
        quantities = np.fromiter(shares.values(), dtype=float)
        nav[k] = cash + (float(quantities @ close[day, js]) if js else 0)
        if trace:
            holdings.append(js)
            held_indices[k, :len(js)] = js
        pending = int(day) if k >= offset and (k-offset) % hold_days == 0 else None
    zero_nav = nav.copy()
    if len(rows):
        zero_nav[-1] = cash + sum(q*close[rows[-1], j] for j, q in shares.items() if execution[rows[-1], j])
    def profile(values, scale):
        if not trace:
            return []
        selected = np.where(held_indices >= 0, values[rows[:, None], held_indices], np.nan)
        valid = np.isfinite(selected).any(axis=1)
        medians = np.full(len(rows), np.nan)
        medians[valid] = np.nanmedian(selected[valid], axis=1)*scale
        return medians.tolist()
    return {"dates": dates[rows], "nav": nav, "zero_nav": zero_nav, "sold": float(sold),
            "holdings": holdings, "median_circ_mv_yuan": profile(mv, 10_000), "median_adv20_yuan": profile(adv, 1000)}


def _metrics(dates, nav, bench, sold=0):
    result = rs.metrics(dates, nav, bench, sold)
    result["excess_drawdown"] = rs._drawdown(nav/bench)
    return result


def _return(nav):
    return np.diff(nav)/nav[:-1]


def _segment_excess(dates, returns, bench_returns, start, end):
    take = (dates[1:] >= start) & (dates[1:] <= end)
    if not take.any():
        return None
    exponent = 244/int(take.sum())
    return float(np.prod(1+returns[take])**exponent - np.prod(1+bench_returns[take])**exponent)


def evaluate(panel, scores, members, industries, *, start, end, hold_days, cap, base_bench, execution, adv):
    bench = rs.benchmark_nav(panel, members, start, end)
    masked = np.where(members, scores, np.nan)
    orders = np.argsort(-np.where(np.isfinite(masked), masked, -np.inf), axis=1, kind="stable").astype(np.int32)
    runs, stress, zeros, zero_stress, navs, zero_navs, active, mv, amounts = [], [], [], [], [], [], [], [], []
    holdings = None
    for multiplier, output in ((1, runs), (2, stress)):
        for offset in range(hold_days):
            run = simulate(panel, masked, industries=industries, start=start, end=end, offset=offset,
                           hold_days=hold_days, max_per_industry=cap, costs=BASE_COSTS.scaled(multiplier),
                           orders=orders, execution=execution, adv=adv, trace=multiplier == 1)
            output.append(_metrics(run["dates"], run["nav"], bench, run["sold"]))
            zero_metrics = _metrics(run["dates"], run["zero_nav"], bench, run["sold"])
            if multiplier == 1:
                navs.append(run["nav"])
                zero_navs.append(run["zero_nav"])
                active.append(_return(run["nav"])-_return(bench))
                zeros.append(zero_metrics)
                mv.extend(run["median_circ_mv_yuan"])
                amounts.extend(run["median_adv20_yuan"])
                if offset == 0:
                    holdings = run["holdings"]
            else:
                zero_stress.append(zero_metrics)
    summary = rs.summarize(runs, stress)
    summary["excess_drawdown"] = float(np.median([r["excess_drawdown"] for r in runs]))
    summary.update(offsets=runs, stress_offsets=stress, zero_terminal_offsets=zeros,
                   worst_stress_excess=min(r["excess"] for r in stress),
                   zero_terminal_excess=float(np.median([r["excess"] for r in zeros])),
                   zero_terminal_drawdown=float(np.median([r["drawdown"] for r in zeros])),
                   base_pool_excess=summary["annual"]-rs._annual(base_bench))
    for name, values in (("median_circ_mv_yuan", mv), ("median_adv20_yuan", amounts)):
        valid = np.asarray(values)[np.isfinite(values)]
        summary[name] = float(np.median(valid)) if len(valid) else None
    average_returns = np.mean([_return(n) for n in navs], axis=0)
    average_active = np.mean(active, axis=0)
    dates = run["dates"]
    summary["subperiod_excess"] = {f"{a[:4]}-{b[:4]}": _segment_excess(dates, average_returns, _return(bench), a, b)
                                       for a, b in SUBPERIODS}
    summary["excess_2016_2018"] = _segment_excess(dates, average_returns, _return(bench), "20160101", DEV_END)
    years = np.array([d[:4] for d in dates[1:]])
    summary["leave_one_year_active"] = {y: float(average_active[years != y].mean()) if np.any(years != y) else None
                                         for y in sorted(set(years))}
    impacts = {}
    for bp in (10, 30, 50):
        values = []
        for offset in range(hold_days):
            r = simulate(panel, masked, industries=industries, start=start, end=end, offset=offset,
                         hold_days=hold_days, max_per_industry=cap,
                         costs=rs.Costs(BASE_COSTS.buy+bp/10000, BASE_COSTS.sell+bp/10000),
                         orders=orders, execution=execution, adv=adv, trace=False)
            values.append(_metrics(r["dates"], r["nav"], bench)["excess"])
        impacts[str(bp)] = values
    summary["extra_one_way_impact_bp_excess"] = impacts
    summary["daily"] = {"dates": dates.tolist(), "nav_by_offset": [x.tolist() for x in navs],
                        "benchmark_nav": bench.tolist(), "mean_active": average_active.tolist()}
    zero = rs.summarize(zeros, zero_stress)
    zero_returns = np.mean([_return(n) for n in zero_navs], axis=0)
    zero_active = zero_returns-_return(bench)
    zero.update(excess_drawdown=float(np.median([r["excess_drawdown"] for r in zeros])),
                worst_stress_excess=min(r["excess"] for r in zero_stress),
                base_pool_excess=zero["annual"]-rs._annual(base_bench),
                offsets=zeros, stress_offsets=zero_stress,
                subperiod_excess={f"{a[:4]}-{b[:4]}": _segment_excess(dates, zero_returns, _return(bench), a, b) for a, b in SUBPERIODS},
                excess_2016_2018=_segment_excess(dates, zero_returns, _return(bench), "20160101", DEV_END),
                leave_one_year_active={y: float(zero_active[years != y].mean()) if np.any(years != y) else None for y in sorted(set(years))},
                daily={"dates": dates.tolist(), "nav_by_offset": [x.tolist() for x in zero_navs],
                       "benchmark_nav": bench.tolist(), "mean_active": zero_active.tolist()})
    summary["zero_terminal"] = zero
    summary["_holdings"] = holdings
    return summary


def bootstrap_bounds(active, *, alpha=.05, max_stat=True):
    """Joint circular 60-day block bootstrap, vectorized via block prefix sums."""
    x = np.asarray(active, dtype=float)
    if x.ndim == 1:
        x = x[:, None]
    n, columns = x.shape
    if n < BLOCK_DAYS or not np.isfinite(x).all():
        return np.full(columns, np.nan)
    rng = np.random.default_rng(BOOTSTRAP_SEED)
    q, tail = divmod(n, BLOCK_DAYS)
    padded = np.concatenate([x, x[:BLOCK_DAYS]], axis=0)
    sums = np.vstack([np.zeros((1, columns)), np.cumsum(padded, axis=0)])
    starts = rng.integers(0, n, (BOOTSTRAP_REPS, q+(tail > 0)))
    sampled = (sums[starts[:, :q]+BLOCK_DAYS]-sums[starts[:, :q]]).sum(axis=1)
    if tail:
        sampled += sums[starts[:, -1]+tail]-sums[starts[:, -1]]
    sampled /= n
    mean, se = x.mean(axis=0), sampled.std(axis=0, ddof=1)
    z = np.divide(sampled-mean, se, out=np.zeros_like(sampled), where=se > 1e-15)
    critical = np.quantile(z.max(axis=1) if max_stat else z, 1-alpha, axis=0)
    return mean-critical*se


def _finite_gt(value, boundary):
    return value is not None and np.isfinite(value) and value > boundary


def criteria(item, paired, *, final=False, fundamental=False, terminal=True):
    years = item["excess_by_year"]
    gates = {
        "excess": item["excess"] >= (.03 if final else .05),
        "ir": item["information_ratio"] >= (.50 if final else .60),
        "years": (item["years_ahead"] >= .6*len(years) if final else
                  set(years) == {"2015", "2016", "2017", "2018"} and item["years_ahead"] >= 3),
        "all_offsets": item["worst_start_excess"] > 0,
        "double_cost_all_offsets": item["worst_stress_excess"] > 0,
        "bootstrap": _finite_gt(item.get("bootstrap_lower"), 0),
        "data": bool(item.get("data_ready", False)),
    }
    if final or fundamental:
        gates["benchmark_drawdown"] = item["drawdown"] >= item["bench_drawdown"]-.035
    if not fundamental:
        gates.update(base_pool=item["base_pool_excess"] > 0 if final else item["base_pool_excess"] >= .05,
                     paired_sharpe=item["sharpe"]-paired["sharpe"] >= (.03 if final else .05),
                     paired_drawdown=(item["drawdown"] > paired["drawdown"] if final else
                                      item["drawdown"]-paired["drawdown"] >= .02))
        if not final:
            gates["paired_excess_drawdown"] = item["excess_drawdown"] >= paired["excess_drawdown"]
    if final:
        gates["subperiods"] = all(_finite_gt(item["subperiod_excess"].get(f"{a[:4]}-{b[:4]}"), 0) for a, b in SUBPERIODS)
    else:
        gates["2016_2018"] = _finite_gt(item["excess_2016_2018"], 0)
        gates["delete_any_year"] = all(_finite_gt(v, 0) for v in item["leave_one_year_active"].values())
    if terminal:
        zero_gates = criteria(item["zero_terminal"], paired["zero_terminal"], final=final, fundamental=fundamental, terminal=False)
        item["zero_terminal"]["criteria"] = zero_gates
        gates["terminal_zero_common_gates"] = all(zero_gates.values())
    return {k: bool(v) for k, v in gates.items()}


def select_winners(results):
    passed = [key for key in COMPLEXITY if results.get(key, {}).get("passed", False)]
    winner = None
    if passed:
        best = max(results[k]["paired_sharpe_delta"] for k in passed)
        # The registered 0.02 tie window is decimal; ignore subtraction noise.
        winner = next(k for k in COMPLEXITY if k in passed and best-results[k]["paired_sharpe_delta"] <= .02+1e-12)
    return {"winner_10d": winner,
            "winner_20d": next((k for k in ("F1", "F0") if results.get(k, {}).get("passed", False)), None)}


def _array_digest(panel, industry, financial, forecasts):
    h = hashlib.sha256(_json({"dates": panel.dates, "codes": panel.codes,
                             "financial": financial, "forecasts": forecasts}).encode())
    for dataset, names in (("daily", rp.FIELDS["daily"]),
                           ("daily_basic", ("circ_mv", "total_mv", "turnover_rate_f"))):
        for name in names:
            h.update(f"{dataset}.{name}".encode())
            # Canonical dtype and NaNs; unaffected by file order/mtime/future rows.
            array = np.array(panel.field(dataset, name), dtype="<f4")
            array[np.isnan(array)] = np.nan
            h.update(array.tobytes())
    h.update(panel.st.tobytes())
    h.update(np.asarray(industry, dtype="<i2").tobytes())
    return h.hexdigest()


def calendar_audit(out, dates):
    """Independent session-axis audit; read only date fields from the fallback.

    Old directories have index_daily but no persisted trade_cal. Index returns
    and prices are never used. Calendar absence is explicit, not assumed complete.
    """
    calendar = out/"trade_cal.tsv.gz"
    paths = [calendar] if calendar.exists() else sorted((out/"index_daily").glob("000300.SH*.tsv.gz"))
    expected = set()
    for path in paths:
        with gzip.open(path, "rt", encoding="utf-8") as fh:
            names = fh.readline().strip().split("\t")
            date_name = "cal_date" if "cal_date" in names else "trade_date"
            if date_name not in names:
                continue
            at = names.index(date_name)
            open_at = names.index("is_open") if "is_open" in names else None
            for line in fh:
                parts = line.rstrip("\r\n").split("\t")
                if at >= len(parts):
                    continue
                day = parts[at]
                if dates[0] <= day <= dates[-1] and (open_at is None or parts[open_at] == "1"):
                    expected.add(day)
    actual = set(dates)
    years = sorted({d[:4] for d in dates})
    full = {}
    for year in years:
        have = sorted(d for d in actual if d.startswith(year))
        ref = sorted(d for d in expected if d.startswith(year))
        full[year] = bool(ref) and have == ref and have[0] <= year+"0110" and have[-1] >= year+"1225"
    return {"source": "trade_cal" if calendar.exists() else "index_dates" if paths else "missing",
            "expected_count": len(expected), "missing_dates": sorted(expected-actual),
            "unexpected_dates": sorted(actual-expected) if expected else [], "full_years": full}


def build_inputs(panel, out):
    if not panel.dates or panel.codes != sorted(panel.codes):
        raise ValueError("nonempty panel with code-sorted columns is required")
    industries, names, source = load_industry_matrix(out, panel.dates, panel.codes)
    financial = rp.read_pit_records(out, "fina_indicator_vip", panel.dates[-1])
    forecasts = rp.read_pit_records(out, "forecast_vip", panel.dates[-1])
    pit = rp.v3_financial_arrays(panel.dates, panel.codes, financial, forecasts)
    # Rebuild only from the bounded records; no reliance on legacy acceleration.
    risks = rp.financial_pit_arrays(panel.dates, panel.codes, financial)
    forecast_types = {"预增", "略增", "续盈", "扭亏", "预减", "略减", "首亏", "续亏", "不确定"}
    risk_forecasts = [r for r in forecasts if r.get("type") in forecast_types]
    shocks = rp.forecast_pit_array(panel.dates, panel.codes, risk_forecasts)
    veto = ((risks["debt_to_assets"] > 85) & (risks["roe"] < 0)) | (shocks > 0)
    features = rf.compute_v3_features(panel, industries=industries)
    adv = pd.DataFrame(panel.field("daily", "amount")).rolling(20, min_periods=10).mean().to_numpy(dtype=np.float32)
    base = panel.universe & (panel.field("daily", "vol") > 0) & (adv >= 20_000)
    clean = base & ~veto
    hot = (features["ret_20"] > .30) & (features["vol_ratio_5_20"] > 2.0)
    mv = np.asarray(panel.field("daily_basic", "circ_mv"))
    capacity = panel.universe & (panel.field("daily", "vol") > 0) & (adv >= 100_000) & (mv > 0)
    med = pd.DataFrame(np.where(capacity, mv, np.nan)).median(axis=1).to_numpy()
    fundamental = capacity & (mv >= med[:, None]) & np.isfinite(pit["pit_q_profit_accel"])
    pools = {"G0": base, "G1": base, "G2": clean, "G3": clean,
             "G4": clean & ~hot & np.isfinite(features["vol_decay_5_20"]),
             **{f"M{i}": clean for i in range(5)}, "F0": fundamental, "F1": fundamental}
    periods = {}
    for r in forecasts:
        periods.setdefault((r.get("ts_code"), r.get("end_date")), set()).add(r["ann_date"])
    def conflicts(records):
        counts = Counter((r.get("ts_code"), r.get("end_date"), r.get("ann_date")) for r in records)
        return sum(count > 1 for count in counts.values())
    risk_known = np.isfinite(risks["debt_to_assets"]) & np.isfinite(risks["roe"])
    forecast_known = np.isfinite(shocks)
    year_axis = np.array([d[:4] for d in panel.dates])
    risk_coverage = {}
    for year in sorted(set(year_axis)):
        mask = base & (year_axis == year)[:, None]
        if mask.any():
            risk_coverage[year] = {"financial": float(risk_known[mask].mean()), "forecast": float(forecast_known[mask].mean())}
    audit = {"industry_source": source, "industry_names": names, "financial_records": len(financial),
             "forecast_records": len(forecasts), "forecast_revision_periods": sum(len(v) > 1 for v in periods.values()),
             "forecast_revision_cells": int(np.isfinite(pit["pit_forecast_revision"]).sum()),
             "quarter_accel_cells": int(np.isfinite(pit["pit_q_profit_accel"]).sum()),
             "same_announcement_conflicts": {"financial": conflicts(financial), "forecast": conflicts(forecasts)},
             "risk_coverage_by_year": risk_coverage,
             "risk_fields_ready": bool(risk_coverage) and all(v["financial"] > 0 and v["forecast"] > 0 for v in risk_coverage.values()),
             "unknown_industry_share": float((industries[base] == 0).mean()) if base.any() else None,
             "historical_version_limit": "Only supplied disclosure versions are knowable; source overwrites cannot be reconstructed."}
    audit["calendar"] = calendar_audit(out, panel.dates)
    data_hash = digest({"arrays": _array_digest(panel, industries, financial, forecasts), "industry_names": names,
                        "source": source, "calendar": audit["calendar"]})
    return {"industries": industries, "features": features, "pit": pit, "pools": pools,
            "adv": adv, "audit": audit, "data_hash": data_hash}


def label_returns(panel, horizon):
    values = rf.forward_return(panel, horizon, last_exit_date=panel.dates[-1])
    values[:-1] = np.where(execution_mask(panel)[1:], values[:-1], np.nan)
    return values


def ic_summary(values, labels, members, dates, *, horizon, start="20120701", end=DEV_END):
    axis = np.array(dates)
    mature = np.arange(len(axis))+horizon < len(axis)
    exit_axis = axis[np.minimum(np.arange(len(axis))+horizon, len(axis)-1)]
    rows = np.flatnonzero((axis >= start) & (exit_axis <= end) & mature)
    valid = members[rows] & np.isfinite(values[rows]) & np.isfinite(labels[rows])
    x, y = _rank(np.where(valid, values[rows], np.nan)), _rank(np.where(valid, labels[rows], np.nan))
    count = valid.sum(axis=1)
    means_x = np.divide(np.nansum(x, axis=1), count, out=np.zeros(len(rows)), where=count > 0)
    means_y = np.divide(np.nansum(y, axis=1), count, out=np.zeros(len(rows)), where=count > 0)
    dx, dy = np.where(valid, x-means_x[:, None], 0), np.where(valid, y-means_y[:, None], 0)
    denom = np.sqrt(np.sum(dx*dx, axis=1)*np.sum(dy*dy, axis=1))
    ic = np.divide(np.sum(dx*dy, axis=1), denom, out=np.full(len(rows), np.nan), where=(denom > 0) & (count >= 3))
    nonoverlap = ic[::horizon]
    nonoverlap = nonoverlap[np.isfinite(nonoverlap)]
    finite = ic[np.isfinite(ic)]
    years = np.array([d[:4] for d in axis[rows]])
    by_year = {y: float(np.mean(ic[(years == y) & np.isfinite(ic)])) if np.any((years == y) & np.isfinite(ic)) else None
               for y in sorted(set(years))}
    return {"ic": float(finite.mean()) if len(finite) else None,
            "icir": float(nonoverlap.mean()/nonoverlap.std()) if len(nonoverlap) > 1 and nonoverlap.std() > 0 else None,
            "by_year": by_year, "days": len(finite), "partial_years": ["2012"] if "2012" in by_year else []}


def _orthogonality(item, base):
    a, b = np.array(item["daily"]["mean_active"]), np.array(base["daily"]["mean_active"])
    corr = float(np.corrcoef(a, b)[0, 1]) if a.std() > 0 and b.std() > 0 else None
    overlap = []
    for left, right in zip(item["_holdings"], base["_holdings"]):
        union = set(left) | set(right)
        if union:
            overlap.append(len(set(left) & set(right))/len(union))
    jaccard = float(np.median(overlap)) if overlap else None
    adv, base_adv = item["median_adv20_yuan"], base["median_adv20_yuan"]
    ratio = adv/base_adv if adv and base_adv else None
    item["orthogonality"] = {"active_correlation": corr, "offset0_daily_jaccard_median": jaccard, "adv_ratio": ratio}
    return {"orthogonal_returns": corr is not None and corr <= .60,
            "orthogonal_holdings": jaccard is not None and jaccard <= .25,
            "capacity": ratio is not None and ratio >= 2}


def run_stage(panel, out, *, first_year, candidates=CANDIDATES, final=False, inputs=None):
    inputs = build_inputs(panel, out) if inputs is None else inputs
    features, pools = inputs["features"], inputs["pools"]
    industries, adv = inputs["industries"], inputs["adv"]
    start, end = f"{first_year}0101", panel.dates[-1]
    if sum(start <= day <= end for day in panel.dates) < 2:
        raise ValueError("no evaluation dates")
    model_names = set(BASE_NAMES) | {"size_resid_ret20", *NEW_NAMES}
    ranked = {name: _rank(values) for name, values in features.items() if name in model_names}
    label = label_returns(panel, 10)
    scores, fits = {}, {}
    # G candidates share the unchanged seven-feature training recipe and OOF scores.
    scores["G0"], fits["G0"] = model_scores(panel, ranked, label, panel.universe, "G0", first_year=first_year, end=end)
    for name in candidates:
        if name.startswith("G"):
            scores[name] = scores["G0"]
        elif name.startswith("M"):
            scores[name], fits[name] = model_scores(panel, ranked, label, pools[name], name, first_year=first_year, end=end)
    pit = inputs["pit"]
    accel_rank = _rank(np.where(pools["F0"], pit["pit_q_profit_accel"], np.nan))
    scores["F0"] = accel_rank
    if "F1" in candidates:
        revision = _rank(np.where(pools["F1"], pit["pit_forecast_revision"], np.nan))
        ret = features["ret_20"]
        pullback = np.where((ret >= -.10) & (ret <= 0), 1-np.abs(ret+.05)/.05, 0)
        scores["F1"] = (accel_rank+np.where(np.isfinite(revision), revision, .5)+pullback)/3
    execution = execution_mask(panel)
    base_bench = rs.benchmark_nav(panel, pools["G0"], start, end)
    results, controls = {}, {}
    needed = tuple(dict.fromkeys(("G0", *candidates)))
    for name in needed:
        hold = 20 if name.startswith("F") else 10
        cap = 0 if name in {"G0", "G2"} else MAX_PER_INDUSTRY
        args = dict(start=start, end=end, hold_days=hold, cap=cap, base_bench=base_bench, execution=execution, adv=adv)
        item = evaluate(panel, scores[name], pools[name], industries, **args)
        if name.startswith("G"):
            controls[name] = item
        elif name.startswith("M"):
            # Same training pool and execution constraints; only dates/feature recipe differs.
            if "M_same_pool" not in controls:
                clean_score, clean_folds = model_scores(panel, ranked, label, pools[name], "G0", first_year=first_year, end=end)
                controls["M_same_pool"] = evaluate(panel, clean_score, pools[name], industries, **args)
                fits["G0_same_M_pool"] = clean_folds
            controls[name] = controls["M_same_pool"]
        else:
            if "F_same_pool" not in controls:
                controls["F_same_pool"] = evaluate(panel, scores["G0"], pools[name], industries, **args)
            controls[name] = controls["F_same_pool"]
        audit = inputs["audit"]
        needs_industry = cap > 0
        needs_financial = name not in {"G0", "G1"}
        ready = (not needs_industry or audit["industry_source"] == "sw_industry_pit")
        calendar = audit["calendar"]
        ready &= calendar["source"] != "missing"
        ready &= not any(day >= start for day in calendar["missing_dates"]+calendar["unexpected_dates"])
        full_years = range(first_year, int(end[:4])+(not final))
        ready &= all(calendar["full_years"].get(str(year), False) for year in full_years)
        ready &= not needs_financial or bool(audit["financial_records"])
        if name.startswith("M") or name in {"G2", "G3", "G4"}:
            coverage = {year: value for year, value in audit["risk_coverage_by_year"].items() if year >= str(first_year)}
            ready &= bool(coverage) and all(v["financial"] > 0 and v["forecast"] > 0 for v in coverage.values())
        if name.startswith("F"):
            ready &= bool(audit["quarter_accel_cells"])
        if name == "F1":
            ready &= bool(audit["forecast_revision_periods"] and audit["forecast_revision_cells"])
        item["data_ready"] = bool(ready)
        item["zero_terminal"]["data_ready"] = bool(ready)
        item["paired_sharpe_delta"] = item["sharpe"] - controls[name]["sharpe"]
        item["end_to_end_G0_sharpe_delta"] = item["sharpe"] - results.get("G0", item)["sharpe"]
        results[name] = item
        print(f"{name}: simulation finished ({hold} offsets, base/double/impact costs)", flush=True)
    # G incremental risk compares against unconstrained G0, plus the pure same-pool control.
    # G2/G3/G4 also report the seven-feature same pool with no industry cap.
    for name in needed:
        if name.startswith("G"):
            if name in {"G2", "G3", "G4"}:
                key = "G_clean" if name in {"G2", "G3"} else "G_hot"
                if key not in controls:
                    controls[key] = evaluate(panel, scores["G0"], pools[name], industries, start=start, end=end,
                                             hold_days=10, cap=0, base_bench=base_bench, execution=execution, adv=adv)
                controls[name] = controls[key]
            else:
                controls[name] = results["G0"]
            results[name]["paired_sharpe_delta"] = results[name]["sharpe"]-controls[name]["sharpe"]
            if name == "G2":
                results[name]["structural_limit"] = "G2 equals the same-pool seven-feature uncapped control; incremental gate cannot pass. Ablation evidence only."
    if final:
        columns = [results[k]["daily"]["mean_active"] for k in candidates]
        bounds = bootstrap_bounds(np.array(columns).T, alpha=.05/len(candidates), max_stat=False)
        bound_map = dict(zip(candidates, bounds))
        zero_bounds = bootstrap_bounds(np.array([results[k]["zero_terminal"]["daily"]["mean_active"] for k in candidates]).T,
                                       alpha=.05/len(candidates), max_stat=False)
        zero_bound_map = dict(zip(candidates, zero_bounds))
    else:
        bounds = bootstrap_bounds(np.array([results[k]["daily"]["mean_active"] for k in CANDIDATES]).T)
        bound_map = dict(zip(CANDIDATES, bounds))
        zero_bounds = bootstrap_bounds(np.array([results[k]["zero_terminal"]["daily"]["mean_active"] for k in CANDIDATES]).T)
        zero_bound_map = dict(zip(CANDIDATES, zero_bounds))
    diagnostics = {}
    if not final:
        for name in ("size_resid_ret20", *NEW_NAMES):
            diagnostics[name] = {
                "early": ic_summary(features[name], label, pools["G3"], panel.dates, horizon=10, end="20141231"),
                "development": ic_summary(features[name], label, pools["G3"], panel.dates, horizon=10)}
        f_ic = ic_summary(pit["pit_q_profit_accel"], label_returns(panel, 20), pools["F0"], panel.dates, horizon=20)
        diagnostics["pit_q_profit_accel"] = f_ic
    for name in needed:
        item = results[name]
        value = bound_map.get(name, np.nan)
        item["bootstrap_lower"] = float(value) if np.isfinite(value) else None
        zero_value = zero_bound_map.get(name, np.nan)
        item["zero_terminal"]["bootstrap_lower"] = float(zero_value) if np.isfinite(zero_value) else None
        gates = criteria(item, controls[name], final=final, fundamental=name.startswith("F"))
        if name.startswith("F"):
            gates.update(_orthogonality(item, results["G0"]))
            if not final:
                gates["ic20"] = _finite_gt(f_ic["ic"], .02-1e-15) and _finite_gt(f_ic["icir"], .30-1e-15)
                gates["ic_years"] = sum(_finite_gt(v, 0) for v in f_ic["by_year"].values()) >= 6
        if not final:
            parent = {"M1": "M0", "M2": "M1", "M4": "M2", "F1": "F0", "G4": "G3"}.get(name)
            if parent:
                p = results[parent]
                gates["parent_sharpe"] = item["sharpe"]-p["sharpe"] >= .02
                gates["parent_drawdown"] = item["drawdown"] >= p["drawdown"]
            if name == "G4":
                gates["G3_passed"] = results["G3"]["passed"]
                gates["retained_excess"] = item["excess"] >= .95*results["G3"]["excess"]
            if name == "M3":
                gates["three_years_not_worse_M2"] = sum(v >= results["M2"]["excess_by_year"].get(y, math.inf)
                                                          for y, v in item["excess_by_year"].items()) >= 3
        if name == "G0":
            gates["baseline_only"] = False
        item["criteria"] = {k: bool(v) for k, v in gates.items()}
        item["passed"] = all(gates.values())
    for item in [*results.values(), *controls.values()]:
        item.pop("_holdings", None)
    # Controls may alias candidate objects, but reports are acyclic plain JSON.
    return {"range": [start, end], "results": results,
            "paired_G0": {k: controls[k] for k in needed}, "folds": fits, "feature_diagnostics": diagnostics,
            "preprocess_schemas": {k: preprocess_schema(feature_names(k)) for k in needed if not k.startswith("F")},
            "training_recipe": {"parameters": dict(LGB_PARAMS), "rounds": BOOST_ROUNDS, "sample_step": rm.TRAIN_STEP,
                                "gap": 11, "objectives": {k: "lambdarank" if k == "M4" else "regression"
                                                          for k in needed if not k.startswith("F")}},
            "industry_source": inputs["audit"]["industry_source"], "data_audit": inputs["audit"],
            "data_hash": inputs["data_hash"], "partial_years": [y for y, full in inputs["audit"]["calendar"]["full_years"].items() if not full],
            "DSR": {"status": "无法可靠估计", "registered_candidates": 12,
                    "reason": "historical unlogged trials and return series unavailable"}}


def _write(path, report):
    path.write_text(_json(report)+"\n", encoding="utf-8")


def run_dev(out: Path):
    out = Path(out)
    if (out/"selection_v3_final.json").exists():
        raise FileExistsError("V3 final is already consumed; dev is frozen")
    prepare_panel_cache(out, end=DEV_END)
    panel = Panel.open(out, end=DEV_END)
    report = run_stage(panel, out, first_year=2015)
    report.update(spec_date=SPEC_DATE, spec_hash=spec_hash(), dependencies=dependencies(), **select_winners(report["results"]))
    report["dev_hash"] = digest(report)
    target = out/"selection_v3_dev.json"
    if target.exists() and json.loads(target.read_text(encoding="utf-8")) != report:
        raise FileExistsError("Existing V3 development evidence differs; do not overwrite or tune to pass")
    _write(target, report)
    return report


def _validated_dev(out):
    path = out/"selection_v3_dev.json"
    if not path.exists():
        raise ValueError("run dev first")
    dev = json.loads(path.read_text(encoding="utf-8"))
    if not dev.get("winner_10d") and not dev.get("winner_20d"):
        raise ValueError("no development winner; final is prohibited")
    if dev.get("spec_hash") != spec_hash() or dev.get("dev_hash") != digest({k: v for k, v in dev.items() if k != "dev_hash"}):
        raise ValueError("dev/spec hash mismatch")
    if any(dev.get(k) != v for k, v in select_winners(dev["results"]).items()):
        raise ValueError("winner manifest was changed")
    if dev.get("dependencies") != dependencies():
        raise ValueError("dependency versions differ from dev")
    return dev


@contextmanager
def final_reservation(out: Path, dev: dict):
    """The only writer owns an exclusive file descriptor; crashes consume final."""
    target = out/"selection_v3_final.json"
    report = {"status": "running", "dev_hash": dev["dev_hash"], "spec_hash": dev.get("spec_hash")}
    with target.open("x", encoding="utf-8") as fh:
        fh.write(_json(report)+"\n")
        fh.flush()
        try:
            yield report
        except BaseException as exc:
            report.update(status="aborted", error=f"{type(exc).__name__}: {exc}")
            raise
        finally:
            fh.seek(0)
            fh.truncate()
            fh.write(_json(report)+"\n")
            fh.flush()


def run_final(out: Path):
    out = Path(out)
    if (out/"selection_v3_final.json").exists():
        raise FileExistsError("V3 final already reserved; never rerun")
    dev = _validated_dev(out)
    # Bounded preflight may read only <=2018; no full panel before reservation.
    prepare_panel_cache(out, end=DEV_END)
    prefix = build_inputs(Panel.open(out, end=DEV_END), out)
    if prefix["data_hash"] != dev["data_hash"]:
        raise ValueError("development data changed after freezing")
    selected = tuple(dev[k] for k in ("winner_10d", "winner_20d") if dev[k])
    del prefix
    with final_reservation(out, dev) as report:
        prepare_panel_cache(out, end=None)
        panel = Panel.open(out)
        report.update(run_stage(panel, out, first_year=2019, candidates=selected, final=True))
        report.update(status="complete", winner_10d=dev["winner_10d"], winner_20d=dev["winner_20d"],
                      dependencies=dependencies(), verdict={k: {"passed": report["results"][k]["passed"],
                      "criteria": report["results"][k]["criteria"]} for k in selected})
        report["final_hash"] = digest(report)
    return report


def export_model(out: Path, *, target: Path | None = None):
    out = Path(out)
    path = out/"selection_v3_final.json"
    if not path.exists():
        raise ValueError("final has not run")
    final = json.loads(path.read_text(encoding="utf-8"))
    winner = final.get("winner_10d")
    if final.get("status") != "complete" or winner not in CANDIDATES[:10] or not final.get("verdict", {}).get(winner, {}).get("passed"):
        raise ValueError("no final-passed 10-day tree winner; export refused")
    dev = _validated_dev(out)
    if (final.get("dev_hash") != dev["dev_hash"] or winner != dev["winner_10d"] or final.get("spec_hash") != spec_hash() or
            final.get("final_hash") != digest({k: v for k, v in final.items() if k != "final_hash"})):
        raise ValueError("final manifest hash mismatch")
    prepare_panel_cache(out, end=final["range"][1])
    panel = Panel.open(out, end=final["range"][1])
    inputs = build_inputs(panel, out)
    if inputs["data_hash"] != final["data_hash"]:
        raise ValueError("final data changed; export refused")
    ranked = {name: _rank(inputs["features"][name]) for name in feature_names(winner)}
    label = label_returns(panel, 10)
    rows = np.flatnonzero(np.array(panel.dates) >= rf.DEV_START)
    rows = rows[rows < len(panel.dates)-11][::rm.TRAIN_STEP]
    members = inputs["pools"][winner] if winner.startswith("M") else panel.universe
    x, y, weights, groups = _training_arrays(ranked, label, members, rows, winner, len(panel.dates)-12)
    if not len(y):
        raise ValueError("no mature training samples")
    booster = fit_model(x, y, winner, weights=weights, groups=groups)
    # Check ALL eligible dates, including both training and held-out dates, in bounded batches.
    verifications = []
    doc = None
    for begin in range(0, len(panel.dates), 30):
        chunk = np.arange(begin, min(begin+30, len(panel.dates)))
        valid = members[chunk]
        if not valid.any():
            continue
        full_x = np.stack([ranked[name][chunk] for name in feature_names(winner)], axis=2)[valid]
        doc = verified_model_document(booster, full_x, feature_names(winner), winner,
                                      trained_until=panel.dates[-1], groups=valid.sum(axis=1))
        verifications.append(doc["verification"])
    if doc is None:
        raise ValueError("no verification samples")
    doc["verification"] = {"samples": sum(v["samples"] for v in verifications),
                           "max_abs_error": max(v["max_abs_error"] for v in verifications),
                           "top30_equal": True, "top60_equal": True}
    doc.update(spec_hash=spec_hash(), dev_hash=dev["dev_hash"], final_hash=final["final_hash"],
               data_hash=inputs["data_hash"], dependencies=dependencies(), last_training_label_exit=panel.dates[rows[-1]+10])
    doc["model_hash"] = digest(doc)
    target = target or Path(__file__).with_name("rank_model_v3.json")
    temp = target.with_suffix(".tmp")
    _write(temp, doc)
    temp.replace(target)
    return doc


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("dev", "final", "export"))
    parser.add_argument("--out", required=True, type=lambda p: Path(p).expanduser())
    args = parser.parse_args(argv)
    {"dev": run_dev, "final": run_final, "export": export_model}[args.command](args.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
