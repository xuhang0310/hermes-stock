"""V3 contract tests: generated panels only; run with .collab/offline_guard."""
from __future__ import annotations

import gc
import importlib
import importlib.util
import json
import tempfile
import unittest
from contextlib import contextmanager, nullcontext
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pandas as pd

from backend.app.quant import research_panel as rp, research_data as rd
from tests.test_research_selection_v2 import write_table


HAS_LIGHTGBM = importlib.util.find_spec("lightgbm") is not None


def synthetic_panel(start="2012-01-02", end="2019-02-01", stocks=40):
    dates = pd.bdate_range(start, end).strftime("%Y%m%d").tolist()
    rng = np.random.default_rng(91)
    n = len(dates)
    returns = rng.normal(.0002, .018, (n, stocks))
    close = 20 * np.exp(np.cumsum(returns, axis=0))
    pre = np.vstack([close[:1], close[:-1]])
    arrays = {("daily", k): v for k, v in {
        "close": close, "pre_close": pre, "open": pre * np.exp(returns / 3),
        "high": np.maximum(pre, close) * 1.01, "low": np.minimum(pre, close) * .99,
        "vol": rng.uniform(1e5, 3e5, close.shape),
        "amount": rng.uniform(1e5, 3e5, close.shape),
    }.items()}
    arrays.update({("daily_basic", "circ_mv"): np.broadcast_to(np.arange(stocks)*1e4+1e5, close.shape).copy(),
                   ("daily_basic", "total_mv"): np.full(close.shape, 1e6),
                   ("daily_basic", "turnover_rate_f"): rng.uniform(1, 8, close.shape)})
    return rp.Panel(dates, [f"{i+1:06d}.SZ" for i in range(stocks)], arrays)


def disk_panel(out, panel):
    write_table(out/"trade_cal.tsv.gz", ["cal_date", "is_open"], [[d, 1] for d in panel.dates])
    for source in ("daily", "daily_basic"):
        names = [k[1] for k in panel._arrays if k[0] == source]
        for t, day in enumerate(panel.dates):
            write_table(out/source/f"{day}.tsv.gz", ["ts_code", *names],
                        [[code, *[panel.field(source, name)[t, j] for name in names]]
                         for j, code in enumerate(panel.codes)])
    write_table(out/"sw_industry_pit.tsv.gz", rd.SW_INDUSTRY_FIELDS.split(","),
                [[code, str(j % 10), f"行业{j % 10}", "", "", "20000101", "", "Y"]
                 for j, code in enumerate(panel.codes)])
    financial = [[code, "20141030", "20140930", 10, 10, 40] for code in panel.codes]
    financial += [[code, "20150401", "20141231", 30+j, 10, 40] for j, code in enumerate(panel.codes)]
    write_table(out/"fina_indicator_vip"/"all.tsv.gz",
                ["ts_code", "ann_date", "end_date", "q_profit_yoy", "roe", "debt_to_assets"], financial)
    write_table(out/"forecast_vip"/"all.tsv.gz", ["ts_code", "ann_date", "end_date", "type"],
                [[code, "20141001", "20141231", "预增"] for code in panel.codes])


