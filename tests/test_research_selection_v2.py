"""PIT and v2 research safety boundaries; synthetic prices, no historical final run."""
from __future__ import annotations

import gzip
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

from backend.app.quant import research_panel as rp
from backend.app.quant import research_features as rf
from backend.app.quant import research_layered_selection as layered
from tests.test_research_selection import _panel, _trend, _scores, FREE


def write_table(path, header, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "wt", encoding="utf-8") as fh:
        fh.write("\t".join(header)+"\n")
        for row in rows:
            fh.write("\t".join(str(x) for x in row)+"\n")


class PitPanelTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.out = Path(tmp.name)
        self.days = ["20180419", "20180420", "20180423", "20180424", "20180719", "20180720", "20190102"]
        for day in self.days:
            write_table(self.out/"daily"/(day+".tsv.gz"), ["ts_code", "open", "high", "low", "close", "pre_close", "amount"],
                        [["600000.SH", 10, 11, 9, 10, 10, 50000]])

    def test_pit_is_optional_and_registered_without_fabricated_values(self):
        panel = rp.Panel.open(self.out, end="20181231")
        values = panel.field("fina_pit", "roe")
        self.assertTrue(np.isnan(values).all())
        features = rf.compute_all(panel, names=["pit_roe", "pit_gpm", "pit_debt_to_assets", "pit_ocf_yoy", "pit_profit_accel"])
        self.assertEqual(len(features), 5)
        self.assertEqual(rf.coverage(features["pit_roe"], np.arange(6)), 0.0)

    def test_disclosure_date_latest_period_revision_and_profit_acceleration(self):
        path = self.out/"fina_indicator_vip"/"20180331.tsv.gz"
        header = ["ts_code", "end_date", "ann_date", "roe", "grossprofit_margin", "debt_to_assets", "ocf_yoy", "q_profit_yoy"]
        records = [
            ["600000.SH", "20171231", "20180420", 1, 20, 60, 2, 10],
            ["600000.SH", "20180331", "20180423", -1, 21, 90, 3, 15],
            ["600000.SH", "20171231", "20180424", 99, 22, 30, 4, 100],
            ["600000.SH", "20180331", "20190102", 999, 23, 20, 5, 50],
        ]
        write_table(path, header, records)
        panel = rp.Panel.open(self.out, end="20181231")
        np.testing.assert_allclose(panel.field("fina_pit", "roe")[:, 0], [np.nan, 1, -1, -1, -1, -1], equal_nan=True)
        # Previous-quarter revisions disclosed later must not rewrite the acceleration known on Apr 23.
        self.assertEqual(panel.field("fina_pit", "profit_accel")[2, 0], 5.0)
        records[1][3] = -2
        write_table(path, header, records)
        refreshed = rp.Panel.open(self.out, end="20181231")
        self.assertEqual(refreshed.field("fina_pit", "roe")[2, 0], -2.0)

    def test_forecast_window_expires_after_90_calendar_days_and_future_is_hidden(self):
        write_table(self.out/"forecast_vip"/"20180630.tsv.gz", ["ts_code", "ann_date", "end_date", "type"],
                    [["600000.SH", "20180420", "20180630", "首亏"],
                     ["600000.SH", "20190102", "20181231", "续亏"]])
        panel = rp.Panel.open(self.out, end="20181231")
        np.testing.assert_allclose(panel.field("forecast_pit", "bad_shock")[:, 0],
                                   [np.nan, 1, 1, 1, 1, 0], equal_nan=True)

    def test_dev_cache_does_not_read_post_2018_daily_files(self):
        original = rp._read_day
        def guarded(path):
            if path.parent.name in rp.FIELDS and path.name[:8] > "20181231":
                raise AssertionError("future daily file read")
            return original(path)
        with patch.object(rp, "_read_day", side_effect=guarded):
            panel = rp.Panel.open(self.out, end="20181231")
        self.assertEqual(panel.dates[-1], "20180720")

    def test_forecast_old_period_late_disclosure_does_not_replace_new_period(self):
        write_table(self.out/"forecast_vip"/"20180630.tsv.gz", ["ts_code", "ann_date", "end_date", "type"],
                    [["600000.SH", "20180420", "20180630", "预增"],
                     ["600000.SH", "20180423", "20180331", "首亏"]])
        panel = rp.Panel.open(self.out, end="20181231")
        self.assertEqual(panel.field("forecast_pit", "bad_shock")[2, 0], 0.0)


