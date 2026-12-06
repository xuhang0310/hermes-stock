"""二期研究挑战者（未验证）。标准于 2026-12-06 登记于 docs/quant-selection-v2-plan.md。

dev 仅使用截至 2018 年的数据；final 必须通过 dev，结果路径一旦存在即拒绝重跑。
export 仅在 final 通过后可用，不自动升级线上策略的验证状态。
"""
from __future__ import annotations

import argparse
import json
import math
from collections import Counter
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

import numpy as np

from backend.app.quant import research_features as rf
from backend.app.quant import research_models as rm
from backend.app.quant import research_selection as rs
from backend.app.quant import tree_model
from backend.app.quant.research_panel import Panel, _read_day

# 2026-12-06 事前契约，独立于一代，禁止根据结果调参。
TOP_N = 30
MAX_PER_INDUSTRY = 4
EXTRA_FEATURES = ("limit_hits_20",)
PIT_NAMES = tuple(feature.name for feature in rf.PIT_FEATURES)
SPEC_DATE = "2026-12-06"


def quality_veto(panel: Panel) -> np.ndarray:
    debt = panel.field("fina_pit", "debt_to_assets")
    roe = panel.field("fina_pit", "roe")
    shock = panel.field("forecast_pit", "bad_shock")
    return (np.isfinite(debt) & np.isfinite(roe) & (debt > 85.0) & (roe < 0)) | (shock > 0)


def load_industries(out: Path) -> dict[str, str]:
    """沿用研究目录的基础行业；缺分类不设上限，来源写入研究结果。"""
    result: dict[str, str] = {}
    for path in sorted(out.glob("stock_basic_*.tsv.gz")):
        header, rows = _read_day(path)
        for row in rows:
            item = dict(zip(header, row))
            if item.get("ts_code") and item.get("industry"):
                result[item["ts_code"]] = item["industry"].strip()
    return result


def _rebalance(
    panel: Panel, day: int, score: np.ndarray, shares: dict[int, float], cash: float,
    top_n: int, band: float, costs: rs.Costs, industries: dict[str, str], max_per_industry: int,
) -> tuple[float, float]:
    price = panel.adjusted("open")[day]
    traded = panel.traded[day] & (panel.field("daily", "amount")[day] > 0) & np.isfinite(price) & (price > 0)
    locked = panel.one_price[day]
    down = locked & (panel.field("daily", "close")[day] < panel.field("daily", "pre_close")[day])
    order = np.flatnonzero(np.isfinite(score))
    order = order[np.argsort(-score[order], kind="stable")].tolist()
    rank_of = {stock: pos for pos, stock in enumerate(order)}

    def industry(stock: int) -> str:
        value = (industries.get(panel.codes[stock]) or "").strip()
        return "" if value in {"未分类", "未知"} else value

    # 无法退出的标的仍占席位与行业名额。其余已有成员按排名检查缓冲带和行业上限。
    stuck = {stock for stock in shares if not traded[stock] or down[stock]}
    counts = Counter(industry(stock) for stock in stuck if industry(stock))
    sold = 0.0
    for stock in sorted(set(shares)-stuck, key=lambda stk: (rank_of.get(stk, math.inf), stk)):
        group = industry(stock)
        within_cap = not group or max_per_industry <= 0 or counts[group] < max_per_industry
        if rank_of.get(stock, math.inf) < band*top_n and within_cap:
            if group:
                counts[group] += 1
            continue
        proceeds = shares.pop(stock)*float(price[stock])
        sold += proceeds
        cash += proceeds*(1-costs.sell)
    slots = top_n-len(shares)
    if slots <= 0 or cash <= 0:
        return cash, sold
    budget = cash/slots
    for stock in order:
        if slots <= 0:
            break
        group = industry(stock)
        if stock in shares or not traded[stock] or locked[stock]:
            continue
        if group and max_per_industry > 0 and counts[group] >= max_per_industry:
            continue
        shares[stock] = budget/(float(price[stock])*(1+costs.buy))
        cash -= budget
        slots -= 1
        if group:
            counts[group] += 1
    return cash, sold


