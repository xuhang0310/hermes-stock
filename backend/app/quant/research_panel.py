"""研究面板：把 research_data 下载的按日文件拼成“日期 × 股票”的矩阵，只读，按需加载。

全市场 15 年的数据很大，这台机器内存紧，所以矩阵存成 .npy，用内存映射读，用到哪列才占内存。

复权用 close/pre_close 串起来（后复权，第一根 K 线不变），和 tech_signal 同一算法。
后复权的好处是过去的价格不会因为未来的除权而改变，没有未来数据。
"""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np

A_SHARE = re.compile(r"(00\d{4}|30\d{4})\.SZ|(60\d{4}|68\d{4})\.SH")
FIELDS: dict[str, tuple[str, ...]] = {
    "daily": ("open", "high", "low", "close", "pre_close", "vol", "amount"),
    "daily_basic": ("turnover_rate_f", "volume_ratio", "pe_ttm", "pb", "total_mv", "circ_mv"),
    "moneyflow": ("buy_lg_amount", "sell_lg_amount", "buy_elg_amount", "sell_elg_amount", "net_mf_amount"),
    "stk_limit": ("up_limit", "down_limit"),
    "cyq_perf": ("cost_5pct", "cost_50pct", "cost_95pct", "weight_avg", "winner_rate"),
}
MIN_LISTED_BARS = 120
_STEP_RANGE = (0.1, 10.0)
PIT_FIELDS = {"fina_pit": ("roe", "grossprofit_margin", "debt_to_assets", "ocf_yoy", "profit_accel"),
              "forecast_pit": ("bad_shock",)}


def _read_day(path: Path) -> tuple[list[str], list[list[str]]]:
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        header, *rows = fh.read().split("\n")
    return header.split("\t"), [row.split("\t") for row in rows if row]


def _save_atomic(path: Path, array: np.ndarray) -> None:
    """先写临时文件再改名，进程被杀不会留下半个文件。"""
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "wb") as fh:
        np.save(fh, array)
    os.replace(tmp, path)


def build_cache(out: Path, *, end: str | None = None) -> Path:
    """把按日文件拼成矩阵。只重建文件数变了的数据集，所以可以边下载边用，下完再跑一次就补齐。"""
    cache = out / "_cache"
    if end is not None:
        cache /= f"panel_until_{end}"
    cache.mkdir(parents=True, exist_ok=True)
    files = {dataset: sorted(path for path in (out / dataset).glob("*.tsv.gz")
                             if end is None or path.name[:8] <= end) for dataset in FIELDS}
    day_files = files["daily"]
    dates = [path.name[:8] for path in day_files]
    manifest = cache / "manifest.json"
    saved = json.loads(manifest.read_text()) if manifest.exists() else {}
    counts = {dataset: len(paths) for dataset, paths in files.items()}
    same_days = saved.get("dates") == dates
    if same_days and saved.get("counts") == counts:
        _build_pit_cache(out, cache, dates, saved["codes"], end=end)
        return cache

    if same_days:
        codes = saved["codes"]
    else:
        codes_set: set[str] = set()
        for path in day_files:
            _, rows = _read_day(path)
            codes_set.update(row[0] for row in rows if A_SHARE.fullmatch(row[0]))
        codes = sorted(codes_set)
    column = {code: j for j, code in enumerate(codes)}
    row_of = {day: i for i, day in enumerate(dates)}
    for dataset, names in FIELDS.items():
        if same_days and saved.get("counts", {}).get(dataset) == counts[dataset]:
            continue
        arrays = {name: np.full((len(dates), len(codes)), np.nan, dtype=np.float32) for name in names}
        for path in files[dataset]:
            i = row_of.get(path.name[:8])
            if i is None:
                continue
            header, rows = _read_day(path)
            position = {name: header.index(name) for name in names if name in header}
            for row in rows:
                j = column.get(row[0])
                if j is None:
                    continue
                for name, k in position.items():
                    if k < len(row) and row[k]:
                        arrays[name][i, j] = float(row[k])
        for name, array in arrays.items():
            _save_atomic(cache / f"{dataset}.{name}.npy", array)
        del arrays
    tmp = manifest.with_name(manifest.name + ".tmp")
    tmp.write_text(json.dumps({"dates": dates, "codes": codes, "counts": counts}))
    os.replace(tmp, manifest)
    _build_pit_cache(out, cache, dates, codes, end=end)
    return cache