class V2ResearchTests(unittest.TestCase):
    def module(self):
        self.assertIsNotNone(importlib.util.find_spec("backend.app.quant.research_selection_v2"), "v2 research module is missing")
        from backend.app.quant import research_selection_v2 as v2
        return v2

    def test_concentration_cap_and_unknown_industry_are_enforced_at_execution(self):
        v2 = self.module()
        panel = _panel(_trend(30, [.01]*5+[0]*3))
        industries = {code: "银行" for code in panel.codes[:5]}
        run = v2.simulate(panel, _scores(30, list(range(8, 0, -1))), top_n=6,
                          industries=industries, start=panel.dates[0], end=panel.dates[-1], costs=FREE)
        self.assertEqual(run["nav"][0], 1.0)
        self.assertEqual(run["holdings"], 6)
        self.assertEqual(set(run["final_symbols"]), set(panel.codes[:4]+panel.codes[5:7]))
        self.assertAlmostEqual(run["nav"][1], 1+4/6*.01)

    def test_locked_positions_consume_seats_and_industry_slots(self):
        v2 = self.module()
        panel = _panel(_trend(30, [0, 0, .01]))
        scores = _scores(30, [3, 2, 1])
        scores[10:] = [np.nan, 3, 2]
        panel._arrays[("daily", "close")][11:, 0] = 9
        panel._arrays[("daily", "pre_close")][12:, 0] = 9
        panel._arrays[("daily", "open")][11, 0] = 9
        panel._arrays[("daily", "high")][11, 0] = 9
        panel._arrays[("daily", "low")][11, 0] = 9
        result = v2.simulate(panel, scores, top_n=1, industries={}, start=panel.dates[0], end=panel.dates[15], costs=FREE)
        self.assertEqual(result["final_symbols"], [panel.codes[0]])
        self.assertAlmostEqual(result["nav"][-1], .9)

    def test_pit_veto_and_double_costs(self):
        v2 = self.module()
        panel = _panel(_trend(30, [0, 0]))
        shape = (30, 2)
        debt, roe, shock = np.full(shape, np.nan), np.full(shape, np.nan), np.full(shape, np.nan)
        debt[10:, 0], roe[10:, 0], shock[20:, 1] = 86, -1, 1
        panel._arrays.update({("fina_pit", "debt_to_assets"): debt, ("fina_pit", "roe"): roe,
                              ("forecast_pit", "bad_shock"): shock})
        mask = v2.quality_veto(panel)
        self.assertFalse(mask[9].any())
        self.assertTrue(mask[10, 0])
        self.assertTrue(mask[20, 1])
        scores = np.where(mask, np.nan, _scores(30, [2, 1]))
        run = v2.simulate(panel, scores, top_n=1, industries={}, start=panel.dates[0], end=panel.dates[-1])
        self.assertAlmostEqual(run["nav"][-1], ((1-.0013)/(1+.0008))**2)

    def test_all_six_gates_and_risk_alternative(self):
        v2 = self.module()
        base = {"excess_drawdown": -.2, "sharpe": 1., "drawdown": -.3}
        good = {"excess": .05, "information_ratio": .5, "years": 4, "years_ahead": 3,
                "worst_start_excess": .01, "stress_excess": .01, "excess_drawdown": -.21,
                "sharpe": .7, "drawdown": -.3, "bench_drawdown": -.27}
        self.assertTrue(v2.dev_passes(good, base))
        for key, bad in [("excess", .0499), ("information_ratio", .49), ("years_ahead", 2),
                         ("worst_start_excess", 0), ("stress_excess", 0), ("excess_drawdown", -.211)]:
            self.assertFalse(v2.dev_passes({**good, key: bad}, base), key)
        self.assertTrue(v2.dev_passes({**good, "excess_drawdown": -.3, "sharpe": .98, "drawdown": -.29}, base))
        self.assertTrue(v2.final_passes({**good, "excess": .03}))
        for key, bad in [("excess", .029), ("information_ratio", .49), ("years_ahead", 2),
                         ("drawdown", -.306), ("worst_start_excess", 0), ("stress_excess", 0)]:
            self.assertFalse(v2.final_passes({**good, key: bad}), key)

    def test_final_and_export_gates_run_before_any_data_load(self):
        v2 = self.module()
        with tempfile.TemporaryDirectory() as name:
            out = Path(name)
            with patch.object(v2.Panel, "open", side_effect=AssertionError("data loaded before gate")):
                with self.assertRaises(ValueError):
                    v2.run_final(out)
                (out/"selection_v2_dev.json").write_text('{"passed": false}')
                with self.assertRaises(ValueError):
                    v2.run_final(out)
                (out/"selection_v2_dev.json").write_text('{"passed": true}')
                (out/"selection_v2_final.json").write_text('{"passed": false}')
                with self.assertRaises(FileExistsError):
                    v2.run_final(out)
                with self.assertRaises(ValueError):
                    v2.export_model(out, target=out/"model.json")

    def test_verified_export_checks_every_row_and_preserves_previous_file_on_mismatch(self):
        v2 = self.module()
        class Booster:
            broken = False
            def dump_model(self):
                return {"tree_info": [{"tree_structure": {"leaf_value": .25}}]}
            def predict(self, x):
                values = np.full(len(x), .25)
                values[x[:, 0] == 50000] += .001 if self.broken else 0
                return values
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder)/"rank_model_v2.json"
            x = np.arange(50001).reshape(-1, 1)
            booster = Booster()
            result = v2.write_verified_model(booster, x, ["x"], target, trained_until="20181231")
            self.assertEqual(result["rows"], 50001)
            self.assertEqual(result["max_difference"], 0)
            original = target.read_bytes()
            booster.broken = True
            with self.assertRaises(ValueError):
                v2.write_verified_model(booster, x, ["x"], target, trained_until="20181231")
            self.assertEqual(target.read_bytes(), original)

    def test_final_failure_reserves_path_and_success_records_all_checks(self):
        v2 = self.module()
        good = {"excess": .04, "information_ratio": .6, "years": 8, "years_ahead": 5,
                "worst_start_excess": .01, "stress_excess": .01, "drawdown": -.3, "bench_drawdown": -.27}
        panel = _panel(_trend(40, [.01, 0]), start="2019-01-02")
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder)
            (out/"selection_v2_dev.json").write_text(json.dumps({"passed": True, "feature_selection": {"names": list(v2.rm.RANK_MODEL_FEATURES)}}))
            with patch.object(v2.Panel, "open", return_value=panel), patch.object(v2, "run_stage", return_value={"v1_baseline": good, "v2_constrained": good}):
                report = v2.run_final(out)
            self.assertTrue(report["passed"])
            self.assertEqual(len(report["criteria"]), 6)
            with self.assertRaises(FileExistsError):
                v2.run_final(out)
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder)
            (out/"selection_v2_dev.json").write_text('{"passed":true}')
            with self.assertRaises(RuntimeError):
                with v2.final_reservation(out, "selection_v2"):
                    raise RuntimeError("interrupted research")
            self.assertEqual(json.loads((out/"selection_v2_final.json").read_text())["status"], "failed")
            with self.assertRaises(FileExistsError):
                v2.run_final(out)

    def test_pit_features_without_coverage_are_skipped_before_ic(self):
        v2 = self.module()
        panel = _panel(_trend(260, [.001, -.001]))
        selection = v2.select_features(panel)
        self.assertEqual(selection["data_pending"], list(v2.PIT_NAMES))
        self.assertEqual(selection["names"], [*v2.rm.RANK_MODEL_FEATURES, "limit_hits_20"])
        future = _panel(_trend(10, [0, 0]), start="2019-01-02")
        with self.assertRaises(ValueError):
            v2.select_features(future)

    def test_uninformative_pit_statistics_remain_json_serializable(self):
        v2 = self.module()
        panel = _panel(_trend(260, [.001, -.001]))
        panel._arrays[("fina_pit", "roe")] = np.ones((260, 2))
        selection = v2.select_features(panel)
        json.dumps(selection, allow_nan=False)
        self.assertNotIn("pit_roe", selection["names"])

    def test_compare_uses_ten_offsets_and_common_eligible_benchmark(self):
        v2 = self.module()
        panel = _panel(_trend(60, [.001, -.001, .002]))
        scores = _scores(60, [3, 2, 1])
        report = v2.compare(panel, scores, scores, industries={}, start=panel.dates[20], end=panel.dates[-1])
        for result in report.values():
            self.assertEqual(len(result["offsets"]), 10)
            self.assertEqual(len(result["stress_offsets"]), 10)
            self.assertLessEqual(result["stress_excess"], result["excess"])
        self.assertEqual(report["v1_baseline"]["bench_annual"], report["v2_constrained"]["bench_annual"])


