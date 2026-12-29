import io
import json
import subprocess
import sys
import unittest
from contextlib import redirect_stdout
from copy import deepcopy

import battle_calibration as bc


class CalibrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = bc.load_observations()

    def test_db(self):
        self.assertEqual(bc.verify_against_db(self.data), [])
        bad = deepcopy(self.data)
        db = bad["db_confirmed"]
        db["commands"]["barrage"]["v_min"] += 1
        db["commands"]["doll"]["effect_values_min"][-1] += 1
        db["characters"]["bunny"]["min"][0] += 1
        db["characters"]["support"]["id"] = -1
        db["positions"].pop()
        db["m_enemy_has_lv_column"] = True
        db["stage2"]["stage"]["proper_level"] = "99"
        db["stage2"]["enemies"]["101103111"]["def"] += 1
        db["stage2"]["enemies"]["101103112"]["hp"] += 1
        errors = " ".join(bc.verify_against_db(bad))
        for field in ("3300011", "3200791", "effect_values_min", "20079", "missing", "layout",
                      "m_enemy_has_lv_column", "101103", "101103111", "101103112"):
            self.assertIn(field, errors)

    def test_provenance(self):
        for key in ("observed", "db_confirmed", "jp_wiki_documented", "inferred"):
            self.assertIsInstance(self.data[key], dict)
        self.assertNotIn("id", self.data["observed"]["stage"])
        self.assertNotIn("id", self.data["observed"]["stage2_and_throw"]["stage2"])
        self.assertEqual(self.data["db_confirmed"]["stage"]["id"], 101102)
        self.assertFalse(self.data["db_confirmed"]["m_enemy_has_lv_column"])
        self.assertIn("no lv column", self.data["db_confirmed"]["m_enemy_schema_note"])
        s2 = self.data["db_confirmed"]["stage2"]
        self.assertEqual(s2["stage"]["id"], 101103)
        self.assertEqual(s2["stage"]["proper_level"], "2")
        self.assertEqual(s2["enemies"]["101103111"]["hp"], 171)
        self.assertEqual(s2["enemies"]["101103111"]["def"], 41)
        self.assertEqual(s2["enemies"]["101103112"]["hp"], 135)
        self.assertEqual(s2["enemies"]["101103112"]["def"], 35)
        self.assertEqual(self.data["inferred"]["inputs"]["normal"]["A"], 69.6)
        self.assertEqual(self.data["inferred"]["inputs"]["pixie_normal_r3"]["A"], 24)
        self.assertEqual(self.data["inferred"]["inputs"]["bunny_normal_r3"]["A"], 102)
        self.assertEqual(self.data["inferred"]["inputs"]["bunny_s2_prinny_normal"]["A"], 102)
        self.assertEqual(self.data["inferred"]["inputs"]["bunny_s2_prinny_normal"]["D"], 35)
        self.assertEqual(self.data["inferred"]["inputs"]["pixie_s2_warrior_crit"]["A"], 24)
        self.assertEqual(self.data["inferred"]["inputs"]["pixie_s2_warrior_crit"]["D"], 41)
        self.assertTrue(self.data["inferred"]["inputs"]["pixie_s2_warrior_crit"]["crit"])
        self.assertEqual(self.data["inferred"]["inputs"]["pixie_s2_warrior_crit"]["crd"], 150)
        self.assertIn("run3", self.data["observed"])
        self.assertIn("stage2_and_throw", self.data["observed"])
        self.assertIn("tower_notes", self.data["jp_wiki_documented"])
        self.assertFalse(self.data["jp_wiki_documented"]["tower_notes"]["popup_split_documented"])
        self.assertIn("tower_r3_w1", self.data["inferred"]["tower_inputs"])
        self.assertIn("tower_r3_w2", self.data["inferred"]["tower_inputs"])
        for s in self.data["observed"]["samples"]:
            self.assertTrue({"A", "D", "power", "variance_rates"}.isdisjoint(s))

    def test_run3_observations(self):
        by_id = {s["id"]: s for s in self.data["observed"]["samples"]}
        self.assertEqual(by_id["pixie_normal_r3"]["totals"], [15, 15, 16])
        self.assertTrue(by_id["pixie_normal_r3"]["clean"])
        self.assertFalse(by_id["pixie_normal_r3"]["crit"])
        self.assertEqual(by_id["bunny_normal_r3"]["totals"], [200, 213])
        self.assertTrue(by_id["bunny_normal_r3"]["clean"])
        self.assertEqual(by_id["tower_r3_w1"]["split"], [116, 112])
        self.assertEqual(by_id["tower_r3_w1"]["totals"], [228])
        self.assertEqual(by_id["tower_r3_w1"]["kind"], "tower_attack")
        self.assertTrue(by_id["tower_r3_w1"]["clean"])
        self.assertEqual(by_id["tower_r3_w2"]["split"], [109, 107])
        self.assertEqual(by_id["tower_r3_w2"]["totals"], [216])
        self.assertEqual(by_id["tower_r3_w2"]["kind"], "tower_attack")
        self.assertTrue(by_id["tower_r3_w2"]["clean"])
        mechanics = self.data["observed"]["run3"]["non_damage_mechanics"]
        self.assertTrue(mechanics["wave_transition_separates_tower"])
        self.assertEqual(mechanics["retreat_before_clear_preserves_pixie_lv"], 1)
        self.assertEqual(mechanics["speed_restored_afterward"], "8x")

    def test_stage2_and_throw_observations(self):
        by_id = {s["id"]: s for s in self.data["observed"]["samples"]}
        bunny_s2 = by_id["bunny_s2_prinny_normal"]
        self.assertTrue(bunny_s2["clean"])
        self.assertFalse(bunny_s2["crit"])
        self.assertEqual(bunny_s2["totals"], [176])

        pixie_s2 = by_id["pixie_s2_warrior_crit"]
        self.assertTrue(pixie_s2["clean"])
        self.assertTrue(pixie_s2["crit"])
        self.assertEqual(pixie_s2["crd"], 150)
        self.assertEqual(pixie_s2["totals"], [17])
        self.assertEqual(pixie_s2["hp_after"], [154])
        self.assertIn("171 - 17 = 154 inferred against DB HP 171", pixie_s2["caveat"])
        self.assertIn("Retreated Wave 2; Pixie still Lv 1 on next deployment", pixie_s2["caveat"])

        throw_s1 = by_id["throw_s1_3unit"]
        self.assertFalse(throw_s1["clean"])
        self.assertEqual(throw_s1["kind"], "throw")
        self.assertEqual(throw_s1["totals"], [363])
        self.assertIn("Not a reversed two-unit Tower Attack sample.", throw_s1["reason"])

    def test_exclusions(self):
        data = deepcopy(self.data)
        excluded = [s for s in data["observed"]["samples"] if not s["clean"]]
        self.assertEqual({s["id"] for s in excluded},
                         {"support", "tower", "missed", "throw_s1_3unit"})
        for sample in excluded:
            sample["totals"] = [999999]
        self.assertEqual(bc.score_models(data), bc.score_models(self.data))
        synthetic = deepcopy(self.data)
        throw_row = next(s for s in synthetic["observed"]["samples"] if s["id"] == "throw_s1_3unit")
        throw_row["clean"] = True
        self.assertEqual(bc.score_models(synthetic), bc.score_models(self.data))
        self.assertEqual(bc.tower_analysis(synthetic)["clean_towers"],
                         bc.tower_analysis(self.data)["clean_towers"])

    def test_crit_multiplier(self):
        self.assertAlmostEqual(
            bc.evaluate_model("jp_wiki_expr", 24, 41, crit=False, crd=150),
            bc.jp_wiki_expr(24, 41), places=6)
        wiki_crit = bc.evaluate_model("jp_wiki_expr", 24, 41, crit=True, crd=150)
        hatena_crit = bc.evaluate_model("jp_hatena_rational", 24, 41, crit=True, crd=150)
        self.assertAlmostEqual(wiki_crit, 16.35, places=2)
        self.assertAlmostEqual(wiki_crit, bc.jp_wiki_expr(24, 41) * 1.5, places=6)
        self.assertAlmostEqual(hatena_crit, 17.63, places=2)
        self.assertAlmostEqual(hatena_crit, bc.hatena(24, 41) * 1.5, places=6)

        scores = bc.score_models(self.data)
        wiki_row = next(r for r in scores["jp_wiki_expr"]["predictions"]
                        if r["id"] == "pixie_s2_warrior_crit")
        self.assertTrue(wiki_row["crit"])
        self.assertEqual(wiki_row["crd"], 150)
        self.assertAlmostEqual(wiki_row["raw"], 16.35, places=2)
        self.assertEqual(wiki_row["predicted"], 16)

        hatena_row = next(r for r in scores["jp_hatena_rational"]["predictions"]
                          if r["id"] == "pixie_s2_warrior_crit")
        self.assertTrue(hatena_row["crit"])
        self.assertEqual(hatena_row["crd"], 150)
        self.assertAlmostEqual(hatena_row["raw"], 17.63, places=2)
        self.assertEqual(hatena_row["predicted"], 17)
        self.assertEqual(hatena_row["error_pct"], 0.0)

    def test_jp_wiki_expr(self):
        self.assertAlmostEqual(bc.jp_wiki_expr(24, 30, power=100, resist=0), 14.85, places=6)
        self.assertAlmostEqual(bc.jp_wiki_expr(102, 30, power=100, resist=0), 207.9, places=6)
        self.assertAlmostEqual(bc.jp_wiki_expr(27, 30, power=120, resist=-25), 25.65, places=6)
        self.assertEqual(bc.jp_wiki_expr(0, 30, power=100, resist=0), 0.0)
        self.assertEqual(bc.jp_wiki_expr(31, 752.4, power=100, resist=0), 0.0)
        self.assertAlmostEqual(bc.MODELS["jp_wiki_expr"](24, 30), 14.85, places=6)
        self.assertAlmostEqual(
            bc.evaluate_model("jp_wiki_expr", 27, 30, power=120, resist=-25), 25.65, places=6
        )

    def test_scores(self):
        scores = bc.score_models(self.data)
        self.assertEqual(scores, bc.score_models(self.data))
        expected = {"current_battle_sim": (0, 0), "jp_wiki_simple": (0, 0),
                    "jp_wiki_expr": (7, 1), "jp_hatena_rational": (9, 1),
                    "linear_2a_minus_d": (9, 1), "candidate_hybrid_piecewise": (7, 0)}
        self.assertEqual(set(scores), set(expected))
        self.assertEqual(set(bc.MODELS), set(expected))
        self.assertEqual(set(bc.POWER_MODELS), set(expected))
        for name, s in scores.items():
            self.assertEqual((s["within_5"], s["zero_accuracy"]), expected[name])
            self.assertEqual(s["n"], 16)
            self.assertEqual(s["zero_count"], 2)
            ids = {r["id"] for r in s["predictions"]}
            self.assertIn("bunny_s2_prinny_normal", ids)
            self.assertIn("pixie_s2_warrior_crit", ids)
            self.assertNotIn("tower_r3_w1", ids)
            self.assertNotIn("tower_r3_w2", ids)
            self.assertNotIn("throw_s1_3unit", ids)
            for row in s["predictions"]:
                self.assertEqual(row["error_pct"] is None, row["observed"] == 0)
        self.assertAlmostEqual(scores["current_battle_sim"]["predictions"][0]["raw"],
                               69.6**2 / 99.6)

    def test_tower_analysis(self):
        tower = bc.tower_analysis(self.data)
        self.assertEqual(tower["hypothesis_status"], "unproven")
        self.assertEqual([t["id"] for t in tower["clean_towers"]], ["tower_r3_w1", "tower_r3_w2"])
        self.assertAlmostEqual(tower["clean_tower_avg"], 222.0)
        self.assertAlmostEqual(tower["observed_solo_sum"], 206.5 + (15 + 15 + 16) / 3)
        self.assertAlmostEqual(tower["observed_solo_sum"], 221.83333333333334)
        self.assertAlmostEqual(tower["clean_towers"][0]["first_popup_pct"], 100 * 116 / 228)
        self.assertAlmostEqual(tower["clean_towers"][1]["first_popup_pct"], 100 * 109 / 216)
        self.assertEqual([t["id"] for t in tower["confounded_towers"]], ["tower"])
        self.assertNotIn("throw_s1_3unit", [t["id"] for t in tower["clean_towers"]])
        self.assertNotIn("throw_s1_3unit", [t["id"] for t in tower["confounded_towers"]])
        self.assertAlmostEqual(tower["confounded_towers"][0]["first_popup_pct"], 100 * 6248 / 12302)
        jp = tower["models"]["jp_wiki_expr"]
        self.assertAlmostEqual(jp["sum_of_solos"], 207.9 + 14.85, places=6)
        self.assertAlmostEqual(jp["sum_atk_first"], bc.jp_wiki_expr(126, 30), places=6)
        self.assertGreater(jp["sum_atk_first"], jp["sum_of_solos"])

    def test_distribution(self):
        self.assertEqual(bc.distribute(44, [9]*11), [4]*11)
        self.assertEqual(bc.distribute(0.01, [9]*11), [1]*11)
        self.assertEqual(bc.distribute(0, [9]*11), [0]*11)
        self.assertEqual(bc.distribute(10, [1, 0, 2]), [3, 0, 6])
        barrage = next(r for r in bc.score_models(self.data)["linear_2a_minus_d"]["predictions"]
                       if r["id"] == "barrage")
        self.assertAlmostEqual(barrage["raw"], 51.6)
        self.assertEqual(barrage["predicted"], 44)
        self.assertEqual(barrage["observed"], 48)

    def test_sheets(self):
        checks = bc.sheet_checks(self.data)
        self.assertEqual(len(checks), 4)
        self.assertTrue(all(c["match"] for c in checks))
        self.assertEqual(checks[1]["expected"], [288,102,101,92,99,55])
        self.assertEqual(checks[2]["expected"], [77,24,19,27,26,48])
        self.assertEqual(checks[2]["factor"], 0.85)

    def test_add_in_memory(self):
        sample = dict(id="test", clean=True, kind="normal", totals=[10])
        inputs = dict(A=10, D=10, power=100, attr=0, resist=0)
        original = deepcopy(self.data)
        updated = bc.add_observation(self.data, sample, inputs)
        sample["totals"][0] = 99
        inputs["A"] = 20
        self.assertEqual(self.data, original)
        row = bc.score_models(updated)["linear_2a_minus_d"]["predictions"][-1]
        self.assertEqual((row["observed"], row["predicted"]), (10, 10))
        crit_updated = bc.add_observation(
            self.data,
            dict(id="test_crit", clean=True, kind="normal", crit=True, crd=150, totals=[15]),
            dict(A=10, D=10, power=100, attr=0, resist=0, crit=True, crd=150))
        crit_row = bc.score_models(crit_updated)["linear_2a_minus_d"]["predictions"][-1]
        self.assertEqual((crit_row["observed"], crit_row["predicted"]), (15, 15))
        for change in (dict(id="normal"), dict(clean=False), dict(totals=[]),
                       dict(totals=[-1]), dict(totals=[True]), dict(clean=1),
                       dict(crit=True), dict(kind="norml"), dict(kind="tower"),
                       dict(A=10), dict(D=10), dict(power=100), dict(attr=0),
                       dict(resist=0), dict(variance_rates=[100])):
            with self.assertRaises(ValueError):
                bc.add_observation(self.data, dict(sample, **change), inputs)
            self.assertEqual(self.data, original)
        for params in (None, {}, dict(inputs, A=float("nan")), dict(inputs, A=float("inf")),
                       dict(inputs, A=-1), dict(inputs, A=True), dict(inputs, D=True),
                       dict(inputs, power=False), dict(inputs, variance_rates=[True]),
                       dict(inputs, command="missing"), dict(inputs, crit=True, crd=150)):
            with self.assertRaises(ValueError):
                bc.add_observation(self.data, sample, params)
            self.assertEqual(self.data, original)
        # Crit/CRD mismatch checks
        crit_cases = [
            (dict(id="c1", clean=True, kind="normal", crit=True, totals=[15]),
             dict(A=10, D=10, power=100, attr=0, resist=0, crit=True, crd=150)),
            (dict(id="c2", clean=True, kind="normal", crit=True, crd=150, totals=[15]),
             dict(A=10, D=10, power=100, attr=0, resist=0, crit=True)),
            (dict(id="c3", clean=True, kind="normal", crit=True, crd=125, totals=[15]),
             dict(A=10, D=10, power=100, attr=0, resist=0, crit=True, crd=150)),
            (dict(id="c4", clean=True, kind="normal", crit=True, crd=150, totals=[15]),
             dict(A=10, D=10, power=100, attr=0, resist=0, crit=False, crd=150)),
            (dict(id="c5", clean=True, kind="normal", crit=True, crd=True, totals=[15]),
             dict(A=10, D=10, power=100, attr=0, resist=0, crit=True, crd=True)),
        ]
        for s_bad, i_bad in crit_cases:
            with self.assertRaises(ValueError):
                bc.add_observation(self.data, s_bad, i_bad)
            self.assertEqual(self.data, original)

    def test_validate_dataset_rules(self):
        bc.validate_dataset(self.data)
        cases = []
        # Unknown/misspelled kind
        d = deepcopy(self.data)
        d["observed"]["samples"][0]["kind"] = "skil"
        cases.append(d)
        # Clean kind="tower"
        d = deepcopy(self.data)
        t = next(s for s in d["observed"]["samples"] if s["id"] == "tower")
        t["clean"] = True
        cases.append(d)
        # Forbidden modeling keys inside observed.samples
        for key in ("A", "D", "power", "attr", "resist", "variance_rates"):
            d = deepcopy(self.data)
            d["observed"]["samples"][0][key] = 1
            cases.append(d)
        # Missing/invalid crit crd consistency
        d = deepcopy(self.data)
        del d["inferred"]["inputs"]["pixie_s2_warrior_crit"]["crd"]
        cases.append(d)
        d = deepcopy(self.data)
        d["observed"]["samples"][0]["crit"] = True
        cases.append(d)
        # Missing/mismatched tower_inputs & bad split
        d = deepcopy(self.data)
        del d["inferred"]["tower_inputs"]["tower_r3_w1"]
        cases.append(d)
        d = deepcopy(self.data)
        tw = next(s for s in d["observed"]["samples"] if s["id"] == "tower_r3_w1")
        tw["split"] = [116]
        cases.append(d)
        d = deepcopy(self.data)
        tw = next(s for s in d["observed"]["samples"] if s["id"] == "tower_r3_w1")
        tw["split"] = [116, float("nan")]
        cases.append(d)
        d = deepcopy(self.data)
        d["inferred"]["tower_inputs"]["tower_r3_w1"]["members"][0]["solo_sample_id"] = "no_such"
        cases.append(d)
        for bad in cases:
            with self.assertRaises(ValueError):
                bc.validate_dataset(bad)

    def test_heterogeneous_tower_grouping_and_validation(self):
        # Missing tower_inputs must fail inside tower_analysis too
        bad = deepcopy(self.data)
        del bad["inferred"]["tower_inputs"]["tower_r3_w2"]
        with self.assertRaises(ValueError):
            bc.tower_analysis(bad)

        # Single homogeneous group preserves backward-compatible top-level keys
        single = bc.tower_analysis(self.data)
        self.assertEqual(len(single["groups"]), 1)
        self.assertEqual(single["inputs"], single["groups"][0]["inputs"])

        # Add a second clean tower with different DEF (35 vs 30)
        new_tower = dict(id="tower_s2_diff_d", run=4, wave=1, kind="tower_attack",
                         clean=True, crit=False, split=[100, 90], totals=[190])
        new_inputs = dict(
            members=[
                dict(actor="bunny", solo_sample_id="bunny_normal_r3", A=102),
                dict(actor="pixie", solo_sample_id="pixie_normal_r3", A=24),
            ],
            D=35, power=100, attr=0, resist=0,
        )
        multi_data = bc.add_observation(self.data, new_tower, new_inputs)
        multi = bc.tower_analysis(multi_data)
        self.assertEqual(len(multi["groups"]), 2)
        self.assertIsNone(multi["inputs"])
        self.assertEqual(multi["models"], {})
        g1, g2 = multi["groups"]
        self.assertEqual([t["id"] for t in g1["clean_towers"]], ["tower_r3_w1", "tower_r3_w2"])
        self.assertEqual(g1["inputs"]["D"], 30)
        self.assertEqual([t["id"] for t in g2["clean_towers"]], ["tower_s2_diff_d"])
        self.assertEqual(g2["inputs"]["D"], 35)
        expected_g2_wiki = bc.jp_wiki_expr(102, 35) + bc.jp_wiki_expr(24, 35)
        self.assertAlmostEqual(g2["models"]["jp_wiki_expr"]["sum_of_solos"], expected_g2_wiki, places=6)
        self.assertNotAlmostEqual(g1["models"]["jp_wiki_expr"]["sum_of_solos"],
                                  g2["models"]["jp_wiki_expr"]["sum_of_solos"], places=2)

        buf = io.StringIO()
        with redirect_stdout(buf):
            bc.report(dict(
                db_verified=True, models=bc.score_models(multi_data),
                tower_analysis=multi, unit_sheets=bc.sheet_checks(multi_data),
                excluded=[s for s in multi_data["observed"]["samples"] if not s["clean"]],
            ))
        out = buf.getvalue()
        self.assertIn("Group 1", out)
        self.assertIn("Group 2", out)
        self.assertIn("tower_s2_diff_d", out)

    def test_report_handles_empty_and_no_zero_datasets(self):
        # Empty dataset: all metrics None -> n/a, no TypeError
        empty_data = deepcopy(self.data)
        empty_data["observed"]["samples"] = []
        empty_data["inferred"]["inputs"] = {}
        empty_data["inferred"]["tower_inputs"] = {}
        buf = io.StringIO()
        with redirect_stdout(buf):
            bc.report(dict(
                db_verified=True, models=bc.score_models(empty_data),
                tower_analysis=bc.tower_analysis(empty_data),
                unit_sheets=bc.sheet_checks(empty_data),
                excluded=[],
            ))
        out = buf.getvalue()
        self.assertIn("n/a", out)
        self.assertIn("(no solo predictions)", out)

        # No-zero dataset: zero_accuracy is None -> n/a, no TypeError
        no_zero = deepcopy(self.data)
        no_zero["observed"]["samples"] = [
            s for s in no_zero["observed"]["samples"] if s["kind"] != "zero_damage"
        ]
        scores = bc.score_models(no_zero)
        self.assertTrue(all(s["zero_accuracy"] is None for s in scores.values()))
        buf = io.StringIO()
        with redirect_stdout(buf):
            bc.report(dict(
                db_verified=True, models=scores,
                tower_analysis=bc.tower_analysis(no_zero),
                unit_sheets=bc.sheet_checks(no_zero),
                excluded=[s for s in no_zero["observed"]["samples"] if not s["clean"]],
            ))
        self.assertIn("n/a", buf.getvalue())

    def test_cli(self):
        def run(flag):
            return subprocess.check_output([sys.executable, "-B", bc.__file__, flag],
                                           encoding="utf-8")
        report = run("--report")
        for text in ("DB verified", "Excluded diagnostics", "マニエール", "unproven",
                     "jp_wiki_expr", "Tower analysis", "sum_of_solos", "sum_atk_first",
                     "confounded tower", "bunny_s2_prinny_normal", "pixie_s2_warrior_crit",
                     "CRIT (crd=150%)", "throw_s1_3unit",
                     "Not a reversed two-unit Tower Attack sample"):
            self.assertIn(text, report)
        result = json.loads(run("--json"))
        self.assertTrue(result["db_verified"])
        self.assertEqual(result["models"], bc.score_models(self.data))
        self.assertEqual(result["models"]["jp_wiki_expr"]["n"], 16)
        self.assertIn("jp_wiki_expr", result["models"])
        self.assertEqual(result["tower_analysis"], bc.tower_analysis(self.data))
        self.assertIn("throw_s1_3unit", {s["id"] for s in result["excluded"]})


if __name__ == "__main__":
    unittest.main()
