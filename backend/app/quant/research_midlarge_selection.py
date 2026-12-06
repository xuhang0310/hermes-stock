"""File-only preregistered mid/large-cap research, and NumPy live inference.

python -m backend.app.quant.research_midlarge_selection {dev|final|export} --out DIR
See docs/quant-selection-midlarge-plan.md. No database, downloads or live wiring.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import gzip
import hashlib
import importlib.metadata
import json
import math
import os
from pathlib import Path
import time

import numpy as np
import pandas as pd

from backend.app.quant import research_features as rf, research_models as rm
from backend.app.quant import research_panel as rp, research_selection as rs
from backend.app.quant import research_selection_v3 as v3, tree_model
from backend.app.quant.research_panel import Panel

SPEC_DATE = "2026-12-06"
DEV_END = "20181231"
DEV_RANGE = ("20150101", "20181228")
DEV_FILE = "midlarge_selection_dev.json"
FINAL_FILE = "midlarge_selection_final.json"
CANDIDATES = ("ML1", "ML2", "ML3", "ML4")
BASE_FEATURES = ("turnover_f", "vp_corr_20", "size_resid_ret20", "ma_gap_60",
                 "dist_low_20", "dist_low_120", "rv_20", "on_id_div_20")
QUALITY_FEATURES = ("ep", "bp", "pit_roe", "pit_ocf_yoy", "pit_profit_accel")
COMPOSITE_SIGNS = dict(turnover_f=-1, vp_corr_20=-1, size_resid_ret20=-1,
                       rv_20=-1, ep=1, pit_roe=1, pit_profit_accel=1)
BOOST_ROUNDS = 200
LGB_PARAMS = {**rm._LGB_COMMON, "seed": 20261206, "min_data_in_leaf": 300,
              "objective": "regression", "deterministic": True, "force_col_wise": True,
              "boosting_type": "gbdt", "zero_as_missing": False, "linear_tree": False}
BASE_COSTS = rs.Costs(.0008, .0013)
TOP_N, HOLD_BAND, MAX_PER_INDUSTRY = 30, 60, 4
simulate = v3.simulate
execution_mask = v3.execution_mask
digest = v3.digest


def feature_names(candidate):
    if candidate not in CANDIDATES:
        raise ValueError("unknown midlarge candidate")
    return list(COMPOSITE_SIGNS) if candidate == "ML4" else list(
        BASE_FEATURES + (() if candidate == "ML1" else QUALITY_FEATURES))


def horizon(candidate):
    feature_names(candidate)
    return 20 if candidate in ("ML3", "ML4") else 10


def spec_hash():
    plan = Path(__file__).resolve().parents[3]/"docs/quant-selection-midlarge-plan.md"
    return digest({"plan": plan.read_text(encoding="utf-8").split("## 5.")[0],
                   "code": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                   "frozen_v3": v3.spec_hash(), "params": LGB_PARAMS, "rounds": BOOST_ROUNDS})


def dependencies():
    result = {}
    for name in ("numpy", "pandas", "lightgbm"):
        try:
            result[name] = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            result[name] = None
    return result


def _write(path, value):
    Path(path).write_text(v3._json(value)+"\n", encoding="utf-8")


def _records(path):
    """Stream mixed files; callers filter date strings before numerical parsing."""
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        names = fh.readline().rstrip("\r\n").split("\t")
        for line in fh:
            if line.strip():
                yield dict(zip(names, line.rstrip("\r\n").split("\t")))


def _date_key(value):
    if value is None or pd.isna(value):
        return ""
    value = str(value).replace("-", "")[:8]
    return value if len(value) == 8 and value.isdigit() else ""


def _bounded_pit(records, end):
    """Canonical disclosure events, identical for TSV and live DataFrame inputs."""
    unique = {}
    for record in records:
        ann = max(_date_key(record.get("ann_date")), _date_key(record.get("f_ann_date")))
        period = _date_key(record.get("end_date"))
        if not ann or ann > end or not period:
            continue
        rec = {"ts_code": record.get("ts_code", record.get("symbol")), "ann_date": ann,
               "end_date": period, "type": record.get("type") or ""}
        # Ignore transport-only metadata so tie ordering is the same online/offline.
        for key in (*rp.PIT_FIELDS["fina_pit"], "q_profit_yoy", "netprofit_yoy"):
            number = rp._number(record.get(key))
            rec[key] = number if np.isfinite(number) else None
        if not isinstance(rec["type"], str):
            rec["type"] = ""
        unique[v3._json(rec)] = rec
    return [unique[key] for key in sorted(unique)]


def read_pit_records(out, dataset, end):
    records = []
    for path in sorted((Path(out)/dataset).glob("*.tsv.gz")):
        if path.name[:8].isdigit() and path.name[:8] > end:
            continue
        records.extend(_bounded_pit(_records(path), end))
    return _bounded_pit(records, end)


@contextmanager
def open_panel(out, *, end=None):
    """Independent bounded cache; never asks frozen Panel.open to scan future PIT.

    Cache identity hashes only selected daily/basic files. PIT is constructed from
    bounded disclosure records by build_inputs, not the legacy PIT cache.
    """
    out = Path(out)
    files = {key: [p for p in sorted((out/key).glob("*.tsv.gz"))
                   if p.name[:8].isdigit() and (end is None or p.name[:8] <= end)]
             for key in ("daily", "daily_basic")}
    if not files["daily"]:
        raise ValueError("no bounded daily research data")
    dates = [p.name[:8] for p in files["daily"]]
    cache = out/"_cache"/f"midlarge_panel_until_{end or dates[-1]}"
    cache.mkdir(parents=True, exist_ok=True)
    hasher = hashlib.sha256()
    for key, paths in files.items():
        for path in paths:
            hasher.update(f"{key}/{path.name}".encode())
            with path.open("rb") as fh:
                for chunk in iter(lambda: fh.read(1024*1024), b""):
                    hasher.update(chunk)
    signature = hasher.hexdigest()
    manifest_path = cache/"manifest.json"
    manifest = json.loads(manifest_path.read_text()) if manifest_path.exists() else {}
    if manifest.get("signature") != signature:
        codes = sorted({r["ts_code"] for path in files["daily"] for r in _records(path)
                        if rp.A_SHARE.fullmatch(r.get("ts_code", ""))})
        if not codes:
            raise ValueError("no Shanghai/Shenzhen A shares")
        col, row = {c: j for j, c in enumerate(codes)}, {d: i for i, d in enumerate(dates)}
        for dataset, paths in files.items():
            arrays = {name: np.full((len(dates), len(codes)), np.nan, dtype=np.float32)
                      for name in rp.FIELDS[dataset]}
            for path in paths:
                i = row.get(path.name[:8])
                if i is None:
                    continue
                for rec in _records(path):
                    j = col.get(rec.get("ts_code"))
                    if j is not None:
                        for name, values in arrays.items():
                            values[i, j] = rp._number(rec.get(name))
            for name, values in arrays.items():
                rp._save_atomic(cache/f"{dataset}.{name}.npy", values)
            del arrays
        manifest = {"signature": signature, "dates": dates, "codes": codes}
        _write(manifest_path, manifest)
    p = Panel(manifest["dates"], manifest["codes"], {},
              rp.st_matrix(out, manifest["dates"], manifest["codes"]))
    p._cache_dir = cache
    try:
        yield p
    finally:
        # Explicit release even when a traceback still references Panel on Windows.
        for values in p._arrays.values():
            if isinstance(values, np.memmap):
                values._mmap.close()
        p._arrays.clear()
        p._derived.clear()


def _registration(panel, out):
    records = {}
    for path in sorted(Path(out).glob("stock_basic_*.tsv.gz")):
        for r in _records(path):
            records[r.get("ts_code")] = r
    axis = np.array(panel.dates)[:, None]
    listed = np.array([records.get(c, {}).get("list_date") or "00000000" for c in panel.codes])
    delisted = np.array([records.get(c, {}).get("delist_date") or "99999999" for c in panel.codes])
    return (axis >= listed) & (axis < delisted), bool(records)


def valid_bars(panel):
    valid = (panel.field("daily", "vol") > 0) & (panel.field("daily", "amount") > 0)
    for name in ("open", "high", "low", "close"):
        values = panel.field("daily", name)
        valid &= np.isfinite(values) & (values > 0)
    return valid


def rank_in_pool(values, members):
    return pd.DataFrame(np.where(members & np.isfinite(values), values, np.nan)).rank(
        axis=1, method="average", pct=True).to_numpy(dtype=np.float32)


def build_pool(panel, *, pit=None, shocks=None, base=None):
    valid = valid_bars(panel)
    if base is None:
        base = valid & (np.cumsum(valid, axis=0) >= 120) & ~panel.st
        base &= np.array([bool(rp.A_SHARE.fullmatch(c)) for c in panel.codes])[None, :]
    mv = panel.field("daily_basic", "total_mv")
    mv_pct = rank_in_pool(mv, base & (mv > 0))
    adv = pd.DataFrame(panel.field("daily", "amount")).rolling(20, min_periods=20).mean().to_numpy(dtype=np.float32)
    members = base & (mv_pct >= .60) & (adv >= 50_000)
    if pit is not None:
        members &= ~((pit["debt_to_assets"] > 85) & (pit["roe"] < 0))
    if shocks is not None:
        members &= ~(shocks > 0)
    return members, {"base": base, "mv_pct": mv_pct, "adv": adv}


class _PoolPanel:
    """Supply the shared V3 feature code with this research's residual universe."""
    def __init__(self, panel, members):
        self.panel, self.universe = panel, members

    def __getattr__(self, name):
        return getattr(self.panel, name)