class LayeredV2Tests(unittest.TestCase):
    def test_four_variants_and_stage_thresholds(self):
        panel = _panel(_trend(90, [.003]*10+[-.003]*10))
        result = layered.compare_baseline_vs_layered(panel, _scores(90, list(range(20))), start=panel.dates[20], end=panel.dates[-1])
        self.assertEqual(set(result["results"]), {"model_30_full", "model_30_l1_cap", "model_30_knife_veto", "model_30_l1_plus_veto"})
        base = {"drawdown": -.30, "sharpe": 1.0}
        good = {"drawdown": -.25, "sharpe": 1.0, "stress_excess": .01}
        self.assertTrue(all(layered.stage_criteria(good, base, final=False).values()))
        self.assertFalse(all(layered.stage_criteria({**good, "drawdown": -.251}, base, final=False).values()))
        self.assertFalse(all(layered.stage_criteria(good, base, final=True).values()))
        self.assertTrue(all(layered.stage_criteria({**good, "sharpe": 1.05}, base, final=True).values()))
        self.assertFalse(all(layered.stage_criteria({**good, "sharpe": 1.05, "stress_excess": 0}, base, final=True).values()))

    def test_disk_index_loader_aligns_without_backfill_or_future_files(self):
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder)
            write_table(out/"index_daily"/"000300.SH.20170101.20171231.tsv.gz", ["trade_date", "close"],
                        [["20170103", 100], ["20170105", 110]])
            path = out/"index_daily"/"000300.SH.20190101.20191231.tsv.gz"
            path.write_bytes(b"future file must not be read")
            values = layered.load_index_series(out, "000300.SH", ["20170102", "20170103", "20170104", "20170105"])
            np.testing.assert_allclose(values, [np.nan, 100, np.nan, 110], equal_nan=True)

    def test_index_loader_reads_history_from_single_and_double_date_filenames(self):
        for filename in ("000300.SH.20261204.tsv.gz", "000300.SH.20110104.20261204.tsv.gz"):
            with self.subTest(filename=filename), tempfile.TemporaryDirectory() as folder:
                out = Path(folder)
                write_table(out/"index_daily"/filename, ["trade_date", "close"],
                            [["20181227", 3000], ["20181228", 3010],
                             ["20190102", 9000], ["20261204", 9999]])
                values = layered.load_index_series(out, "000300.SH", ["20181227", "20181228"])
                np.testing.assert_array_equal(values, [3000, 3010])

    def test_index_trends_affect_caps_without_reading_future_closes(self):
        panel = _panel(_trend(220, [.001]*10+[0]*10))
        panel._arrays[("daily", "amount")][:] = np.linspace(100000, 50000, 220)[:, None]
        up = np.arange(220, dtype=float)+100
        down = 400-np.arange(220, dtype=float)
        bull = layered.panel_regime_caps(panel, hs300_closes=up, zz1000_closes=up)
        bear = layered.panel_regime_caps(panel, hs300_closes=down, zz1000_closes=down)
        self.assertEqual(bull[180], .9)
        self.assertEqual(bear[180], .6)
        changed = up.copy()
        changed[181:] = 1
        prefix = layered.panel_regime_caps(panel, hs300_closes=changed, zz1000_closes=changed)
        np.testing.assert_array_equal(bull[:181], prefix[:181])

    def test_layered_final_requires_passed_dev_and_refuses_second_run(self):
        with tempfile.TemporaryDirectory() as name:
            out = Path(name)
            with self.assertRaises(ValueError):
                layered.main(["final", "--out", str(out)])
            (out/"layered_selection_dev.json").write_text('{"passed": false}')
            with self.assertRaises(ValueError):
                layered.main(["final", "--out", str(out)])
            (out/"layered_selection_dev.json").write_text('{"passed": true, "winner": "model_30_l1_cap"}')
            (out/"layered_selection_final.json").write_text('{"passed": false}')
            with self.assertRaises(FileExistsError):
                layered.main(["final", "--out", str(out)])