def _number(value: object) -> float:
    try:
        number = float(value)
        return number if np.isfinite(number) else float("nan")
    except (ValueError, TypeError):
        return float("nan")


def financial_pit_arrays(dates: list[str], codes: list[str], records: list[dict]) -> dict[str, np.ndarray]:
    """按披露时间推进，最新报告按 (end_date, ann_date) 选择；缺数据保持 NaN。"""
    arrays = {name: np.full((len(dates), len(codes)), np.nan, dtype=np.float32) for name in PIT_FIELDS["fina_pit"]}
    if not dates:
        return arrays
    by_symbol: dict[str, list[dict]] = defaultdict(list)
    for record in records:
        if record.get("ann_date") and record.get("end_date") and record["ann_date"] <= dates[-1]:
            by_symbol[record.get("ts_code", record.get("symbol"))].append(record)
    date_array = np.array(dates)
    for j, code in enumerate(codes):
        disclosed: dict[str, dict] = {}
        events = sorted(by_symbol[code], key=lambda item: (item["ann_date"], item["end_date"]))
        for k, record in enumerate(events):
            ann = record["ann_date"]
            # Acceleration is fixed using only the older reports disclosed by this announcement.
            prior_ends = [period for period in disclosed if period < record["end_date"]]
            prior = disclosed[max(prior_ends)] if prior_ends else {}
            def growth(item: dict) -> float:
                q = _number(item.get("q_profit_yoy"))
                return q if np.isfinite(q) else _number(item.get("netprofit_yoy"))
            current = {**record, "profit_accel": growth(record)-growth(prior)}
            disclosed[record["end_date"]] = current
            latest = disclosed[max(disclosed)]
            begin = int(np.searchsorted(date_array, ann))
            finish = int(np.searchsorted(date_array, events[k+1]["ann_date"])) if k+1 < len(events) else len(dates)
            for name in arrays:
                arrays[name][begin:finish, j] = _number(latest.get(name))
    return arrays


def forecast_pit_array(dates: list[str], codes: list[str], records: list[dict]) -> np.ndarray:
    """最新已披露预告的首亏/续亏状态，只在其披露后 90 个日历日内有效。"""
    result = np.full((len(dates), len(codes)), np.nan, dtype=np.float32)
    if not dates:
        return result
    by_symbol: dict[str, list[dict]] = defaultdict(list)
    for record in records:
        if record.get("ann_date") and record.get("end_date") and record["ann_date"] <= dates[-1]:
            by_symbol[record.get("ts_code", record.get("symbol"))].append(record)
    day_array = np.array(dates)
    for j, code in enumerate(codes):
        latest = None
        events = sorted(by_symbol[code], key=lambda item: (item["ann_date"], item["end_date"]))
        for k, record in enumerate(events):
            if latest is None or (record["end_date"], record["ann_date"]) >= (latest["end_date"], latest["ann_date"]):
                latest = record
            begin = int(np.searchsorted(day_array, record["ann_date"]))
            finish = int(np.searchsorted(day_array, events[k+1]["ann_date"])) if k+1 < len(events) else len(dates)
            result[begin:finish, j] = 0.0
            if latest.get("type") in {"首亏", "续亏"}:
                expires = (datetime.strptime(latest["ann_date"], "%Y%m%d") + timedelta(days=90)).strftime("%Y%m%d")
                expiry_row = int(np.searchsorted(day_array, expires, side="right"))
                result[begin:min(finish, expiry_row), j] = 1.0
    return result