def simulate(
    panel: Panel, scores: np.ndarray, *, industries: dict[str, str], start: str, end: str,
    top_n: int = TOP_N, max_per_industry: int = MAX_PER_INDUSTRY, offset: int = 0,
    hold_days: int = rs.HOLD_DAYS, band: float = rs.HOLD_BAND, costs: rs.Costs = rs.BASE_COSTS,
) -> dict[str, Any]:
    """T 日排名，T+1 开盘模拟；成交受限时顺延排名，未退出成员继续占位。"""
    dates = np.array(panel.dates)
    rows = np.flatnonzero((dates >= start) & (dates <= end))
    decisions = set(rows[offset::hold_days].tolist())
    shares: dict[int, float] = {}
    cash, sold_total = 1.0, 0.0
    pending = None
    nav = np.empty(len(rows))
    close = panel.adj_close_filled
    for k, day in enumerate(rows.tolist()):
        if pending is not None:
            cash, sold = _rebalance(panel, day, pending, shares, cash, top_n, band, costs, industries, max_per_industry)
            sold_total += sold
            pending = None
        nav[k] = cash + sum(qty*float(close[day, stock]) for stock, qty in shares.items())
        if day in decisions and k+1 < len(rows):
            pending = np.asarray(scores[day], dtype=float)
    return {"dates": dates[rows], "nav": nav, "sold": sold_total, "holdings": len(shares),
            "final_symbols": [panel.codes[stock] for stock in sorted(shares)]}


def evaluate(panel: Panel, scores: np.ndarray, bench: np.ndarray, *, industries: dict[str, str],
             start: str, end: str, max_per_industry: int) -> dict[str, Any]:
    def one(offset: int, costs: rs.Costs) -> dict[str, Any]:
        run = simulate(panel, scores, industries=industries, start=start, end=end,
                       max_per_industry=max_per_industry, offset=offset, costs=costs)
        stats = rs.metrics(run["dates"], run["nav"], bench, run["sold"])
        stats["excess_drawdown"] = rs._drawdown(run["nav"]/bench)
        return stats
    runs = [one(offset, rs.BASE_COSTS) for offset in range(rs.HOLD_DAYS)]
    stress = [one(offset, rs.STRESS_COSTS) for offset in range(rs.HOLD_DAYS)]
    return {**rs.summarize(runs, stress),
            "excess_drawdown": float(np.median([r["excess_drawdown"] for r in runs])),
            "offsets": runs, "stress_offsets": stress}


def dev_criteria(item: dict[str, Any], baseline: dict[str, Any]) -> dict[str, bool]:
    return {
        "annual_excess_ge_5pct": item["excess"] >= .05,
        "information_ratio_ge_050": item["information_ratio"] >= .50,
        "three_of_four_years_ahead": item["years"] == 4 and item["years_ahead"] >= 3,
        "worst_offset_positive": item["worst_start_excess"] > 0,
        "double_cost_excess_positive": item["stress_excess"] > 0,
        "risk_adjustment": (item["excess_drawdown"] >= baseline["excess_drawdown"]-.01-1e-12
                            or (item["sharpe"] >= baseline["sharpe"]-.02-1e-12
                                and item["drawdown"] > baseline["drawdown"])),
    }


def final_criteria(item: dict[str, Any]) -> dict[str, bool]:
    return {
        "annual_excess_ge_3pct": item["excess"] >= .03,
        "information_ratio_ge_050": item["information_ratio"] >= .50,
        "sixty_percent_years_ahead": item["years"] > 0 and item["years_ahead"] >= .60*item["years"],
        "drawdown_within_350bp_of_benchmark": item["drawdown"] >= item["bench_drawdown"]-.035-1e-12,
        "worst_offset_positive": item["worst_start_excess"] > 0,
        "double_cost_excess_positive": item["stress_excess"] > 0,
    }


def dev_passes(item: dict[str, Any], baseline: dict[str, Any]) -> bool:
    return all(dev_criteria(item, baseline).values())


def final_passes(item: dict[str, Any]) -> bool:
    return all(final_criteria(item).values())