def compute_features(panel, members, industries, pit):
    shared = rf.compute_v3_features(_PoolPanel(panel, members), industries=industries)
    features = {n: shared[n] for n in BASE_FEATURES if n != "rv_20"}
    del shared  # amount_20 and unused V3 features never enter this model.
    features.update(rf.compute_all(panel, names=["rv_20", "ep", "bp"]))
    for name in ("roe", "ocf_yoy", "profit_accel"):
        features[f"pit_{name}"] = pit.get(name, np.full(members.shape, np.nan, dtype=np.float32))
    return features


def composite_scores(features, members):
    total, count = np.zeros(members.shape), np.zeros(members.shape, dtype=np.int8)
    for name, sign in COMPOSITE_SIGNS.items():
        values = rank_in_pool(features[name]*sign, members)
        total += np.nan_to_num(values, nan=0)
        count += np.isfinite(values)
    return np.divide(total, count, out=np.full(members.shape, np.nan), where=(count >= 5) & members)


def _index_and_calendar(out, dates):
    axis = set(dates)
    prices, expected = {}, set()
    paths = sorted((Path(out)/"index_daily").glob("000300.SH*.tsv.gz"))
    for path in paths:
        for r in _records(path):
            day = r.get("trade_date", "")
            if dates[0] <= day <= dates[-1]:
                expected.add(day)
                prices[day] = rp._number(r.get("close"))
    cal = Path(out)/"trade_cal.tsv.gz"
    if cal.exists():
        expected = {r["cal_date"] for r in _records(cal)
                    if dates[0] <= r.get("cal_date", "") <= dates[-1] and r.get("is_open") == "1"}
    full = {}
    for year in sorted({d[:4] for d in dates}):
        actual = sorted(d for d in axis if d.startswith(year))
        ref = sorted(d for d in expected if d.startswith(year))
        full[year] = bool(ref) and ref == actual and actual[0] <= year+"0110" and actual[-1] >= year+"1225"
    return np.array([prices.get(d, np.nan) for d in dates]), {
        "source": "trade_cal" if cal.exists() else "index_dates" if paths else "missing",
        "missing_dates": sorted(expected-axis), "unexpected_dates": sorted(axis-expected), "full_years": full}