def _build_pit_cache(out: Path, cache: Path, dates: list[str], codes: list[str], *, end: str | None) -> None:
    """季频文件可被补齐或修订；按文件大小、mtime 和面板轴失效，不能只数文件。"""
    sources = {key: sorted((out / key).glob("*.tsv.gz")) for key in ("fina_indicator_vip", "forecast_vip")}
    signature = {"version": 2, "dates": dates, "codes": codes, "end": end,
                 "files": {key: [(p.name, p.stat().st_size, p.stat().st_mtime_ns) for p in paths]
                           for key, paths in sources.items()}}
    manifest = cache / "pit_manifest.json"
    encoded = json.dumps(signature, sort_keys=True)
    if manifest.exists() and manifest.read_text(encoding="utf-8") == encoded:
        return
    generation = cache / ("pit_" + hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:16])
    generation.mkdir(parents=True, exist_ok=True)
    def read_records(key: str) -> list[dict]:
        records = []
        for path in sources[key]:
            # Financial periods later than the cutoff cannot yet be disclosed. Forecasts can.
            if key == "fina_indicator_vip" and end and path.name[:8].isdigit() and path.name[:8] > end:
                continue
            header, rows = _read_day(path)
            for row in rows:
                rec = dict(zip(header, row))
                ann = rec.get("ann_date", "")
                if re.fullmatch(r"\d{8}", ann) and (end is None or ann <= end):
                    records.append(rec)
        return records
    financial = financial_pit_arrays(dates, codes, read_records("fina_indicator_vip"))
    for name, values in financial.items():
        _save_atomic(generation / f"fina_pit.{name}.npy", values)
    del financial
    _save_atomic(generation / "forecast_pit.bad_shock.npy", forecast_pit_array(dates, codes, read_records("forecast_vip")))
    tmp = manifest.with_suffix(".tmp")
    tmp.write_text(encoded, encoding="utf-8")
    os.replace(tmp, manifest)


def st_matrix(out: Path, dates: list[str], codes: list[str]) -> np.ndarray:
    """某天某只股票是不是 ST：按当时的名字判断，没有未来数据。"""
    column = {code: j for j, code in enumerate(codes)}
    array = np.zeros((len(dates), len(codes)), dtype=bool)
    date_array = np.array(dates)
    path = out / "namechange.tsv.gz"
    if not path.exists():
        return array
    header, rows = _read_day(path)
    code_at, name_at, start_at, end_at = (header.index(key) for key in ("ts_code", "name", "start_date", "end_date"))
    for row in rows:
        row = row + [""] * (len(header) - len(row))
        j = column.get(row[code_at])
        if j is None or "ST" not in row[name_at].upper():
            continue
        start_i = int(np.searchsorted(date_array, row[start_at] or dates[0]))
        end_i = int(np.searchsorted(date_array, row[end_at], side="right")) if row[end_at] else len(dates)
        array[start_i:end_i, j] = True
    return array


def industry_pit_matrix(out: Path, dates: list[str], codes: list[str]) -> tuple[np.ndarray, list[str], str]:
    """V3 date intervals; end is exclusive, unknown is a single capped bucket."""
    path = out / "sw_industry_pit.tsv.gz"
    shape = (len(dates), len(codes))
    matrix = np.zeros(shape, dtype=np.int16)
    if not dates:
        return matrix, ["未知行业"], "sw_industry_pit" if path.exists() else "static_fallback"
    col = {code: j for j, code in enumerate(codes)}
    if path.exists():
        header, rows = _read_day(path)
        records = [dict(zip(header, row)) for row in rows]
        records = [r for r in records if r.get("ts_code") in col and
                   re.fullmatch(r"\d{8}", r.get("in_date", "")) and r["in_date"] <= dates[-1]]
        names = ["未知行业", *sorted({r.get("l1_name", "").strip() for r in records} - {"", "未知行业"})]
        encode = {name: j for j, name in enumerate(names)}
        # Old intervals first; newest wins. For ties the lexically smallest code wins last.
        records.sort(key=lambda r: (r.get("l1_code", ""), r.get("l1_name", "")), reverse=True)
        records.sort(key=lambda r: r["in_date"])
        axis = np.array(dates)
        for r in records:
            start = np.searchsorted(axis, r["in_date"])
            stop = np.searchsorted(axis, r["out_date"]) if r.get("out_date") else len(dates)
            matrix[start:stop, col[r["ts_code"]]] = encode.get(r.get("l1_name", "").strip(), 0)
        return matrix, names, "sw_industry_pit"
    static = {}
    for path in sorted(out.glob("stock_basic_*.tsv.gz")):
        header, rows = _read_day(path)
        for row in rows:
            r = dict(zip(header, row))
            if r.get("ts_code") in col:
                static[r["ts_code"]] = r.get("industry", "").strip() or "未知行业"
    names = ["未知行业", *sorted(set(static.values()) - {"未知行业"})]
    encode = {name: j for j, name in enumerate(names)}
    matrix[:] = [encode.get(static.get(code), 0) for code in codes]
    return matrix, names, "static_fallback"