class V3Tests(unittest.TestCase):
    @contextmanager
    def panel_directory(self):
        # An exception traceback can retain Panel mmap handles until unittest
        # records the error. Retry cleanup afterwards without masking that error.
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.addCleanup(gc.collect)
        try:
            yield tmp.name
        finally:
            gc.collect()
            tmp.cleanup()

    def v3(self):
        self.assertIsNotNone(importlib.util.find_spec("backend.app.quant.research_selection_v3"),
                             "V3 pipeline has not been implemented")
        return importlib.import_module("backend.app.quant.research_selection_v3")

    def test_spec_hash_matches_locked_server_final(self):
        v3 = self.v3()
        self.assertEqual(v3.spec_hash(), "80a8c9331e2755ee29428566ffb8b523bf800872826e4cc79c7fb7846794713f")

    def test_industry_boundaries_overlap_and_static_fallback(self):
        v3 = self.v3()
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            write_table(out/"sw_industry_pit.tsv.gz", ["ts_code", "l1_code", "l1_name", "in_date", "out_date"], [
                ["a", "2", "旧", "20180101", "20180701"],
                ["a", "3", "新", "20180701", ""],
                ["a", "1", "优先", "20180701", "20180801"],
                ["b", "0", "未来", "20190101", ""],
            ])
            matrix, names, source = v3.load_industry_matrix(out, ["20171229", "20180629", "20180701", "20180801"], ["a", "b"])
            self.assertEqual(source, "sw_industry_pit")
            self.assertEqual([[names[x] for x in row] for row in matrix],
                             [["未知行业", "未知行业"], ["旧", "未知行业"], ["优先", "未知行业"], ["新", "未知行业"]])
            self.assertNotIn("未来", names)
            (out/"sw_industry_pit.tsv.gz").unlink()
            write_table(out/"stock_basic_L.tsv.gz", ["ts_code", "industry"], [["a", "静态"]])
            matrix, names, source = v3.load_industry_matrix(out, ["20180101"], ["a", "b"])
            self.assertEqual(source, "static_fallback")
            self.assertEqual([names[x] for x in matrix[0]], ["静态", "未知行业"])

    def test_adjacent_quarters_and_revisions_never_use_future_or_delta_roe(self):
        self.v3()
        dates = ["20180401", "20180430", "20180510", "20180801", "20180802"]
        rows = [dict(ts_code="a", ann_date="20180401", end_date="20171231", q_profit_yoy=10),
                dict(ts_code="a", ann_date="20180430", end_date="20180331", q_profit_yoy=30),
                dict(ts_code="a", ann_date="20180510", end_date="20171231", q_profit_yoy=15),
                dict(ts_code="a", ann_date="20180801", end_date="20180930", q_profit_yoy=90),
                dict(ts_code="a", ann_date="20190101", end_date="20180630", q_profit_yoy=1e10),
                dict(ts_code="b", ann_date="20180401", end_date="20171231", delta_roe=100, netprofit_yoy=40)]
        forecasts = [dict(ts_code="a", ann_date="20180401", end_date="20180630", net_profit_min=80, net_profit_max=120, last_parent_net=50),
                     dict(ts_code="a", ann_date="20180510", end_date="20180630", net_profit_min=120, net_profit_max=180, last_parent_net=50),
                     dict(ts_code="a", ann_date="20180802", end_date="20180930", net_profit_min=200, net_profit_max=300, last_parent_net=50)]
        values = rp.v3_financial_arrays(dates, ["a", "b"], rows, forecasts)
        np.testing.assert_allclose(values["pit_q_profit_accel"][:, 0], [np.nan, 20, 15, np.nan, np.nan], equal_nan=True)
        self.assertTrue(np.isnan(values["pit_q_profit_accel"][:, 1]).all())
        np.testing.assert_allclose(values["pit_forecast_revision"][:, 0], [np.nan, np.nan, .5, .5, np.nan], equal_nan=True)

    def test_same_day_forecast_conflict_uses_previous_distinct_announcement(self):
        self.v3()
        rows = [dict(ts_code="a", ann_date="20180101", end_date="20180331", net_profit_min=100, net_profit_max=100, last_parent_net=80),
                dict(ts_code="a", ann_date="20180201", end_date="20180331", net_profit_min=120, net_profit_max=120, last_parent_net=80),
                dict(ts_code="a", ann_date="20180201", end_date="20180331", net_profit_min=150, net_profit_max=150, last_parent_net=80)]
        values = rp.v3_financial_arrays(["20180101", "20180201"], ["a"], [], rows)
        self.assertEqual(values["pit_forecast_revision"][1, 0], .5)

    @unittest.skipUnless(HAS_LIGHTGBM, "offline V3 training requires optional lightgbm")
    def test_dev_future_sentinel_and_changed_historical_file(self):
        v3 = self.v3()
        panel = synthetic_panel(start="2014-01-01", end="2019-01-10", stocks=12)
        with self.panel_directory() as tmp:
            out = Path(tmp)
            disk_panel(out, panel)
            # Real dev orchestration/OOF/simulation/bootstrap; only tree capacity shortened.
            with patch.object(v3, "BOOST_ROUNDS", 3), patch.dict(v3.LGB_PARAMS, {"min_data_in_leaf": 5}):
                first = v3.run_dev(out)
                for day in panel.dates:
                    if day >= "20190101":
                        (out/"daily"/f"{day}.tsv.gz").write_bytes(b"future price sentinel: must not open")
                write_table(out/"fina_indicator_vip"/"future.tsv.gz", ["ts_code", "ann_date", "end_date", "q_profit_yoy", "roe"],
                            [[panel.codes[0], "20190101", "20181231", 1e30, -1e30]])
                second = v3.run_dev(out)
                self.assertEqual(first, second)
                self.assertEqual(first["dev_hash"], second["dev_hash"])
                self.assertEqual(set(first["results"]), set(v3.CANDIDATES))
                self.assertEqual(len(first["results"]["F0"]["offsets"]), 20)
                self.assertEqual(first["preprocess_schemas"]["M2"], v3.preprocess_schema(v3.feature_names("M2")))
                day = "20180102"
                write_table(out/"daily"/f"{day}.tsv.gz", ["ts_code", "open", "high", "low", "close", "pre_close", "vol", "amount"],
                            [[panel.codes[0], 1, 2, .5, 1, 1, 1e6, 1e6]])
                v3.prepare_panel_cache(out, end="20181231")
                changed = rp.Panel.open(out, end="20181231")
                self.assertEqual(changed.field("daily", "close")[changed.dates.index(day), 0], 1)
                del changed  # Release Windows mmap before TemporaryDirectory cleanup.

    @unittest.skipUnless(HAS_LIGHTGBM, "offline V3 training requires optional lightgbm")
    def test_model_export_m2_m3_m4_matches_all_samples(self):
        v3 = self.v3()
        rng = np.random.default_rng(7)
        x = rng.random((1500, 10)).astype(np.float32)
        x[::17, 2] = np.nan
        y = np.tile(np.arange(50)/50, 30)
        groups = np.full(30, 50)
        weights = np.repeat(np.exp(-np.arange(30)/488)/50, 50)
        with tempfile.TemporaryDirectory() as tmp, patch.object(v3, "BOOST_ROUNDS", 8), patch.dict(v3.LGB_PARAMS, {"min_data_in_leaf": 5}):
            for candidate in ("M2", "M3", "M4"):
                model = v3.fit_model(x, y, candidate, weights=weights, groups=groups)
                doc = v3.verified_model_document(model, x, v3.feature_names(candidate), candidate,
                                                  trained_until="20181231", groups=groups)
                self.assertLess(doc["verification"]["max_abs_error"], 1e-5)
                self.assertTrue(doc["verification"]["top30_equal"])
                self.assertEqual(doc["objective"], "lambdarank" if candidate == "M4" else "regression")

    def test_final_empty_winners_and_failed_export(self):
        v3 = self.v3()
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            (out/"selection_v3_dev.json").write_text(json.dumps({"winner_10d": None, "winner_20d": None}))
            with self.assertRaises(ValueError), patch.object(v3.Panel, "open", side_effect=AssertionError("must not read data")):
                v3.run_final(out)
            self.assertFalse((out/"selection_v3_final.json").exists())
            (out/"selection_v3_final.json").write_text('{"status":"complete","verdict":{}}')
            with self.assertRaises(FileExistsError):
                v3.run_final(out)
            with self.assertRaises(ValueError):
                v3.export_model(out, target=out/"model.json")
            self.assertFalse((out/"model.json").exists())

    def test_final_reservation_is_permanent_on_crash(self):
        v3 = self.v3()
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            with self.assertRaises(RuntimeError):
                with v3.final_reservation(out, {"dev_hash": "fixture"}):
                    self.assertTrue((out/"selection_v3_final.json").exists())
                    raise RuntimeError("synthetic interruption")
            self.assertEqual(json.loads((out/"selection_v3_final.json").read_text())["status"], "aborted")
            with self.assertRaises(FileExistsError):
                v3.run_final(out)

    def test_sw_download_is_paged_deduplicated_and_idempotent(self):
        self.v3()
        calls = []
        def call(api, params, fields):
            calls.append((api, params))
            if api == "index_classify":
                return [["801010.SI", "农业"]]
            return [["000001.SZ", "801010.SI", "农业", "", "", "20000101", "", params["is_new"]]]
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            rd.pull_sw_industry_pit(call, out)
            before = len(calls)
            rd.pull_sw_industry_pit(call, out)
            self.assertEqual(len(calls), before)
            self.assertEqual({p["is_new"] for a, p in calls if a == "index_member_all"}, {"Y", "N"})
            self.assertEqual(len(rd.read_table(out/"sw_industry_pit.tsv.gz")), 2)

    def test_live_features_need_only_todays_basic_and_causal_daily_history(self):
        v3 = self.v3()
        panel = synthetic_panel(start="2017-01-02", end="2018-01-02")
        industry = np.broadcast_to(np.arange(40) % 10, (len(panel.dates), 40))
        full = v3.rf.compute_v3_features(panel, industries=industry)
        for key in list(panel._arrays):
            if key[0] == "daily_basic":
                panel._arrays[key][:-1] = np.nan
        thin = v3.rf.compute_v3_features(panel, industries=industry)
        for name in v3.feature_names("M2"):
            np.testing.assert_allclose(full[name][-1], thin[name][-1], equal_nan=True, err_msg=name)
        # Removing future bars cannot affect any earlier feature.
        t = 180
        clipped = rp.Panel(panel.dates[:t], panel.codes, {k: a[:t].copy() for k, a in panel._arrays.items()})
        prefix = v3.rf.compute_v3_features(clipped, industries=industry[:t])
        for name in prefix:
            np.testing.assert_allclose(prefix[name], thin[name][:t], equal_nan=True, err_msg=name)

    def test_unknown_cap_stuck_inventory_and_f_cash_seats(self):
        v3 = self.v3()
        panel = synthetic_panel(start="2017-01-02", end="2017-01-10", stocks=8)
        panel.min_listed = 0
        for name in ("open", "close", "pre_close"):
            panel._arrays[("daily", name)][:] = 10
        panel._arrays[("daily", "high")][:] = 11
        panel._arrays[("daily", "low")][:] = 9
        scores = np.broadcast_to(np.arange(8, 0, -1), (len(panel.dates), 8)).copy().astype(float)
        industries = np.zeros(scores.shape, dtype=int)
        run = v3.simulate(panel, scores, industries=industries, start=panel.dates[0], end=panel.dates[-1], hold_days=1)
        self.assertEqual(len(run["holdings"][1]), 4, "unknown industry is capped")
        scores[1:, :4] = np.nan
        panel._arrays[("daily", "high")][2, :4] = 10
        panel._arrays[("daily", "low")][2, :4] = 10
        panel._derived.clear()
        run = v3.simulate(panel, scores, industries=industries, start=panel.dates[0], end=panel.dates[-1], hold_days=1)
        self.assertEqual(run["holdings"][2], [0, 1, 2, 3], "one-price stocks cannot sell and consume the industry quota")
        scores[:] = np.nan
        scores[:, :3] = [3, 2, 1]
        panel._derived.clear()
        run = v3.simulate(panel, scores, industries=industries, start=panel.dates[0], end=panel.dates[-1], hold_days=20)
        self.assertAlmostEqual(run["nav"][1], .9+.1/(1+.0008), places=10)

    def test_failed_top30_orders_leave_cash_without_using_next_day_liquidity_to_reselect(self):
        v3 = self.v3()
        panel = synthetic_panel(start="2017-01-02", end="2017-01-06", stocks=40)
        panel.min_listed = 0
        panel._arrays[("daily", "high")][1, :30] = panel._arrays[("daily", "low")][1, :30]
        scores = np.broadcast_to(np.arange(40, 0, -1), (len(panel.dates), 40)).copy()
        run = v3.simulate(panel, scores, industries=np.zeros(scores.shape, int),
                          start=panel.dates[0], end=panel.dates[-1], max_per_industry=0)
        self.assertEqual(run["holdings"][1], [])
        self.assertEqual(run["nav"][1], 1)

    def test_empty_pit_fields_do_not_satisfy_source_readiness(self):
        v3 = self.v3()
        panel = synthetic_panel(start="2017-01-02", end="2017-12-29", stocks=4)
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            write_table(out/"fina_indicator_vip"/"empty.tsv.gz", ["ts_code", "ann_date", "end_date"],
                        [[panel.codes[0], "20160101", "20150930"]])
            write_table(out/"forecast_vip"/"empty.tsv.gz", ["ts_code", "ann_date", "end_date"],
                        [[panel.codes[0], "20160101", "20161231"]])
            inputs = v3.build_inputs(panel, out)
            self.assertFalse(inputs["audit"].get("risk_fields_ready", True))

    def test_g4_strict_volume_ratio_threshold_does_not_exclude_exactly_two(self):
        v3 = self.v3()
        panel = synthetic_panel(start="2017-01-02", end="2017-08-01", stocks=4)
        close = np.broadcast_to(10*1.02**np.arange(len(panel.dates))[:, None], (len(panel.dates), 4)).copy()
        panel._arrays[("daily", "close")] = close
        panel._arrays[("daily", "pre_close")] = np.vstack([close[:1], close[:-1]])
        panel._arrays[("daily", "vol")][:] = 1
        panel._arrays[("daily", "vol")][-5:] = 3
        with tempfile.TemporaryDirectory() as tmp:
            inputs = v3.build_inputs(panel, Path(tmp))
        self.assertTrue(inputs["pools"]["G3"][-1].all())
        self.assertTrue(inputs["pools"]["G4"][-1].all(), "ratio == 2 must remain eligible")

    def test_weights_groups_purge_and_bootstrap_are_deterministic(self):
        v3 = self.v3()
        ranked = {name: np.ones((30, 4), dtype=np.float32) for name in v3.feature_names("M3")}
        label = np.tile(np.arange(4), (30, 1)).astype(float)
        members = np.ones((30, 4), bool)
        members[0, :2] = False
        rows = np.array([0, 10, 20])
        _, _, weights, groups = v3._training_arrays(ranked, label, members, rows, "M3", 20)
        np.testing.assert_array_equal(groups, [2, 4, 4])
        np.testing.assert_allclose(np.add.reduceat(weights, [0, 2, 6]), np.exp(-np.log(2)*(20-rows)/488))
        dates = pd.bdate_range("2014-01-01", "2016-02-01").strftime("%Y%m%d").tolist()
        for split in v3.rm.walk_forward(dates, first_year=2015, end="20161231", gap=11):
            self.assertLess(split.train[-1]+10, split.test[0])
        x = np.random.default_rng(3).normal(.001, .01, (500, 12))
        np.testing.assert_array_equal(v3.bootstrap_bounds(x), v3.bootstrap_bounds(x))
        self.assertTrue(np.all(v3.bootstrap_bounds(np.full((200, 12), .01)) > 0))

    def test_g0_preserves_original_full_cross_section_label_percentiles(self):
        v3 = self.v3()
        ranked = {n: np.ones((1, 4)) for n in v3.BASE_NAMES}
        _, y, _, _ = v3._training_arrays(ranked, np.array([[-100, 1, 2, 3]]),
                                        np.array([[False, True, True, True]]), np.array([0]), "G0", 0)
        np.testing.assert_array_equal(y, [.5, .75, 1.])

    def test_missing_historical_dates_are_not_complete_development_years(self):
        v3 = self.v3()
        dates = pd.bdate_range("2015-01-01", "2018-12-31").strftime("%Y%m%d").tolist()
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            write_table(out/"trade_cal.tsv.gz", ["cal_date", "is_open"], [[d, 1] for d in dates])
            audit = v3.calendar_audit(out, [d for d in dates if d != "20180102"])
            self.assertIn("20180102", audit["missing_dates"])
            audit = v3.calendar_audit(out, [d for d in dates if d <= "20180601"])
            self.assertFalse(audit["full_years"]["2018"])

    def test_zero_terminal_stress_must_retain_common_pool_excess(self):
        v3 = self.v3()
        good = {"excess": .10, "information_ratio": 1., "excess_by_year": {str(y): .1 for y in range(2019, 2027)},
                "years_ahead": 8, "worst_start_excess": .05, "worst_stress_excess": .04,
                "bootstrap_lower": .001, "data_ready": True, "drawdown": -.1, "bench_drawdown": -.2,
                "base_pool_excess": .1, "sharpe": 1.5, "zero_terminal_excess": .1, "zero_terminal_drawdown": -.1,
                "subperiod_excess": {"2019-2021": .1, "2022-2024": .1, "2025-2026": .1}}
        paired = {**good, "sharpe": 1., "drawdown": -.2, "zero_terminal_drawdown": -.2}
        paired["zero_terminal"] = dict(paired)
        good["zero_terminal"] = {**good, "base_pool_excess": -.01}
        self.assertFalse(all(v3.criteria(good, paired, final=True).values()))

    def test_winner_tolerance_prefers_simplicity_and_never_adds_failed_candidates(self):
        v3 = self.v3()
        results = {"G1": {"passed": True, "paired_sharpe_delta": .06},
                   "M4": {"passed": True, "paired_sharpe_delta": .08},
                   "M3": {"passed": False, "paired_sharpe_delta": 5.},
                   "F0": {"passed": True}, "F1": {"passed": False}}
        self.assertEqual(v3.select_winners(results), {"winner_10d": "G1", "winner_20d": "F0"})

    @unittest.skipUnless(HAS_LIGHTGBM, "offline V3 training requires optional lightgbm")
    def test_passed_fixture_exports_real_json_and_numpy_live_inference(self):
        v3 = self.v3()
        panel = synthetic_panel(start="2017-01-02", end="2019-01-15", stocks=40)
        with self.panel_directory() as tmp, patch.object(v3, "BOOST_ROUNDS", 3), patch.dict(v3.LGB_PARAMS, {"min_data_in_leaf": 5}):
            out = Path(tmp)
            disk_panel(out, panel)
            v3.prepare_panel_cache(out, end="20181231")
            bounded = v3.build_inputs(rp.Panel.open(out, end="20181231"), out)
            dev = {"winner_10d": "M2", "winner_20d": None, "data_hash": bounded["data_hash"],
                   "spec_hash": v3.spec_hash(), "dependencies": v3.dependencies(),
                   "results": {"M2": {"passed": True, "paired_sharpe_delta": .2}}}
            dev["dev_hash"] = v3.digest(dev)
            v3._write(out/"selection_v3_dev.json", dev)
            v3.prepare_panel_cache(out, end=None)
            full = rp.Panel.open(out)
            inputs = v3.build_inputs(full, out)
            # Fabricated permission metadata is deliberately confined to this fixture;
            # it exercises export, not a claim that synthetic returns pass research.
            final = {"status": "complete", "winner_10d": "M2", "winner_20d": None,
                     "range": ["20190101", full.dates[-1]], "data_hash": inputs["data_hash"],
                     "spec_hash": dev["spec_hash"], "dev_hash": dev["dev_hash"],
                     "verdict": {"M2": {"passed": True}}}
            final["final_hash"] = v3.digest(final)
            v3._write(out/"selection_v3_final.json", final)
            target = out/"rank_model_v3.json"
            doc = v3.export_model(out, target=target)
            loaded = v3.tree_model.load_model(target)
            self.assertEqual(doc["model_hash"], loaded["model_hash"])
            self.assertGreater(doc["verification"]["samples"], 1000)
            expected = v3.predict_v3_ranks(full, doc, industries=inputs["industries"])[-1]
            thin = rp.Panel(full.dates, full.codes, {key: np.array(full.field(*key), dtype=float) for key in panel._arrays})
            for key in thin._arrays:
                if key[0] == "daily_basic":
                    thin._arrays[key][:-1] = np.nan
            actual = v3.predict_v3_ranks(thin, doc, industries=inputs["industries"])[-1]
            np.testing.assert_array_equal(expected, actual)
            # Changing a frozen result is rejected, even if it still says passed.
            final["range"][1] = "20190101"
            v3._write(out/"selection_v3_final.json", final)
            with self.assertRaises(ValueError):
                v3.export_model(out, target=out/"tampered.json")
            del full, thin

    def test_final_opens_lock_before_any_unbounded_panel_and_refuses_second_call(self):
        v3 = self.v3()
        panel = synthetic_panel(start="2018-01-01", end="2019-01-15", stocks=4)
        # This fixture tests reservation/export rejection, never tree training.
        dependency_context = (nullcontext() if HAS_LIGHTGBM else
                              patch.object(v3, "dependencies", return_value={"fixture": "no-lightgbm"}))
        with self.panel_directory() as tmp, dependency_context:
            out = Path(tmp)
            disk_panel(out, panel)
            v3.prepare_panel_cache(out, end="20181231")
            inputs = v3.build_inputs(rp.Panel.open(out, end="20181231"), out)
            dev = {"winner_10d": "M2", "winner_20d": None, "data_hash": inputs["data_hash"],
                   "spec_hash": v3.spec_hash(), "dependencies": v3.dependencies(),
                   "results": {"M2": {"passed": True, "paired_sharpe_delta": .2}}}
            dev["dev_hash"] = v3.digest(dev)
            v3._write(out/"selection_v3_dev.json", dev)
            original = rp.Panel.open
            def opening(folder, *, end=None):
                if end is None:
                    self.assertTrue((out/"selection_v3_final.json").exists())
                    self.assertEqual(json.loads((out/"selection_v3_final.json").read_text())["status"], "running")
                return original(folder, end=end)
            stage = {"range": ["20190101", panel.dates[-1]], "results": {"M2": {"passed": False, "criteria": {"excess": False}}}}
            with patch.object(v3.Panel, "open", side_effect=opening), patch.object(v3, "run_stage", return_value=stage):
                final = v3.run_final(out)
            self.assertEqual(final["status"], "complete")
            self.assertFalse(final["verdict"]["M2"]["passed"])
            with self.assertRaises(FileExistsError):
                v3.run_final(out)
            with self.assertRaises(ValueError):
                v3.export_model(out, target=out/"model.json")

    @unittest.skipUnless(HAS_LIGHTGBM, "offline V3 training requires optional lightgbm")
    def test_export_threshold_and_missing_routes_match(self):
        v3 = self.v3()
        rng = np.random.default_rng(12)
        x = rng.random((600, 10)).astype(np.float64)
        x[::13, 0] = np.nan
        with patch.object(v3, "BOOST_ROUNDS", 3), patch.dict(v3.LGB_PARAMS, {"min_data_in_leaf": 5}):
            model = v3.fit_model(x, rng.random(600), "M2", weights=np.ones(600)/30)
        probes = [np.zeros(10), np.full(10, np.nan), np.full(10, 1e10), np.full(10, -1e10)]
        doc = model.dump_model()
        def visit(node):
            if "split_feature" not in node:
                return
            for value in (np.nextafter(node["threshold"], -np.inf), node["threshold"], np.nextafter(node["threshold"], np.inf)):
                row = np.zeros(10)
                row[node["split_feature"]] = value
                probes.append(row)
            visit(node["left_child"])
            visit(node["right_child"])
        for tree in doc["tree_info"]:
            visit(tree["tree_structure"])
        verified = v3.verified_model_document(model, np.array(probes), v3.feature_names("M2"), "M2", trained_until="20181231")
        self.assertLess(verified["verification"]["max_abs_error"], 1e-5)


if __name__ == "__main__":
    unittest.main()