def _data_hash(panel, industries, pit, shocks, registered, hs300, audit):
    h = hashlib.sha256(v3._json({"dates": panel.dates, "codes": panel.codes, "audit": audit}).encode())
    arrays = [panel.field(dataset, name) for dataset in ("daily", "daily_basic") for name in rp.FIELDS[dataset]]
    arrays += [panel.st, industries, registered, shocks, hs300, *[pit[k] for k in sorted(pit)]]
    for array in arrays:
        # Chunked canonical NaNs/dtype; no full extra panel-sized hash copy.
        for begin in range(0, len(array), 64):
            a = np.array(array[begin:begin+64], dtype="<f4")
            a[np.isnan(a)] = np.nan
            h.update(a.tobytes())
    return h.hexdigest()


def build_inputs(panel, out):
    if not panel.dates or panel.codes != sorted(set(panel.codes)):
        raise ValueError("nonempty panel with unique sorted codes required")
    if not (Path(out)/"sw_industry_pit.tsv.gz").exists():
        raise ValueError("historical sw_industry_pit.tsv.gz is required")
    industries, names, source = rp.industry_pit_matrix(out, panel.dates, panel.codes)
    financial = read_pit_records(out, "fina_indicator_vip", panel.dates[-1])
    forecasts = read_pit_records(out, "forecast_vip", panel.dates[-1])
    pit = rp.financial_pit_arrays(panel.dates, panel.codes, financial)
    shocks = rp.forecast_pit_array(panel.dates, panel.codes, forecasts)
    registered, has_registration = _registration(panel, out)
    valid = valid_bars(panel)
    base = valid & (np.cumsum(valid, axis=0) >= 120) & ~panel.st & registered
    members, details = build_pool(panel, pit=pit, shocks=shocks, base=base)
    hs300, calendar = _index_and_calendar(out, panel.dates)
    coverage = {}
    years = np.array([d[:4] for d in panel.dates])
    for year in sorted(set(years)):
        take = details["base"] & (years == year)[:, None]
        coverage[year] = {"financial": float((np.isfinite(pit["roe"]) & np.isfinite(pit["debt_to_assets"]))[take].mean()) if take.any() else 0.,
                          "forecast": float(np.isfinite(shocks)[take].mean()) if take.any() else 0.,
                          "pool_days": int(members[years == year].any(axis=1).sum())}
    audit = {"industry_source": source, "industry_names": names, "calendar": calendar,
             "financial_records": len(financial), "forecast_records": len(forecasts),
             "registration_source_ready": has_registration, "st_source_ready": (Path(out)/"namechange.tsv.gz").exists(),
             "coverage_by_year": coverage, "unknown_industry_share": float((industries[members] == 0).mean()) if members.any() else None,
             "historical_version_limit": "Only supplied disclosure versions are knowable; overwritten history cannot be reconstructed."}
    return {"members": members, "industries": industries, "pit": pit, "adv": details["adv"],
            "features": compute_features(panel, members, industries, pit), "hs300": hs300,
            "audit": audit, "data_hash": _data_hash(panel, industries, pit, shocks, registered, hs300, audit)}


