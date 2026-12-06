"""Synthetic, file-only contracts. Always run under .collab/offline_guard."""
from __future__ import annotations

import gc
import importlib
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pandas as pd

from backend.app.quant import research_panel as rp, research_selection_v3 as v3
from tests.test_research_selection_v2 import write_table
from tests.test_research_selection_v3 import synthetic_panel, disk_panel
from backend.app.quant import research_selection as rs

HAS_LIGHTGBM = importlib.util.find_spec("lightgbm") is not None


def panel(stocks=80, start="2014-01-01", end="2018-12-28"):
    p = synthetic_panel(start, end, stocks)
    shape = (len(p.dates), stocks)
    p._arrays["daily_basic", "total_mv"] = np.broadcast_to(np.arange(1, stocks+1)*100_000., shape).copy()
    p._arrays["daily_basic", "pe_ttm"] = np.full(shape, 10.)
    p._arrays["daily_basic", "pb"] = np.full(shape, 2.)
    return p


def good_result():
    return dict(excess=.08, information_ratio=.8, sharpe=1., drawdown=-.25,
                bench_drawdown=-.3, years=4, years_ahead=3,
                excess_by_year={"2015": .1, "2016": .1, "2017": .1, "2018": -.01},
                worst_start_excess=.01, stress_excess=.03)


def complete_disk(out, *, end="2019-02-01"):
    p = panel(stocks=20, end=end)
    disk_panel(out, p)
    write_table(out/"stock_basic_L.tsv.gz", ["ts_code", "list_date", "delist_date"],
                [[c, "20100101", ""] for c in p.codes])
    write_table(out/"namechange.tsv.gz", ["ts_code", "name", "start_date", "end_date"], [])
    write_table(out/"index_daily"/"000300.SH.20261204.tsv.gz", ["trade_date", "close"],
                [[d, 100+i/10] for i, d in enumerate(p.dates)])
    return p


def passing_evidence(m, candidate, *, final=False):
    # Deliberately synthetic signed evidence for testing file authorization, not performance.
    by_year = {str(y): .1 for y in (range(2019, 2027) if final else range(2015, 2019))}
    run = dict(annual=.18, bench_annual=.10, excess=.08, sharpe=1., information_ratio=.8,
               drawdown=-.25, bench_drawdown=-.3, turnover=1., excess_by_year=by_year)
    runs = [dict(run, offset=i) for i in range(m.horizon(candidate))]
    stress = [dict(run, offset=i, excess=.06) for i in range(m.horizon(candidate))]
    item = dict(rs.summarize(runs, stress), offsets=runs, stress_offsets=stress, data_valid=True)
    item.update(criteria=m.criteria(item, final=final), passed=True)
    return item


def write_dev_evidence(m, out, data_hash):
    dev = dict(spec_date=m.SPEC_DATE, spec_hash=m.spec_hash(), dependencies=m.dependencies(),
               winner="ML4", passed=True, range=list(m.DEV_RANGE), data_hash=data_hash,
               results={c: passing_evidence(m, c) for c in m.CANDIDATES})
    dev["dev_hash"] = m.digest(dev)
    (out/m.DEV_FILE).write_text(json.dumps(dev), encoding="utf-8")
    return dev