def select_features(panel: Panel, out: Path | None = None) -> dict[str, Any]:
    """仅开发区间检验可选 PIT 特征；低覆盖不判定，不改一代的固定特征名单。"""
    if not panel.dates or panel.dates[-1] > rf.DEV_END:
        raise ValueError("二期特征检验只允许截至 20181231 的面板")
    days = np.array(panel.dates)
    rows = np.flatnonzero((days >= rf.DEV_START) & (days <= rf.DEV_END))
    fixed = [*rm.RANK_MODEL_FEATURES, *EXTRA_FEATURES]
    features = rf.compute_all(panel, out, rows=rows, names=[*fixed, *PIT_NAMES])
    label = rf.forward_return(panel, rm.HORIZON, last_exit_date=rf.DEV_END)
    stats, pending = {}, []
    for name in PIT_NAMES:
        if rf.coverage(features[name], rows) < rf.MIN_COVERAGE:
            pending.append(name)
            continue
        ic = rf.feature_ic(panel, features[name], label, rows)
        if ic.empty or not np.isfinite(ic.to_numpy()).any():
            pending.append(name)
            continue
        stats[name] = rf.summarize_ic(ic)
    passed = sorted((name for name, item in stats.items()
                     if rf.passes(item) and item["years"] >= 7 and item["years_agree"] >= 5),
                    key=lambda name: (-abs(stats[name]["icir"]), name))
    selected, duplicates = list(fixed), {}
    for name in passed:
        twin = next((other for other in selected if abs(rf.cross_section_corr(
            features[name], features[other], panel.universe, rows[::20])) > rf.MAX_FEATURE_CORR), None)
        if twin:
            duplicates[name] = twin
        else:
            selected.append(name)
    return {"names": selected, "stats": stats, "data_pending": pending, "dropped_as_duplicate": duplicates}


def compare(panel: Panel, baseline_scores: np.ndarray, candidate_scores: np.ndarray, *,
            industries: dict[str, str], start: str, end: str) -> dict[str, Any]:
    members = rs.pool(panel)
    bench = rs.benchmark_nav(panel, members, start, end)
    baseline = np.where(members, baseline_scores, np.nan)
    constrained = np.where(members & ~quality_veto(panel), candidate_scores, np.nan)
    return {
        "v1_baseline": evaluate(panel, baseline, bench, industries=industries, start=start, end=end, max_per_industry=0),
        "v2_constrained": evaluate(panel, constrained, bench, industries=industries, start=start, end=end, max_per_industry=MAX_PER_INDUSTRY),
    }


def run_stage(panel: Panel, out: Path, names: list[str], *, first_year: int, end: str) -> dict[str, Any]:
    if not panel.dates or not any(f"{first_year}0101" <= day <= end for day in panel.dates):
        raise ValueError("研究区间没有行情数据")
    rows = np.flatnonzero(np.array(panel.dates) >= rf.DEV_START)
    features = rf.compute_all(panel, out, rows=rows, names=names)
    label = rf.forward_return(panel, rm.HORIZON, last_exit_date=end)
    baseline = rs.model_scores(panel, features, label, first_year=first_year, end=end)
    candidate = rs.model_scores(panel, features, label, first_year=first_year, end=end, names=tuple(names))
    return compare(panel, baseline, candidate, industries=load_industries(out), start=f"{first_year}0101", end=end)


def _write_report(path: Path, report: dict[str, Any]) -> None:
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")


def run_dev(out: Path) -> dict[str, Any]:
    panel = Panel.open(out, end=rf.DEV_END)
    selection = select_features(panel, out)
    results = run_stage(panel, out, selection["names"], first_year=2015, end=rf.DEV_END)
    checks = dev_criteria(results["v2_constrained"], results["v1_baseline"])
    report = {"stage": "dev", "spec_date": SPEC_DATE, "start": "20150101", "end": rf.DEV_END,
              "feature_selection": selection, "results": results, "criteria": checks, "passed": all(checks.values()),
              "industry_source": "stock_basic_*.tsv.gz（静态行业分类，非历史行业变更序列）"}
    _write_report(out / "selection_v2_dev.json", report)
    return report