def splits(panel, candidate, *, first_year, end):
    return rm.walk_forward(panel.dates, first_year=first_year, end=end, gap=horizon(candidate)+1)


def training_arrays(ranked, label, members, rows, candidate):
    y = rank_in_pool(label[rows], members[rows])
    valid = members[rows] & np.isfinite(y)
    counts = valid.sum(axis=1)
    day_weights = np.divide(1., counts, out=np.zeros(len(rows)), where=counts > 0)
    x = np.stack([ranked[n][rows] for n in feature_names(candidate)], axis=2)[valid]
    return x, y[valid], np.broadcast_to(day_weights[:, None], valid.shape)[valid].copy()


def fit_model(x, y, weights):
    if not len(y):
        raise ValueError("no mature training samples")
    import lightgbm as lgb
    return lgb.train(LGB_PARAMS, lgb.Dataset(x, label=y, weight=weights), num_boost_round=BOOST_ROUNDS)


def model_scores(panel, ranked, members, candidate, *, first_year, end):
    label = v3.label_returns(panel, horizon(candidate))
    scores, folds = np.full(members.shape, np.nan), []
    for split in splits(panel, candidate, first_year=first_year, end=end):
        rows = split.train[::rm.TRAIN_STEP]
        x, y, weights = training_arrays(ranked, label, members, rows, candidate)
        booster = fit_model(x, y, weights)
        test_mask = members[split.test]
        tx = np.stack([ranked[n][split.test] for n in feature_names(candidate)], axis=2)[test_mask]
        predictions = np.full(test_mask.shape, np.nan)
        if len(tx):
            predictions[test_mask] = booster.predict(tx, raw_score=True, num_threads=4)
        scores[split.test] = predictions
        folds.append({"year": split.year, "samples": len(y), "gap": horizon(candidate)+1,
                      "last_training_decision": panel.dates[rows[-1]],
                      "last_label_exit": panel.dates[rows[-1]+horizon(candidate)],
                      "first_test": panel.dates[split.test[0]]})
    return scores, folds


def holding_profile(panel, rows, holdings, adv):
    indices = np.full((len(rows), TOP_N), -1, dtype=int)
    for i, held in enumerate(holdings):
        indices[i, :len(held)] = held
    result = {}
    for key, values, divisor in (("total_mv_yi", panel.field("daily_basic", "total_mv"), 10_000),
                                  ("circ_mv_yi", panel.field("daily_basic", "circ_mv"), 10_000),
                                  ("adv20_yi", adv, 100_000)):
        selected = np.where(indices >= 0, values[rows[:, None], indices], np.nan)
        valid = np.isfinite(selected).any(axis=1)
        daily = np.nanmedian(selected[valid], axis=1)/divisor if valid.any() else np.array([])
        result[f"median_{key}"] = float(np.median(daily)) if len(daily) else None
    return result


def evaluate(panel, scores, inputs, *, start, end, hold_days):
    members, industries, adv = (inputs[k] for k in ("members", "industries", "adv"))
    scores = np.where(members, scores, np.nan)
    orders = np.argsort(-np.where(np.isfinite(scores), scores, -np.inf), axis=1, kind="stable").astype(np.int32)
    bench = rs.benchmark_nav(panel, members, start, end)
    rows = np.flatnonzero((np.array(panel.dates) >= start) & (np.array(panel.dates) <= end))
    if len(rows) < 2:
        raise ValueError("insufficient evaluation dates")
    index = inputs["hs300"][rows]
    index_ready = bool(np.isfinite(index).all() and (index > 0).all())
    index_annual = rs._annual(index/index[0]) if index_ready else None
    execution = execution_mask(panel)
    runs, stress = [], []
    for multiplier, output in ((1, runs), (2, stress)):
        for offset in range(hold_days):
            run = simulate(panel, scores, industries=industries, start=start, end=end,
                           offset=offset, hold_days=hold_days, max_per_industry=MAX_PER_INDUSTRY,
                           costs=BASE_COSTS.scaled(multiplier), orders=orders, execution=execution,
                           adv=adv, trace=multiplier == 1)
            item = rs.metrics(run["dates"], run["nav"], bench, run["sold"])
            item.update(offset=offset, annual_by_year=rs.by_year(run["dates"], run["nav"]),
                        bench_by_year=rs.by_year(run["dates"], bench),
                        hs300_annual=index_annual, hs300_excess=item["annual"]-index_annual if index_ready else None)
            if multiplier == 1:
                item["holding_profile"] = holding_profile(panel, rows, run["holdings"], adv)
                year_axis = np.array([panel.dates[i][:4] for i in rows])
                item["holding_profile_by_year"] = {}
                for year in sorted(set(year_axis)):
                    take = np.flatnonzero(year_axis == year)
                    item["holding_profile_by_year"][year] = holding_profile(
                        panel, rows[take], [run["holdings"][i] for i in take], adv)
            output.append(item)
    summary = rs.summarize(runs, stress)
    summary.update(offsets=runs, stress_offsets=stress, hs300_annual=index_annual,
                   hs300_excess=summary["annual"]-index_annual if index_ready else None,
                   hs300_status="complete" if index_ready else "missing_dates",
                   holding_profile={key: float(np.median([r["holding_profile"][key] for r in runs
                                                         if r["holding_profile"][key] is not None]))
                                    if any(r["holding_profile"][key] is not None for r in runs) else None
                                    for key in runs[0]["holding_profile"]})
    return summary