class MidlargeTests(unittest.TestCase):
    def ml(self):
        self.assertIsNotNone(importlib.util.find_spec("backend.app.quant.research_midlarge_selection"),
                             "midlarge research pipeline is missing")
        return importlib.import_module("backend.app.quant.research_midlarge_selection")

    def directory(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.addCleanup(gc.collect)
        return tmp

    def test_frozen_v3_spec_hash(self):
        self.assertEqual(v3.spec_hash(), "80a8c9331e2755ee29428566ffb8b523bf800872826e4cc79c7fb7846794713f")
        self.assertEqual(self.ml().spec_hash(), "9aac89923d654754c3bf5ad9bc0bab8eef859a6176a9210f3f0ee2e57404d2ca")

    def test_registered_candidates_and_parameters(self):
        m = self.ml()
        self.assertEqual(tuple(m.CANDIDATES), ("ML1", "ML2", "ML3", "ML4"))
        self.assertEqual([len(m.feature_names(c)) for c in m.CANDIDATES], [8, 13, 13, 7])
        self.assertEqual([m.horizon(c) for c in m.CANDIDATES], [10, 10, 20, 20])
        self.assertEqual((m.BOOST_ROUNDS, m.LGB_PARAMS["seed"], m.LGB_PARAMS["min_data_in_leaf"]),
                         (200, 20261206, 300))
        for c in m.CANDIDATES:
            self.assertNotIn("amount_20", m.feature_names(c))

    def test_pool_rank_before_liquidity_veto_and_units(self):
        m, p = self.ml(), panel(stocks=10)
        members, details = m.build_pool(p)
        np.testing.assert_array_equal(np.flatnonzero(members[-1]), np.arange(5, 10))
        # Discrete rank .60 is included. Veto the largest: do not move the boundary.
        shape = members.shape
        pit = {"roe": np.ones(shape), "debt_to_assets": np.zeros(shape)}
        pit["roe"][-1, -1], pit["debt_to_assets"][-1, -1] = -1, 86
        p._arrays["daily", "amount"][-20:, 8] = 49_999
        members, details = m.build_pool(p, pit=pit)
        np.testing.assert_array_equal(np.flatnonzero(members[-1]), [5, 6, 7])
        self.assertAlmostEqual(details["mv_pct"][-1, 5], .6)
        profile = m.holding_profile(p, np.array([len(p.dates)-1]), [[5, 6, 7]], details["adv"])
        self.assertEqual(profile["median_total_mv_yi"], 70.)
        p._arrays["daily_basic", "total_mv"][-1, 6] = np.nan
        self.assertFalse(m.build_pool(p)[0][-1, 6])

    def test_composite_signed_ranks_missing_and_outside_pool(self):
        m = self.ml()
        members = np.array([[False, True, True, True]])
        features = {n: np.array([[1e12, 1., 2., 3.]])*s for n, s in m.COMPOSITE_SIGNS.items()}
        scores = m.composite_scores(features, members)
        np.testing.assert_allclose(scores[0, 1:], [1/3, 2/3, 1])
        self.assertTrue(np.isnan(scores[0, 0]))
        for name in list(features)[:3]:
            features[name][0, 2] = np.nan
        self.assertTrue(np.isnan(m.composite_scores(features, members)[0, 2]))

    def test_valuation_pit_future_and_shared_features(self):
        m, p = self.ml(), panel(stocks=20, end="2015-01-09")
        p._arrays["daily_basic", "pe_ttm"][-1, -1] = -3
        p._arrays["daily_basic", "pb"][-1, -2] = 0
        records = [dict(ts_code=p.codes[-1], ann_date="20141001", end_date="20140630", q_profit_yoy=3, roe=5),
                   dict(ts_code=p.codes[-1], ann_date="20150101", end_date="20140930", q_profit_yoy=8, roe=9),
                   dict(ts_code=p.codes[-1], ann_date="20160101", end_date="20151231", q_profit_yoy=1e8, roe=-100)]
        pit = rp.financial_pit_arrays(p.dates, p.codes, records)
        members, _ = m.build_pool(p, pit=pit)
        f = m.compute_features(p, members, np.zeros(members.shape, dtype=int), pit)
        self.assertNotIn("amount_20", f)
        self.assertTrue(np.isnan(f["ep"][-1, -1]))
        self.assertTrue(np.isnan(f["bp"][-1, -2]))
        self.assertEqual(f["pit_roe"][-1, -1], 9)
        self.assertEqual(f["pit_profit_accel"][-1, -1], 5)

    def test_no_future_files_opened_and_mmap_closed(self):
        m = self.ml()
        with self.directory() as tmp:
            out = Path(tmp)
            disk_panel(out, panel(stocks=10, start="2018-06-01", end="2018-12-28"))
            for source in ("daily", "daily_basic", "fina_indicator_vip", "forecast_vip"):
                (out/source/"20190101.tsv.gz").write_bytes(b"future sentinel: not gzip")
            with m.open_panel(out, end=m.DEV_END) as p:
                self.assertLessEqual(p.dates[-1], m.DEV_END)
                inputs = m.build_inputs(p, out)
                self.assertEqual(inputs["audit"]["industry_source"], "sw_industry_pit")
                p.field("daily", "close")
            self.assertEqual(p._arrays, {})
            self.assertEqual(len(m.read_pit_records(out, "forecast_vip", m.DEV_END)), 10)

    def test_dev_rejects_future_panel_before_computing(self):
        m = self.ml()
        with patch.object(m, "build_inputs", side_effect=AssertionError("must reject first")):
            with self.assertRaisesRegex(ValueError, "2018"):
                m.run_stage(panel(end="2019-01-02"), Path("unused"), candidates=("ML4",))

    def test_gates_and_unique_tie_winner(self):
        m = self.ml()
        results = {c: good_result() for c in m.CANDIDATES}
        self.assertTrue(all(m.criteria(results["ML1"]).values()))
        self.assertEqual(m.select_winner(results), "ML4")
        results["ML2"]["sharpe"] = 1.021
        self.assertEqual(m.select_winner(results), "ML2")
        for r in results.values():
            r["excess"] = .049
        self.assertIsNone(m.select_winner(results))
        r = good_result()
        r.update(years=8, years_ahead=4, excess_by_year={str(y): .1 if y < 2023 else -.1 for y in range(2019, 2027)})
        self.assertFalse(all(m.criteria(r, final=True).values()))
        r["excess_by_year"]["2023"] = .1
        r["years_ahead"] = 5
        self.assertTrue(all(m.criteria(r, final=True).values()))
        r["worst_start_excess"] = 0
        self.assertFalse(all(m.criteria(r, final=True).values()))

    def test_final_reservation_crash_and_existing_file_before_panel(self):
        m = self.ml()
        with self.directory() as tmp:
            out = Path(tmp)
            with self.assertRaisesRegex(RuntimeError, "sentinel"):
                with m.final_reservation(out, {"dev_hash": "dev", "spec_hash": "spec"}):
                    raise RuntimeError("sentinel")
            saved = json.loads((out/m.FINAL_FILE).read_text())
            self.assertEqual(saved["status"], "aborted")
            with patch.object(m, "open_panel", side_effect=AssertionError("opened panel")):
                with self.assertRaises(FileExistsError):
                    m.run_final(out)
                with self.assertRaises(FileExistsError):
                    m.run_dev(out)

    def test_no_winner_final_and_failed_final_export_refused(self):
        m = self.ml()
        with self.directory() as tmp:
            out = Path(tmp)
            (out/m.DEV_FILE).write_text(json.dumps({"winner": None}))
            with self.assertRaises(ValueError):
                m.run_final(out)
            self.assertFalse((out/m.FINAL_FILE).exists())
            (out/m.FINAL_FILE).write_text(json.dumps({"status": "complete", "passed": False}))
            with self.assertRaises(ValueError):
                m.export_model(out, target=out/"model.json")
            self.assertFalse((out/"model.json").exists())

    def test_t_plus_one_unfillable_slots_industry_cap_and_buffer(self):
        m, p = self.ml(), panel(stocks=100, start="2018-01-01", end="2018-08-01")
        scores = np.broadcast_to(np.arange(100), (len(p.dates), 100)).copy().astype(float)
        industries = np.broadcast_to(np.arange(100) % 10, scores.shape)
        start = len(p.dates)-22
        # Highest ranked name cannot fill next day. It must not get a replacement.
        p._arrays["daily", "vol"][start+1, 99] = 0
        run = m.simulate(p, scores, industries=industries, start=p.dates[start], end=p.dates[-1], hold_days=20)
        self.assertEqual(run["holdings"][0], [])
        self.assertEqual(len(run["holdings"][1]), 29)
        self.assertNotIn(99, run["holdings"][1])
        self.assertNotIn(69, run["holdings"][1])
        self.assertGreater(run["sold"], -1)
        for held in run["holdings"]:
            self.assertLessEqual(len(held), 30)
            self.assertLessEqual(np.bincount(np.array(held, dtype=int) % 10, minlength=10).max(), 4)
        self.assertEqual(run["holdings"][1], run["holdings"][19])

    def test_live_numpy_no_basic_history_and_no_input_mutation(self):
        m, p = self.ml(), panel(stocks=40, start="2018-01-01", end="2018-08-01")
        basic = pd.DataFrame({"ts_code": p.codes, "trade_date": p.dates[-1], "list_date": "20100101",
                              "major_negative_30d": False,
                              **{name: p.field("daily_basic", name)[-1].copy() for name in rp.FIELDS["daily_basic"]}})
        records = [dict(ts_code=c, ann_date=a, end_date=e, roe=10+j, q_profit_yoy=q+j, ocf_yoy=2*j, debt_to_assets=40)
                   for j, c in enumerate(p.codes) for a, e, q in [("20171001", "20170630", 5), ("20180101", "20170930", 10)]]
        industries = {c: str(j % 10) for j, c in enumerate(p.codes)}
        doc = m.model_template("ML4")
        with patch.dict("sys.modules", {"lightgbm": None}):
            first = m.score_midlarge_live(p, basic, records, industries, doc)
            for key in p._arrays:
                if key[0] == "daily_basic":
                    p._arrays[key][:-1] = np.nan
            second = m.score_midlarge_live(p, basic, records, industries, doc)
        np.testing.assert_allclose(first, second, equal_nan=True)
        self.assertTrue(np.isfinite(first[-1]))
        self.assertTrue(np.isnan(first[:20]).all())
        saved = p.field("daily_basic", "total_mv").copy()
        basic.loc[len(basic)-1, "major_negative_30d"] = True
        self.assertTrue(np.isnan(m.score_midlarge_live(p, basic, records, industries, doc)[-1]))
        np.testing.assert_equal(saved, p.field("daily_basic", "total_mv"))
        with self.assertRaises(ValueError):
            m.score_midlarge_live(p, basic.drop(columns="major_negative_30d"), records, industries, doc)
        basic.loc[0, "trade_date"] = "20190101"
        with self.assertRaises(ValueError):
            m.score_midlarge_live(p, basic, records, industries, doc)

    def test_training_labels_within_pool_weights_and_gap(self):
        m = self.ml()
        members = np.array([[False, True, True], [False, True, False]])
        ranked = {n: np.ones((2, 3)) for n in m.feature_names("ML1")}
        x, y, weights = m.training_arrays(ranked, np.array([[99., 1., 2.], [99., 2., 3.]]), members, np.array([0, 1]), "ML1")
        np.testing.assert_allclose(y, [.5, 1., 1.])
        np.testing.assert_allclose(weights, [.5, .5, 1.])
        self.assertEqual(x.shape, (3, 8))
        p = panel(stocks=10)
        for c in ("ML1", "ML3"):
            for split in m.splits(p, c, first_year=2015, end=m.DEV_END):
                self.assertLess(split.train[-1]+m.horizon(c), split.test[0])

    def test_ml4_complete_stage_is_compact_and_keeps_same_pool_benchmark(self):
        m = self.ml()
        with self.directory() as tmp:
            out = Path(tmp)
            complete_disk(out, end="2018-12-28")
            with m.open_panel(out, end=m.DEV_END) as p:
                inputs = m.build_inputs(p, out)
                # Missing every model signal for one member must not shrink the benchmark.
                inputs["features"] = {n: f.copy() for n, f in inputs["features"].items()}
                for f in inputs["features"].values():
                    f[:, -1] = np.nan
                expected = rs._annual(rs.benchmark_nav(p, inputs["members"], *m.DEV_RANGE))
                report = m.run_stage(p, out, candidates=("ML4",), inputs=inputs)
                result = report["results"]["ML4"]
                self.assertAlmostEqual(result["bench_annual"], expected)
                self.assertEqual(len(result["offsets"]), 20)
                self.assertEqual(len(result["stress_offsets"]), 20)
                self.assertEqual(set(result["excess_by_year"]), {"2015", "2016", "2017", "2018"})
                self.assertEqual(result["hs300_status"], "complete")
                self.assertLess(len(json.dumps(report)), 120_000)
                self.assertNotIn("nav", result)
                self.assertEqual(set(result["offsets"][0]["holding_profile_by_year"]), {"2015", "2016", "2017", "2018"})

    def test_final_real_ml4_lock_precedes_future_panel_and_rejects_replay(self):
        m = self.ml()
        with self.directory() as tmp:
            out = Path(tmp)
            complete_disk(out)
            with m.open_panel(out, end=m.DEV_END) as p:
                inputs = m.build_inputs(p, out)
            write_dev_evidence(m, out, inputs["data_hash"])
            real_open = m.open_panel
            def check_open(folder, *, end=None):
                if end is None:
                    locked = json.loads((out/m.FINAL_FILE).read_text())
                    self.assertEqual(locked["status"], "running")
                return real_open(folder, end=end)
            with patch.object(m, "open_panel", side_effect=check_open):
                final = m.run_final(out)
            self.assertEqual(set(final["results"]), {"ML4"})
            self.assertEqual(final["status"], "complete")
            self.assertFalse(final["passed"])
            with self.assertRaises(FileExistsError):
                m.run_final(out)
            with self.assertRaises(ValueError):
                m.export_model(out, out/"model.json")

    def test_ml4_export_provenance_tampering_and_data_changes(self):
        m = self.ml()
        with self.directory() as tmp:
            out = Path(tmp)
            complete_disk(out)
            with m.open_panel(out, end=m.DEV_END) as p:
                prefix = m.build_inputs(p, out)
            dev = write_dev_evidence(m, out, prefix["data_hash"])
            with m.open_panel(out) as p:
                inputs = m.build_inputs(p, out)
                data_end = p.dates[-1]
            final = dict(status="complete", passed=True, winner="ML4", data_end=data_end,
                         spec_hash=m.spec_hash(), dev_hash=dev["dev_hash"], data_hash=inputs["data_hash"],
                         results={"ML4": passing_evidence(m, "ML4", final=True)})
            final["final_hash"] = m.digest(final)
            (out/m.FINAL_FILE).write_text(json.dumps(final), encoding="utf-8")
            with patch.dict("sys.modules", {"lightgbm": None}):
                doc = m.export_model(out, out/"model.json")
            self.assertEqual(doc["kind"], "composite")
            self.assertEqual(doc["min_valid"], 5)
            self.assertEqual(doc["final_hash"], final["final_hash"])
            self.assertNotIn("trees", doc)
            # Even a recalculated file hash cannot authorize inconsistent gate metrics.
            changed = json.loads(json.dumps(final))
            changed["results"]["ML4"]["excess"] = .99
            changed["final_hash"] = m.digest({k: v for k, v in changed.items() if k != "final_hash"})
            (out/m.FINAL_FILE).write_text(json.dumps(changed), encoding="utf-8")
            with self.assertRaises(ValueError):
                m.export_model(out, out/"bad.json")
            (out/m.FINAL_FILE).write_text(json.dumps(final), encoding="utf-8")
            target = out/"daily_basic"/f"{data_end}.tsv.gz"
            write_table(target, ["ts_code", "total_mv"], [["000001.SZ", 9e9]])
            with self.assertRaisesRegex(ValueError, "data changed"):
                m.export_model(out, out/"changed.json")

    def test_future_rows_do_not_change_bounded_fingerprint(self):
        m = self.ml()
        with self.directory() as tmp:
            out = Path(tmp)
            p = complete_disk(out, end="2018-12-28")
            with m.open_panel(out, end=m.DEV_END) as loaded:
                before = m.build_inputs(loaded, out)["data_hash"]
            write_table(out/"fina_indicator_vip"/"future.tsv.gz", ["ts_code", "ann_date", "end_date", "roe"],
                        [[p.codes[-1], "20190101", "20180930", -1e9]])
            write_table(out/"index_daily"/"000300.SH.future.tsv.gz", ["trade_date", "close"], [["20190101", 999999]])
            with m.open_panel(out, end=m.DEV_END) as loaded:
                self.assertEqual(before, m.build_inputs(loaded, out)["data_hash"])

    def test_live_numpy_tree_schema_and_loss_making_pe(self):
        m, p = self.ml(), panel(stocks=10, start="2018-01-01", end="2018-08-01")
        basic = pd.DataFrame({"ts_code": p.codes, "trade_date": p.dates[-1], "list_date": "20100101",
                              "major_negative_30d": False,
                              **{n: p.field("daily_basic", n)[-1] for n in rp.FIELDS["daily_basic"]}})
        basic.loc[9, "pe_ttm"] = -1
        doc = m.model_template("ML2")
        root = dict(split_feature=8, threshold=.5, decision_type="<=", missing_type="NaN", default_left=True,
                    left_child={"leaf_value": -2.}, right_child={"leaf_value": 3.})
        doc["trees"] = [v3.tree_model.flatten_tree(root)]
        with patch.dict("sys.modules", {"lightgbm": None}):
            result = m.score_midlarge_live(p, basic, [], {c: "industry" for c in p.codes}, doc)
        self.assertEqual(result[9], -2.)
        self.assertEqual(result[8], 3.)
        self.assertTrue(np.isnan(result[:5]).all())

    def test_live_pit_nullable_actual_disclosure_date_and_order_match_offline(self):
        m, p = self.ml(), panel(stocks=10, start="2018-01-01", end="2018-08-01")
        basic = pd.DataFrame({"ts_code": p.codes, "trade_date": p.dates[-1], "list_date": "20100101",
                              "major_negative_30d": False,
                              **{n: p.field("daily_basic", n)[-1] for n in rp.FIELDS["daily_basic"]}})
        records = [{"ts_code": c, "ann_date": "20180101", "end_date": "20170930", "roe": 5,
                    "debt_to_assets": 40, "f_ann_date": None if j % 2 else np.nan} for j, c in enumerate(p.codes)]
        # Known high-debt loss must still veto with absent f_ann_date.
        records[-1].update(roe=-1, debt_to_assets=90)
        doc = m.model_template("ML1")
        doc["trees"] = [v3.tree_model.flatten_tree({"leaf_value": 1.})]
        result = m.score_midlarge_live(p, basic, pd.DataFrame(records), {}, doc)
        self.assertTrue(np.isnan(result[-1]))
        self.assertEqual(result[-2], 1.)
        records[-1]["f_ann_date"] = "20190101"
        self.assertEqual(m.score_midlarge_live(p, basic, records, {}, doc)[-1], 1.)

    def test_all_thirteen_features_offline_and_live_produce_same_numpy_scores(self):
        m, p = self.ml(), panel(stocks=40, start="2018-01-01", end="2018-08-01")
        basic = pd.DataFrame({"ts_code": p.codes, "trade_date": p.dates[-1], "list_date": "20100101",
                              "major_negative_30d": False,
                              **{n: p.field("daily_basic", n)[-1].copy() for n in rp.FIELDS["daily_basic"]}})
        records = [dict(ts_code=c, ann_date=a, end_date=e, roe=j, debt_to_assets=40, q_profit_yoy=q*j,
                        ocf_yoy=j-20) for j, c in enumerate(p.codes)
                   for a, e, q in [("20171001", "20170630", 1), ("20180101", "20170930", 2)]]
        pit = rp.financial_pit_arrays(p.dates, p.codes, records)
        groups = np.broadcast_to(np.arange(40) % 10, (len(p.dates), 40))
        members, _ = m.build_pool(p, pit=pit)
        f = m.compute_features(p, members, groups, pit)
        doc = m.model_template("ML2")
        doc["trees"] = [v3.tree_model.flatten_tree(dict(
            split_feature=i, threshold=t, decision_type="<=", missing_type="NaN", default_left=True,
            left_child={"leaf_value": 0.}, right_child={"leaf_value": float(2**i)}))
            for i in range(13) for t in (.25, .5, .75)]
        x = np.stack([m.rank_in_pool(f[n][-1:], members[-1:])[0] for n in doc["names"]], axis=1)
        expected = np.full(40, np.nan)
        expected[members[-1]] = v3.tree_model.predict(v3._as_numpy_model(doc), x[members[-1]])
        mapping = {c: str(j % 10) for j, c in enumerate(p.codes)}
        actual = m.score_midlarge_live(p, basic, list(reversed(records)), mapping, doc)
        np.testing.assert_allclose(actual, expected, atol=1e-7, equal_nan=True)

    @unittest.skipUnless(HAS_LIGHTGBM, "optional LightGBM research dependency")
    def test_real_four_candidate_dev_and_ml3_twenty_day_folds(self):
        m = self.ml()
        with self.directory() as tmp:
            out = Path(tmp)
            complete_disk(out, end="2018-12-28")
            with patch.object(m, "BOOST_ROUNDS", 3), patch.dict(m.LGB_PARAMS, {"min_data_in_leaf": 5}):
                report = m.run_dev(out)
            self.assertEqual(set(report["results"]), {"ML1", "ML2", "ML3", "ML4"})
            self.assertEqual(len(report["results"]["ML3"]["offsets"]), 20)
            for fold in report["results"]["ML3"]["folds"]:
                self.assertEqual(fold["gap"], 21)
                self.assertLess(fold["last_label_exit"], fold["first_test"])
            self.assertFalse((out/m.FINAL_FILE).exists())

    @unittest.skipUnless(HAS_LIGHTGBM, "optional LightGBM research dependency")
    def test_real_tree_export_all_samples_and_numpy_missing_branches(self):
        m = self.ml()
        rng = np.random.default_rng(17)
        x = rng.random((800, 8)).astype(np.float32)
        x[::7, 0] = np.nan
        y = np.nan_to_num(x[:, 0]) + x[:, 1]
        with patch.object(m, "BOOST_ROUNDS", 5), patch.dict(m.LGB_PARAMS, {"min_data_in_leaf": 10}):
            booster = m.fit_model(x, y, np.full(len(y), 1/len(y)))
            doc = m.verified_model_document(booster, [x[:300], x[300:]], "ML1")
        self.assertEqual(doc["verification"]["samples"], len(x))
        self.assertLess(doc["verification"]["max_abs_error"], 1e-5)
        np.testing.assert_allclose(m.predict_document(doc, x), booster.predict(x), atol=1e-5)


if __name__ == "__main__":
    unittest.main()