def read_pit_records(out: Path, dataset: str, end: str) -> list[dict]:
    """Filter mixed-period files at disclosure, before any PIT calculation or hash."""
    unique = {}
    for path in sorted((out / dataset).glob("*.tsv.gz")):
        if dataset != "forecast_vip" and path.name[:8].isdigit() and path.name[:8] > end:
            continue
        header, rows = _read_day(path)
        for row in rows:
            record = dict(zip(header, row))
            ann = max(record.get("ann_date", ""), record.get("f_ann_date", ""))
            if re.fullmatch(r"\d{8}", ann) and ann <= end:
                record["ann_date"] = ann
                unique[json.dumps(record, sort_keys=True, ensure_ascii=False)] = record
    return [unique[key] for key in sorted(unique)]


def v3_financial_arrays(dates: list[str], codes: list[str], financial: list[dict], forecasts: list[dict]) -> dict[str, np.ndarray]:
    """Strict adjacent single-quarter growth and same-period forecast revisions.

    Iterate sparse disclosure events, filling date slices (never stock-day loops).
    Late older-quarter revisions recompute the latest adjacent pair from then on.
    """
    names = ("pit_q_profit_accel", "pit_forecast_revision")
    result = {name: np.full((len(dates), len(codes)), np.nan, dtype=np.float32) for name in names}
    if not dates:
        return result
    axis = np.array(dates)
    quarters = ("0331", "0630", "0930", "1231")
    def previous(period):
        if len(period) != 8 or period[4:] not in quarters:
            return ""
        q = quarters.index(period[4:])
        return f"{int(period[:4])-(q == 0):04d}{quarters[(q-1) % 4]}"
    for records, name in ((financial, names[0]), (forecasts, names[1])):
        by_code = defaultdict(list)
        for record in records:
            ann = max(str(record.get("ann_date", "")), str(record.get("f_ann_date", "")))
            if re.fullmatch(r"\d{8}", ann) and ann <= dates[-1] and record.get("end_date"):
                by_code[record.get("ts_code")].append({**record, "ann_date": ann})
        for j, code in enumerate(codes):
            # A source can contain conflicting same-announcement versions. Choose
            # one deterministically BEFORE comparing with the previous date;
            # never treat two same-day rows as successive public announcements.
            versions = {}
            for r in sorted(by_code[code], key=lambda r: json.dumps(r, sort_keys=True)):
                versions[(r["ann_date"], r["end_date"])] = r
            events = sorted(versions.values(), key=lambda r: (r["ann_date"], r["end_date"]))
            disclosed = {}
            revisions = {}
            for k, record in enumerate(events):
                period, ann = record["end_date"], record["ann_date"]
                if name == names[1]:
                    prior = disclosed.get(period, {})
                    new = (_number(record.get("net_profit_min")) + _number(record.get("net_profit_max"))) / 2
                    old = (_number(prior.get("net_profit_min")) + _number(prior.get("net_profit_max"))) / 2
                    last = _number(record.get("last_parent_net"))
                    denom = max(abs(old), abs(last)) if np.isfinite(old) and np.isfinite(last) else np.nan
                    revisions[period] = ((new-old)/denom if denom > 0 and prior.get("ann_date", ann) < ann else np.nan)
                disclosed[period] = record
                latest_period = max(disclosed)
                if name == names[0]:
                    value = (_number(disclosed[latest_period].get("q_profit_yoy")) -
                             _number(disclosed.get(previous(latest_period), {}).get("q_profit_yoy")))
                else:
                    value = revisions[latest_period]
                begin = np.searchsorted(axis, ann)
                stop = np.searchsorted(axis, events[k+1]["ann_date"]) if k+1 < len(events) else len(dates)
                result[name][begin:stop, j] = value
    return result