def criteria(item, *, final=False):
    def at_least(key, bound):
        value = item.get(key)
        return bool(value is not None and np.isfinite(value) and value >= bound)
    years = item.get("excess_by_year", {})
    ahead = sum(np.isfinite(v) and v > 0 for v in years.values())
    year_gate = bool(years) and ahead >= math.ceil(.6*len(years)) if final else (
        set(years) == {"2015", "2016", "2017", "2018"} and ahead >= 3)
    drawdown = item.get("bench_drawdown")
    checks = {"excess": at_least("excess", .03 if final else .05),
              "information_ratio": at_least("information_ratio", .5), "years_ahead": bool(year_gate),
              "drawdown": drawdown is not None and at_least("drawdown", drawdown-.05)}
    worst = at_least("worst_start_excess", 0) and item["worst_start_excess"] > 0
    stress = at_least("stress_excess", 0) and item["stress_excess"] > 0
    if final:
        checks.update(worst_start=bool(worst), double_cost=bool(stress))
    else:
        checks["all_starts_and_double_cost"] = bool(worst and stress)
    return checks


def select_winner(results):
    passed = [c for c in CANDIDATES if c in results and all(criteria(results[c]).values())
              and results[c].get("data_valid", True) and np.isfinite(results[c].get("sharpe", np.nan))]
    if not passed:
        return None
    best = max(results[c]["sharpe"] for c in passed)
    return next(c for c in ("ML4", "ML3", "ML1", "ML2")
                if c in passed and best-results[c]["sharpe"] <= .02+1e-12)


def _data_valid(audit, years, *, final):
    cal = audit["calendar"]
    complete_years = years[:-1] if final else years
    return bool(years and audit["registration_source_ready"] and audit["st_source_ready"]
                and not cal["missing_dates"] and not cal["unexpected_dates"]
                and all(cal["full_years"].get(y, False) for y in complete_years)
                and all(audit["coverage_by_year"].get(y, {}).get("financial", 0) > 0
                        and audit["coverage_by_year"].get(y, {}).get("forecast", 0) > 0
                        and audit["coverage_by_year"].get(y, {}).get("pool_days", 0) > 0 for y in years))


def run_stage(panel, out, *, candidates=CANDIDATES, final=False, inputs=None):
    if not final and any(d > DEV_END for d in panel.dates):
        raise ValueError("dev must never read data after 2018-12-31")
    if final and len(candidates) != 1:
        raise ValueError("final evaluates exactly one dev winner")
    inputs = build_inputs(panel, out) if inputs is None else inputs
    start, end = ("20190101", panel.dates[-1]) if final else DEV_RANGE
    years = [str(y) for y in range(2019, int(end[:4])+1)] if final else [str(y) for y in range(2015, 2019)]
    ready = _data_valid(inputs["audit"], years, final=final)
    ranked = {n: rank_in_pool(inputs["features"][n], inputs["members"])
              for n in dict.fromkeys(n for c in candidates if c != "ML4" for n in feature_names(c))}
    results = {}
    for candidate in candidates:
        if candidate == "ML4":
            scores, folds = composite_scores(inputs["features"], inputs["members"]), []
        else:
            scores, folds = model_scores(panel, ranked, inputs["members"], candidate,
                                        first_year=2019 if final else 2015, end=end)
        item = evaluate(panel, scores, inputs, start=start, end=end, hold_days=horizon(candidate))
        item.update(folds=folds, data_valid=ready, criteria=criteria(item, final=final))
        item["passed"] = ready and all(item["criteria"].values())
        results[candidate] = item
    return {"range": [start, end], "data_end": panel.dates[-1], "results": results,
            "data_hash": inputs["data_hash"], "audit": inputs["audit"]}