@contextmanager
def final_reservation(out: Path, prefix: str) -> Iterator[tuple[dict[str, Any], Path]]:
    """在任何读行情之前检查并独占结果路径；运行中断也不允许隐式重跑。"""
    target = out / f"{prefix}_final.json"
    if target.exists():
        raise FileExistsError(f"{target.name} 已存在，拒绝重跑 final")
    source = out / f"{prefix}_dev.json"
    if not source.exists():
        raise ValueError("必须先完成 dev 并通过全部标准")
    dev = json.loads(source.read_text(encoding="utf-8"))
    if dev.get("passed") is not True:
        raise ValueError("dev 未通过，禁止运行 final")
    with target.open("x", encoding="utf-8") as fh:
        json.dump({"status": "running", "passed": False, "spec_date": SPEC_DATE}, fh)
    try:
        yield dev, target
    except BaseException as exc:
        _write_report(target, {"status": "failed", "passed": False, "error": str(exc), "spec_date": SPEC_DATE})
        raise


def run_final(out: Path) -> dict[str, Any]:
    with final_reservation(out, "selection_v2") as (dev, target):
        names = dev["feature_selection"]["names"]
        panel = Panel.open(out)
        end = panel.dates[-1] if panel.dates else ""
        results = run_stage(panel, out, names, first_year=2019, end=end)
        checks = final_criteria(results["v2_constrained"])
        report = {"stage": "final", "spec_date": SPEC_DATE, "start": "20190101", "end": end,
                  "feature_selection": dev["feature_selection"], "results": results,
                  "criteria": checks, "passed": all(checks.values())}
        _write_report(target, report)
    return report


def write_verified_model(booster: Any, x: np.ndarray, names: list[str], target: Path, *, trained_until: str) -> dict[str, Any]:
    """逐条核对每个训练样本，误差严格小于 1e-5 后才替换导出文件。"""
    document = {"names": names, "trained_until": trained_until, "horizon": rm.HORIZON,
                "trees": [tree_model.flatten_tree(tree["tree_structure"]) for tree in booster.dump_model()["tree_info"]]}
    tmp = target.with_name(target.name+".tmp")
    try:
        _write_report(tmp, document)
        loaded = tree_model.load_model(tmp)
        maximum = 0.0
        if not len(x):
            raise ValueError("没有可校验的样本")
        for start in range(0, len(x), 50000):
            batch = x[start:start+50000]
            delta = np.abs(booster.predict(batch)-tree_model.predict(loaded, batch))
            if not np.isfinite(delta).all() or np.any(delta >= 1e-5):
                raise ValueError("树推理逐条校验未满足误差 < 1e-5")
            maximum = max(maximum, float(delta.max()))
        tmp.replace(target)
    finally:
        tmp.unlink(missing_ok=True)
    return {"rows": len(x), "max_difference": maximum, "trees": len(document["trees"]), "target": str(target)}


def export_model(out: Path, *, target: Path | None = None) -> dict[str, Any]:
    report_path = out / "selection_v2_final.json"
    if not report_path.exists():
        raise ValueError("final 通过后才能导出二期模型")
    report = json.loads(report_path.read_text(encoding="utf-8"))
    if report.get("passed") is not True:
        raise ValueError("final 未通过，禁止导出二期模型")
    names = report["feature_selection"]["names"]
    panel = Panel.open(out)
    last = panel.dates[-1]
    rows = np.flatnonzero(np.array(panel.dates) >= rf.DEV_START)[::rm.TRAIN_STEP]
    features = rf.compute_all(panel, out, rows=rows, names=names)
    label = rf.forward_return(panel, rm.HORIZON, last_exit_date=last)
    x, y = rm.assemble(features, names, rows), rm.target_rank(label, rows)
    mask = panel.universe[rows] & np.isfinite(y)
    train_x, train_y = x[mask], y[mask]
    booster = rm._fit(train_x, train_y, "regression")
    return write_verified_model(booster, train_x, names, target or Path(__file__).with_name("rank_model_v2.json"), trained_until=last)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="二期行业分散与 PIT 排雷研究（未验证挑战者）")
    parser.add_argument("stage", choices=("dev", "final", "export"))
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args(argv)
    report = {"dev": run_dev, "final": run_final, "export": export_model}[args.stage](args.out.expanduser())
    print(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