class Panel:
    """日期 × 股票的只读矩阵。测试可以直接传数组，不用文件。"""

    def __init__(self, dates: list[str], codes: list[str], arrays: dict[tuple[str, str], np.ndarray], st: np.ndarray | None = None, *, min_listed: int = MIN_LISTED_BARS) -> None:
        self.min_listed = min_listed
        self.dates = list(dates)
        self.codes = list(codes)
        self._arrays = arrays
        self._st = st if st is not None else np.zeros((len(dates), len(codes)), dtype=bool)
        self._cache_dir: Path | None = None
        self._pit_cache_dir: Path | None = None
        self._derived: dict[str, np.ndarray] = {}

    @classmethod
    def open(cls, out: Path, *, end: str | None = None) -> "Panel":
        """end 之后的行直接不读：开发阶段从物理上碰不到验证数据，内存也省一半。"""
        cache = build_cache(out, end=end)
        manifest = json.loads((cache / "manifest.json").read_text())
        dates = [day for day in manifest["dates"] if end is None or day <= end]
        panel = cls(dates, manifest["codes"], {})
        panel._cache_dir = cache
        signature = (cache / "pit_manifest.json").read_text(encoding="utf-8")
        panel._pit_cache_dir = cache / ("pit_" + hashlib.sha256(signature.encode("utf-8")).hexdigest()[:16])
        panel._st = st_matrix(out, dates, panel.codes)
        return panel

    def field(self, dataset: str, name: str) -> np.ndarray:
        key = (dataset, name)
        if key not in self._arrays:
            folder = self._pit_cache_dir if dataset in PIT_FIELDS else self._cache_dir
            if folder is None or (dataset in PIT_FIELDS and not (folder / f"{dataset}.{name}.npy").exists()):
                return np.full((len(self.dates), len(self.codes)), np.nan, dtype=np.float32)
            self._arrays[key] = np.load(folder / f"{dataset}.{name}.npy", mmap_mode="r")[: len(self.dates)]
        return self._arrays[key]

    @property
    def st(self) -> np.ndarray:
        return self._st

    @property
    def traded(self) -> np.ndarray:
        if "traded" not in self._derived:
            close = self.field("daily", "close")
            self._derived["traded"] = ~np.isnan(close) & (close > 0)
        return self._derived["traded"]

    @property
    def factor(self) -> np.ndarray:
        """后复权因子：今天的价格乘它，就和第一根 K 线可比。"""
        if "factor" not in self._derived:
            close = np.asarray(self.field("daily", "close"), dtype=np.float64)
            pre_close = np.asarray(self.field("daily", "pre_close"), dtype=np.float64)
            last = np.full(close.shape[1], np.nan)
            factor = np.ones_like(close)
            running = np.ones(close.shape[1])
            for i in range(close.shape[0]):
                with np.errstate(divide="ignore", invalid="ignore"):
                    step = last / pre_close[i]
                usable = (step >= _STEP_RANGE[0]) & (step <= _STEP_RANGE[1])
                running = np.where(usable, running * step, running)
                factor[i] = running
                last = np.where(np.isnan(close[i]), last, close[i])
            self._derived["factor"] = factor
        return self._derived["factor"]

    def adjusted(self, name: str) -> np.ndarray:
        """复权后的开高低收。没有成交的日子是 NaN。"""
        key = f"adj_{name}"
        if key not in self._derived:
            self._derived[key] = np.asarray(self.field("daily", name), dtype=np.float64) * self.factor
        return self._derived[key]

    @property
    def adj_close_filled(self) -> np.ndarray:
        """停牌日沿用上一个收盘价。"""
        if "adj_close_filled" not in self._derived:
            filled = self.adjusted("close").copy()
            for i in range(1, filled.shape[0]):
                missing = np.isnan(filled[i])
                filled[i, missing] = filled[i - 1, missing]
            self._derived["adj_close_filled"] = filled
        return self._derived["adj_close_filled"]

    @property
    def listed_bars(self) -> np.ndarray:
        if "listed" not in self._derived:
            self._derived["listed"] = np.cumsum(self.traded, axis=0)
        return self._derived["listed"]

    @property
    def one_price(self) -> np.ndarray:
        """全天一个价，一字板。"""
        if "one_price" not in self._derived:
            high, low = self.field("daily", "high"), self.field("daily", "low")
            self._derived["one_price"] = np.abs(np.asarray(high) - np.asarray(low)) < 1e-6
        return self._derived["one_price"]

    @property
    def universe(self) -> np.ndarray:
        """当天可以进入研究的股票：有成交、上市满 120 根、不是 ST。"""
        if "universe" not in self._derived:
            amount = np.asarray(self.field("daily", "amount"))
            with np.errstate(invalid="ignore"):
                self._derived["universe"] = self.traded & (self.listed_bars >= self.min_listed) & ~self.st & (amount > 0)
        return self._derived["universe"]