def run_dev(out):
    out = Path(out)
    if (out/FINAL_FILE).exists():
        raise FileExistsError("midlarge final is already consumed; dev is frozen")
    started = time.perf_counter()
    with open_panel(out, end=DEV_END) as panel:
        report = run_stage(panel, out)
    report.update(spec_date=SPEC_DATE, spec_hash=spec_hash(), dependencies=dependencies(),
                  winner=select_winner(report["results"]))
    report["passed"] = report["winner"] is not None
    report["dev_hash"] = digest(report)
    target = out/DEV_FILE
    if target.exists() and json.loads(target.read_text(encoding="utf-8")) != report:
        raise FileExistsError("existing dev evidence differs; do not overwrite or tune to pass")
    _write(target, report)
    print(f"dev seconds={time.perf_counter()-started:.2f}, winner={report['winner']}", flush=True)
    return report


def _validate_result(item, candidate, *, final):
    runs, stress = item.get("offsets", []), item.get("stress_offsets", [])
    expected = set(range(horizon(candidate)))
    if (len(runs) != len(expected) or len(stress) != len(expected)
            or {r.get("offset") for r in runs} != expected or {r.get("offset") for r in stress} != expected):
        raise ValueError("incomplete rebalance-offset evidence")
    summary = rs.summarize(runs, stress)
    if any(item.get(k) != value for k, value in summary.items()):
        raise ValueError("summary does not match full offset evidence")
    checks = criteria(item, final=final)
    if item.get("criteria") != checks or item.get("passed") != (bool(item.get("data_valid")) and all(checks.values())):
        raise ValueError("verdict does not match preregistered criteria")


def _validated_dev(out):
    path = Path(out)/DEV_FILE
    if not path.exists():
        raise ValueError("run dev first")
    dev = json.loads(path.read_text(encoding="utf-8"))
    if dev.get("winner") not in CANDIDATES or dev.get("passed") is not True:
        raise ValueError("no development winner; final is prohibited")
    if (dev.get("spec_hash") != spec_hash()
            or dev.get("dev_hash") != digest({k: v for k, v in dev.items() if k != "dev_hash"})):
        raise ValueError("dev/spec hash mismatch")
    if set(dev.get("results", {})) != set(CANDIDATES) or dev.get("range") != list(DEV_RANGE):
        raise ValueError("dev must compare all four registered candidates on the locked interval")
    for candidate, item in dev["results"].items():
        _validate_result(item, candidate, final=False)
    if dev["winner"] != select_winner(dev["results"]):
        raise ValueError("dev winner manifest was changed")
    current = dependencies()
    required = ("numpy", "pandas") + (() if dev["winner"] == "ML4" else ("lightgbm",))
    if any(dev.get("dependencies", {}).get(k) != current[k] for k in required):
        raise ValueError("dependency versions differ from dev")
    return dev


@contextmanager
def final_reservation(out, dev):
    target = Path(out)/FINAL_FILE
    report = {"status": "running", "passed": False, "dev_hash": dev["dev_hash"], "spec_hash": dev["spec_hash"]}
    with target.open("x", encoding="utf-8") as fh:
        fh.write(v3._json(report)+"\n")
        fh.flush()
        os.fsync(fh.fileno())
        try:
            yield report
        except BaseException as exc:
            report.update(status="aborted", passed=False, error=f"{type(exc).__name__}: {exc}")
            raise
        finally:
            fh.seek(0)
            fh.truncate()
            fh.write(v3._json(report)+"\n")
            fh.flush()
            os.fsync(fh.fileno())


def run_final(out):
    out = Path(out)
    if (out/FINAL_FILE).exists():
        raise FileExistsError("midlarge final already reserved; never rerun")
    dev = _validated_dev(out)
    # Bounded preflight is allowed; no 2019+ data or cache is opened before 'x'.
    with open_panel(out, end=DEV_END) as prefix:
        preflight = build_inputs(prefix, out)
        if preflight["data_hash"] != dev["data_hash"]:
            raise ValueError("development data changed after freezing")
    del preflight
    started = time.perf_counter()
    with final_reservation(out, dev) as report:
        with open_panel(out) as panel:
            report.update(run_stage(panel, out, candidates=(dev["winner"],), final=True))
        report.update(status="complete", winner=dev["winner"], dependencies=dependencies(),
                      passed=report["results"][dev["winner"]]["passed"])
        report["final_hash"] = digest(report)
    print(f"final seconds={time.perf_counter()-started:.2f}, passed={report['passed']}", flush=True)
    return report


def model_template(candidate):
    return {"version": "midlarge_rank_v1", "candidate": candidate, "names": feature_names(candidate),
            "kind": "composite" if candidate == "ML4" else "tree", "hold_days": horizon(candidate),
            "preprocess": {"rank": "midlarge_pool_average_pct_float32", "missing": "NaN",
                           "mv_pct_min": .60, "adv20_min_thousand": 50_000, "adv20_min_periods": 20,
                           "size_residual": "midlarge_PIT_industry_demean_then_log_circ_mv_OLS",
                           "offline_bars": 120, "live_bars": 60, "live_listed_days": 180,
                           "debt_veto_above": 85., "roe_veto_below": 0.,
                           "forecast_days": 90, "live_announcement_days": 30,
                           "top_n": TOP_N, "hold_band": HOLD_BAND, "max_per_industry": MAX_PER_INDUSTRY},
            **({"signs": COMPOSITE_SIGNS.copy(), "min_valid": 5} if candidate == "ML4" else {})}


def _validate_model_doc(doc):
    expected = model_template(doc.get("candidate"))
    if any(doc.get(k) != value for k, value in expected.items()):
        raise ValueError("unsupported midlarge model/preprocessing schema")
    if "model_hash" in doc and doc["model_hash"] != digest({k: v for k, v in doc.items() if k != "model_hash"}):
        raise ValueError("model hash mismatch")


def predict_document(doc, x):
    _validate_model_doc(doc)
    if doc["kind"] != "tree" or not doc.get("trees"):
        raise ValueError("tree document required")
    return tree_model.predict(v3._as_numpy_model(doc), x)


def verified_model_document(booster, batches, candidate):
    dump = booster.dump_model()
    if dump.get("num_tree_per_iteration", 1) != 1 or dump.get("average_output", False):
        raise ValueError("unsupported tree output")
    doc = {**model_template(candidate),
           "trees": [tree_model.flatten_tree(t["tree_structure"]) for t in dump["tree_info"]]}
    native = v3._as_numpy_model(doc)
    error, samples = 0., 0
    for x in batches:
        if not len(x):
            continue
        expected = booster.predict(x, raw_score=True, num_threads=4)
        actual = tree_model.predict(native, x)
        if not np.isfinite(expected).all() or not np.isfinite(actual).all():
            raise ValueError("nonfinite tree predictions")
        error = max(error, float(np.max(np.abs(expected-actual))))
        samples += len(x)
    if not samples or error >= 1e-5:
        raise ValueError(f"tree export verification failed: samples={samples}, error={error}")
    doc["verification"] = {"samples": samples, "max_abs_error": error, "all_eligible_samples": True}
    return doc


def export_model(out, target=None):
    out = Path(out)
    path = out/FINAL_FILE
    if not path.exists():
        raise ValueError("final has not run")
    final = json.loads(path.read_text(encoding="utf-8"))
    if final.get("status") != "complete" or final.get("passed") is not True:
        raise ValueError("only a final-passed model may be exported")
    dev = _validated_dev(out)
    candidate = dev["winner"]
    if (final.get("winner") != candidate or set(final.get("results", {})) != {candidate}
            or final.get("spec_hash") != spec_hash() or final.get("dev_hash") != dev["dev_hash"]
            or final.get("final_hash") != digest({k: v for k, v in final.items() if k != "final_hash"})):
        raise ValueError("final manifest hash mismatch")
    item = final["results"][candidate]
    _validate_result(item, candidate, final=True)
    if not item["passed"]:
        raise ValueError("final criteria did not pass")
    with open_panel(out, end=final["data_end"]) as panel:
        inputs = build_inputs(panel, out)
        if inputs["data_hash"] != final["data_hash"]:
            raise ValueError("final data changed; export refused")
        if candidate == "ML4":
            doc = model_template(candidate)
        else:
            members = inputs["members"]
            ranked = {n: rank_in_pool(inputs["features"][n], members) for n in feature_names(candidate)}
            label = v3.label_returns(panel, horizon(candidate))
            rows = np.flatnonzero(np.array(panel.dates) >= rf.DEV_START)
            rows = rows[rows < len(panel.dates)-horizon(candidate)-1][::rm.TRAIN_STEP]
            x, y, weights = training_arrays(ranked, label, members, rows, candidate)
            booster = fit_model(x, y, weights)
            del x, y, weights
            def batches():
                for begin in range(0, len(panel.dates), 20):
                    subset = slice(begin, begin+20)
                    yield np.stack([ranked[n][subset] for n in feature_names(candidate)], axis=2)[members[subset]]
            doc = verified_model_document(booster, batches(), candidate)
            doc["last_training_label_exit"] = panel.dates[rows[-1]+horizon(candidate)]
        doc.update(trained_until=panel.dates[-1], data_hash=inputs["data_hash"], spec_hash=spec_hash(),
                   dev_hash=dev["dev_hash"], final_hash=final["final_hash"], final_passed=True,
                   dependencies=dependencies())
    doc["model_hash"] = digest(doc)
    target = Path(target) if target is not None else Path(__file__).with_name("midlarge_rank_model.json")
    tmp = target.with_name(target.name+".tmp")
    _write(tmp, doc)
    tmp.replace(target)
    return doc


def _frame(records):
    frame = records.copy() if isinstance(records, pd.DataFrame) else pd.DataFrame(records)
    if "ts_code" not in frame and "symbol" in frame:
        frame = frame.rename(columns={"symbol": "ts_code"})
    return frame


def score_midlarge_live(panel, basic_today, pit_today, industries_today, model_doc):
    """Return code-aligned 1D raw scores; outside the eligible pool is NaN.

    Requires the complete day's registered A-share cross section. Historical basic
    rows are unnecessary. Caller supplies explicitly evaluated 30-day news vetoes
    and disclosed PIT records, including prior quarters for profit acceleration.
    This function never imports LightGBM, accesses files, or mutates the input.
    """
    _validate_model_doc(model_doc)
    if not panel.dates or panel.codes != sorted(set(panel.codes)):
        raise ValueError("live panel must have dates and unique sorted codes")
    basic = _frame(basic_today)
    required = {"ts_code", "trade_date", "list_date", "total_mv", "circ_mv", "turnover_rate_f",
                "pe_ttm", "pb", "major_negative_30d"}
    if not required.issubset(basic.columns):
        raise ValueError(f"basic_today missing required columns: {sorted(required-set(basic.columns))}")
    if basic.ts_code.duplicated().any() or set(basic.ts_code) != set(panel.codes):
        raise ValueError("basic_today must exactly cover the complete panel cross section")
    basic = basic.set_index("ts_code").reindex(panel.codes)
    today = panel.dates[-1]
    if not (basic.trade_date.astype(str).str.replace("-", "", regex=False) == today).all():
        raise ValueError("basic_today dates must equal the decision date; future/stale data forbidden")
    if not basic.major_negative_30d.map(lambda x: isinstance(x, (bool, np.bool_))).all():
        raise ValueError("major_negative_30d requires an explicit Boolean for every stock")
    shape = (len(panel.dates), len(panel.codes))
    arrays = {("daily", n): panel.field("daily", n) for n in rp.FIELDS["daily"]}
    for name in rp.FIELDS["daily_basic"]:
        values = np.full(shape, np.nan, dtype=np.float32)
        if name in basic:
            values[-1] = pd.to_numeric(basic[name], errors="coerce").to_numpy(dtype=np.float32)
        arrays["daily_basic", name] = values
    live = Panel(panel.dates, panel.codes, arrays, panel.st.copy())
    financial = _frame(pit_today)
    records = _bounded_pit(financial.to_dict("records"), today) if not financial.empty else []
    pit = rp.financial_pit_arrays(panel.dates, panel.codes, records)
    valid = valid_bars(live)
    listed = pd.to_datetime(basic.list_date, errors="coerce")
    age = (pd.Timestamp(today)-listed).dt.days.to_numpy()
    base = np.zeros(shape, dtype=bool)
    base[-1] = valid[-1] & (valid.sum(axis=0) >= 60) & (age >= 180) & ~live.st[-1]
    base[-1] &= np.array([bool(rp.A_SHARE.fullmatch(c)) for c in live.codes])
    members, _ = build_pool(live, pit=pit, base=base)
    members[-1] &= ~basic.major_negative_30d.to_numpy(dtype=bool)
    if isinstance(industries_today, dict):
        mapping = industries_today
    else:
        industry = _frame(industries_today)
        if not {"ts_code", "industry"}.issubset(industry.columns) or industry.ts_code.duplicated().any():
            raise ValueError("industries_today requires unique codes and industry")
        mapping = dict(zip(industry.ts_code, industry.industry))
    names = [str(mapping.get(c) or "未知行业") for c in live.codes]
    _, groups = np.unique(names, return_inverse=True)
    industries = np.broadcast_to(groups, shape)
    features = compute_features(live, members, industries, pit)
    if model_doc["kind"] == "composite":
        return composite_scores(features, members)[-1]
    x = np.stack([rank_in_pool(features[n][-1:], members[-1:])[0] for n in model_doc["names"]], axis=1)
    scores = np.full(len(live.codes), np.nan)
    if members[-1].any():
        scores[members[-1]] = predict_document(model_doc, x[members[-1]])
    return scores


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("dev", "final", "export"))
    parser.add_argument("--out", required=True, type=lambda p: Path(p).expanduser())
    args = parser.parse_args(argv)
    report = {"dev": run_dev, "final": run_final, "export": export_model}[args.command](args.out)
    print(json.dumps({k: report.get(k) for k in ("winner", "candidate", "passed", "dev_hash", "final_hash", "model_hash")}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
