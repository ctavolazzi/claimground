"""Unit tests for claimground_lib (stdlib only)."""

import copy
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

import claimground_lib as cg

REPO_ROOT = Path(__file__).resolve().parent.parent
EXAMPLES_DIR = REPO_ROOT / "examples"


def _minimal_closed_state():
    return {
        "nodes": [
            {"id": "c1", "text": "Widget A costs less than widget B"},
            {"id": "c2", "text": "Widget A sells for $10"},
            {"id": "c3", "text": "Widget B sells for $25"},
        ],
        "edges": [
            {"kind": "need", "src": "c1", "dst": "c2"},
            {"kind": "need", "src": "c1", "dst": "c3"},
            {"kind": "ground", "claim": "c2", "source": "s1",
             "locator": "pricing table", "quote": "Widget A is $10 per unit."},
            {"kind": "ground", "claim": "c3", "source": "s2",
             "locator": "catalog page 4", "quote": "Widget B lists at $25."},
        ],
        "sources": [
            {"id": "s1", "ref": "Vendor A price sheet", "bears_on": "c2"},
            {"id": "s2", "ref": "Vendor B catalog", "bears_on": "c3"},
        ],
        "grades": [
            {"source": "s1", "grade": "LIVE", "date": "2026-08-04"},
            {"source": "s2", "grade": "LIVE", "date": "2026-08-04"},
        ],
        "holes": [],
        "linchpin": ["c2"],
        "leaves": ["c2", "c3"],
        "specs": [],
        "bindings": [],
        "prose": [],
        "trail": [],
        "done": [],
    }


def _run_cli(*args):
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = cg.main(["claimground"] + list(args))
    out = buf.getvalue().strip()
    try:
        parsed = json.loads(out)
    except json.JSONDecodeError:
        parsed = out
    return rc, parsed


class TestValidateAndClose(unittest.TestCase):

    def test_validate_minimal_ok(self):
        checks = cg.validate(_minimal_closed_state())
        self.assertTrue(all(c["ok"] for c in checks), checks)

    def test_validate_rejects_need_cycle(self):
        state = {
            "nodes": [
                {"id": "c1", "text": "Root claim"},
                {"id": "c2", "text": "Branch A"},
                {"id": "c3", "text": "Branch B"},
            ],
            "edges": [
                {"kind": "need", "src": "c1", "dst": "c2"},
                {"kind": "need", "src": "c2", "dst": "c3"},
                {"kind": "need", "src": "c3", "dst": "c2"},
            ],
            "sources": [],
            "grades": [],
        }
        checks = {c["check"]: c for c in cg.validate(state)}
        self.assertFalse(checks["edges.acyclic"]["ok"])
        self.assertIn("c2->c3->c2", checks["edges.acyclic"]["detail"])
        self.assertFalse(cg.fully_grounded(state, "c1"))
        res = cg.try_close(state)
        self.assertEqual(res[0], "BROKEN")
        self.assertEqual(res[2], "need cycle")

    def test_try_close_partial_branch_cycle_breaks(self):
        state = _minimal_closed_state()
        state["nodes"].extend([
            {"id": "c4", "text": "Circular premise 1"},
            {"id": "c5", "text": "Circular premise 2"},
        ])
        state["edges"].extend([
            {"kind": "need", "src": "c1", "dst": "c4"},
            {"kind": "need", "src": "c4", "dst": "c5"},
            {"kind": "need", "src": "c5", "dst": "c4"},
        ])
        res = cg.try_close(state)
        self.assertEqual(res[0], "BROKEN")
        self.assertEqual(res[2], "need cycle")

    def test_try_close_empty_and_floating(self):
        empty = {"nodes": [], "edges": [], "sources": [], "grades": [],
                 "holes": [], "linchpin": [], "leaves": [], "specs": [],
                 "bindings": [], "prose": [], "trail": [], "done": []}
        self.assertEqual(cg.try_close(empty), ("OPEN", []))

        st = _minimal_closed_state()
        st["edges"] = [e for e in st["edges"] if e.get("claim") != "c3"]
        self.assertEqual(cg.try_close(st), ("OPEN", ["c3"]))

    def test_try_close_walled_or_dead_non_linchpin_leaf_stays_open(self):
        # WALLED grounds nothing: a non-linchpin leaf with only a WALLED or
        # DEAD or ungraded source must NOT close as CLOSED.
        for grade in ("WALLED", "DEAD", None):
            st = _minimal_closed_state()
            st["grades"] = [{"source": "s1", "grade": "LIVE"}]
            if grade is not None:
                st["grades"].append({"source": "s2", "grade": grade})
            res = cg.try_close(st)
            self.assertEqual(res, ("OPEN", ["c3"]), f"grade={grade}")

    def test_try_close_bare_linchpin_breaks(self):
        st = _minimal_closed_state()
        st["grades"] = [
            {"source": "s1", "grade": "WALLED"},
            {"source": "s2", "grade": "LIVE"},
        ]
        self.assertEqual(cg.try_close(st), ("BROKEN", "c2", "linchpin bare"))

    def test_try_close_hole_on_need_chain_breaks_but_hole_on_attack_does_not(self):
        st = _minimal_closed_state()
        st["nodes"].append({"id": "a1", "text": "Unfounded counter-claim"})
        st["edges"].append({"kind": "attack", "src": "c1", "dst": "a1"})
        st["holes"].append({"claim": "a1", "why": "No evidence exists"})
        self.assertEqual(cg.try_close(st), ("CLOSED",))

        st2 = _minimal_closed_state()
        st2["holes"].append({"claim": "c3", "why": "Catalog disappeared"})
        self.assertEqual(cg.try_close(st2), ("BROKEN", "c3", "ungroundable"))

    def test_try_close_unanswered_attack_breaks_answered_closes(self):
        st = _minimal_closed_state()
        st["nodes"].append({"id": "a1", "text": "Hidden shipping fee doubles cost"})
        st["edges"].extend([
            {"kind": "attack", "src": "c3", "dst": "a1"},
            {"kind": "ground", "claim": "a1", "source": "s3", "locator": "FAQ"},
        ])
        st["sources"].append({"id": "s3", "ref": "Shipping FAQ", "bears_on": "a1"})
        st["grades"].append({"source": "s3", "grade": "LIVE"})
        # Target c3 is grounded, so attack is answered -> CLOSED
        self.assertEqual(cg.try_close(st), ("CLOSED",))

        # Now make target c3 unlive (WALLED) -> attack stands -> BROKEN
        st["grades"].append({"source": "s2", "grade": "WALLED"})
        self.assertEqual(cg.try_close(st), ("BROKEN", "c3", "attack stands"))

    def test_per_claim_dual_testimony_and_regrade(self):
        st = _minimal_closed_state()
        # s1 grounds both c2 and c3
        st["edges"] = [
            {"kind": "need", "src": "c1", "dst": "c2"},
            {"kind": "need", "src": "c1", "dst": "c3"},
            {"kind": "ground", "claim": "c2", "source": "s1", "locator": "p1"},
            {"kind": "ground", "claim": "c3", "source": "s1", "locator": "p2"},
        ]
        st["grades"] = [
            {"source": "s1", "grade": "LIVE"},
            {"source": "s1", "grade": "SAYS_OTHERWISE", "claim": "c3"},
        ]
        # c2 remains LIVE while c3 is contradicted
        self.assertEqual(cg.latest_grade(st, "s1", "c2"), "LIVE")
        self.assertEqual(cg.latest_grade(st, "s1", "c3"), "SAYS_OTHERWISE")
        self.assertTrue(cg._live_grounded(st, "c2"))
        self.assertFalse(cg._live_grounded(st, "c3"))
        self.assertEqual(cg.try_close(st), ("BROKEN", "c3", "source contradicts"))

        # Source-wide LIVE appended after claim-specific SAYS_OTHERWISE does NOT erase contradiction
        st["grades"].append({"source": "s1", "grade": "LIVE"})
        self.assertEqual(cg.latest_grade(st, "s1", "c3"), "SAYS_OTHERWISE")
        self.assertEqual(cg._contradicted(st, "c3"), "s1")

        # Dual-testimony Sources table annotates per-claim grade when it differs from source-wide grade
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "dual.html"
            cg.render(st, out)
            html_out = out.read_text(encoding="utf-8")
            self.assertIn("<a href='#claim-c3'>c3</a> @ p2 <span class='badge so'>SAYS_OTHERWISE</span>", html_out)
            self.assertIn("c3 @ p2 [SAYS_OTHERWISE]", html_out)

        # Explicit claim-scoped re-grade to LIVE clears the contradiction
        st["grades"].append({"source": "s1", "grade": "LIVE", "claim": "c3"})
        self.assertIsNone(cg._contradicted(st, "c3"))
        self.assertEqual(cg.try_close(st), ("CLOSED",))

        # A claim-scoped SAYS_OTHERWISE followed by source-wide DEAD clears contradiction
        st["grades"].append({"source": "s1", "grade": "SAYS_OTHERWISE", "claim": "c3"})
        self.assertEqual(cg._contradicted(st, "c3"), "s1")
        st["grades"].append({"source": "s1", "grade": "DEAD"})
        self.assertIsNone(cg._contradicted(st, "c3"))

    def test_validate_rejects_attack_cycle_and_unknown_grade_claim(self):
        st = _minimal_closed_state()
        st["edges"].append({"kind": "attack", "src": "c2", "dst": "c1"})
        st["grades"].append({"source": "s1", "grade": "LIVE", "claim": "c999"})
        checks = {c["check"]: c for c in cg.validate(st)}
        self.assertFalse(checks["edges.acyclic"]["ok"])
        self.assertFalse(checks["grades.wellformed"]["ok"])


class TestFiveLayerCheck(unittest.TestCase):

    def _planned_state(self):
        st = _minimal_closed_state()
        specs = cg.plan_passages(st)
        cg.materialize(st, specs)
        return st

    def test_layer1_mechanical_checks(self):
        st = self._planned_state()
        recs = {r["check"]: r for r in cg.mechanical(st, "short", 100)}
        self.assertFalse(recs["words.in_range"]["ok"])

        em_dash = "\u2014"
        recs = {r["check"]: r for r in cg.mechanical(st, "a " + em_dash + " b [src:s99]", 4)}
        self.assertFalse(recs["banned.absent"]["ok"])
        self.assertFalse(recs["refs.resolve"]["ok"])

        recs = {r["check"]: r for r in cg.mechanical(st, "Widget A sells for $10 [src:s1].", 6)}
        self.assertTrue(all(r["ok"] for r in recs.values()))

    def test_layer2_extraction_and_typographic_quotes(self):
        self.assertEqual(len(cg.extract("There is no cheaper widget.")), 1)
        self.assertEqual(len(cg.extract("She said \u201cwidget price holds\u201d today.")), 1)
        self.assertEqual(len(cg.extract("Simple transitional note.")), 0)

    def test_layer3_aliases_and_fused_sentences(self):
        st = self._planned_state()
        st["nodes"][0]["aliases"] = ["A beats B on price"]
        st["nodes"][2]["aliases"] = ["retails"]
        an = cg.analyze(st, "A beats B on price. Widget B retails for $25.", ["c1", "c3"])
        self.assertEqual(an["unmapped"], [])
        self.assertTrue(an["mapping"]["c1"])
        self.assertTrue(an["mapping"]["c3"])

        # Short synonym aliases cannot double-count to spoof an incomplete claim
        st["nodes"][2]["aliases"] = ["retails", "lists", "trades"]
        an_pad = cg.analyze(st, "Sells retails lists trades.", ["c3"])
        self.assertEqual(an_pad["mapping"]["c3"], [])

        # Fused sentence expressing two claims maps to both
        an_fused = cg.analyze(
            st,
            "Widget A costs less than widget B, and widget B sells for $25.",
            ["c1", "c3"],
        )
        self.assertEqual(an_fused["unmapped"], [])
        self.assertEqual(an_fused["mapping"]["c1"], [0])
        self.assertEqual(an_fused["mapping"]["c3"], [0])

        # Unmapped checkable sentence fails layer 3
        an_bad = cg.analyze(st, "Widget B sells for $25. Studies show widget C doubles output.", ["c1", "c3"])
        self.assertEqual(len(an_bad["unmapped"]), 1)

    def test_layer4_coverage_catches_silent_omission(self):
        st = self._planned_state()
        an = cg.analyze(st, "Widget B sells for $25.", ["c1", "c3"])
        uncovered = [c for c in ["c1", "c3"] if not an["mapping"][c]]
        self.assertEqual(uncovered, ["c1"])

    def test_layer5_numerals_strip_src_pointers_but_catch_version_drift(self):
        st = self._planned_state()
        st["nodes"][1]["text"] = "FarmBot v18 sells for $10"
        text = "FarmBot v18 sells for $10 [src:s1]."
        an = cg.analyze(st, text, ["c2"])
        num_bad, quote_bad = cg.custody_checks(st, an, ["c2"])
        self.assertEqual(num_bad, [])
        self.assertEqual(quote_bad, [])

        # Drifted price is caught
        drifted = "FarmBot v18 sells for $12 [src:s1]."
        an_drift = cg.analyze(st, drifted, ["c2"])
        num_bad, _ = cg.custody_checks(st, an_drift, ["c2"])
        self.assertEqual(len(num_bad), 1)
        self.assertIn("12", num_bad[0])

        # Drifted model/version number (v18 -> v19) is ALSO caught
        ver_drift = "FarmBot v19 sells for $10 [src:s1]."
        an_vdrift = cg.analyze(st, ver_drift, ["c2"])
        num_bad, _ = cg.custody_checks(st, an_vdrift, ["c2"])
        self.assertEqual(len(num_bad), 1)
        self.assertIn("19", num_bad[0])

    def test_layer5_quotes_ascii_and_curly(self):
        st = self._planned_state()
        ok_text = 'Widget A sells for $10, per "Widget A is $10 per unit."'
        an_ok = cg.analyze(st, ok_text, ["c2"])
        _, q_bad = cg.custody_checks(st, an_ok, ["c2"])
        self.assertEqual(q_bad, [])

        # Curly quote matching recorded quote passes
        curly_ok = "Widget A sells for $10, per \u201cWidget A is $10 per unit.\u201d"
        an_cok = cg.analyze(st, curly_ok, ["c2"])
        _, q_bad = cg.custody_checks(st, an_cok, ["c2"])
        self.assertEqual(q_bad, [])

        # Invented curly quote fails custody
        curly_bad = "Widget A sells for $10, per \u201cfabricated vendor promise\u201d."
        an_cbad = cg.analyze(st, curly_bad, ["c2"])
        _, q_bad = cg.custody_checks(st, an_cbad, ["c2"])
        self.assertEqual(q_bad, ["fabricated vendor promise"])


class TestRenderingAndExports(unittest.TestCase):

    def test_empty_and_cyclic_states_render_safely(self):
        empty = {"nodes": [], "edges": [], "sources": [], "grades": [],
                 "holes": [], "linchpin": [], "leaves": [], "specs": [],
                 "bindings": [], "prose": [], "trail": [], "done": []}
        self.assertEqual(cg.to_argdown(empty), "")
        self.assertEqual(cg.map_svg_standalone(empty), "")
        self.assertIn("claimground replay", cg.to_replay(empty))
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "empty.html"
            cg.render(empty, out)
            self.assertIn("UNDECIDED", out.read_text(encoding="utf-8"))

        cyclic = _minimal_closed_state()
        cyclic["edges"].append({"kind": "need", "src": "c2", "dst": "c1"})
        self.assertIn("(cycle)", cg.to_argdown(cyclic))
        self.assertIn("BROKEN", cg.to_replay(cyclic))
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "cyclic.html"
            cg.render(cyclic, out)
            self.assertIn("(cycle)", out.read_text(encoding="utf-8"))

    def test_duplicate_ground_edges_get_unique_svg_and_replay_ids(self):
        st = _minimal_closed_state()
        st["edges"].append({
            "kind": "ground", "claim": "c2", "source": "s1",
            "locator": "appendix B", "quote": "Confirmed $10 list price."
        })
        _, _, body = cg._svg_parts(st, links=True)
        self.assertIn('id="mg-c2-s1"', body)
        self.assertIn('id="mg-c2-s1-2"', body)
        steps = cg._replay_steps(st)
        shown = [el for step in steps for el in step["show"]]
        self.assertIn("mg-c2-s1", shown)
        self.assertIn("mg-c2-s1-2", shown)


class TestExamplesAndCLI(unittest.TestCase):

    def test_all_shipped_examples(self):
        cases = [
            (EXAMPLES_DIR / "state.json", "CLOSED", "SUPPORTED"),
            (EXAMPLES_DIR / "state-refuted.json", "BROKEN", "REFUTED(c3: source contradicts)"),
            (EXAMPLES_DIR / "johnny-autoseed-cost" / "state.json", "BROKEN", "REFUTED(c6: ungroundable)"),
            (EXAMPLES_DIR / "robot-cost-gap" / "state.json", "CLOSED", "SUPPORTED"),
        ]
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            for idx, (path, expected_close, expected_verdict) in enumerate(cases):
                rc, val = _run_cli("validate", str(path))
                self.assertEqual(rc, 0, f"{path}: {val}")
                self.assertTrue(val["ok"])

                rc, cls = _run_cli("close", str(path))
                self.assertEqual(rc, 0)
                self.assertEqual(cls["state"], expected_close)

                rc, verd = _run_cli("verdict", str(path))
                self.assertEqual(rc, 0)
                self.assertEqual(verd["verdict"], expected_verdict)

                state = cg._load(path)
                for sp in state["specs"]:
                    rc, chk = _run_cli("check", str(path), sp["id"])
                    self.assertEqual(rc, 0, f"{path} {sp['id']}: {chk}")
                    self.assertTrue(chk["ok"])

                for cmd, ext in (("render", ".html"), ("map", ".svg"),
                                 ("argdown", ".argdown"), ("replay", "-replay.html")):
                    out = tdp / f"ex{idx}{ext}"
                    rc, res = _run_cli(cmd, str(path), str(out))
                    self.assertEqual(rc, 0, res)
                    self.assertTrue(out.exists() and out.stat().st_size > 0)

    def test_cli_nonzero_exit_codes_and_error_handling(self):
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            # Nonexistent state file
            rc, res = _run_cli("validate", str(tdp / "missing.json"))
            self.assertEqual(rc, 1)
            self.assertIn("error", res)

            # Invalid state returns rc=1 on validate
            bad = tdp / "bad.json"
            bad.write_text(json.dumps({"nodes": []}), encoding="utf-8")
            rc, res = _run_cli("validate", str(bad))
            self.assertEqual(rc, 1)
            self.assertFalse(res["ok"])

            # Valid state with missing args / unknown spec returns rc=1 cleanly
            good = tdp / "good.json"
            good.write_text(json.dumps(_minimal_closed_state()), encoding="utf-8")
            rc, res = _run_cli("render", str(good))
            self.assertEqual(rc, 1)
            self.assertIn("error", res)

            rc, res = _run_cli("check", str(good), "p999")
            self.assertEqual(rc, 1)
            self.assertIn("unknown spec", res["error"])

            rc, res = _run_cli("gif", str(good), str(tdp / "out.gif"), "notanint")
            self.assertEqual(rc, 1)
            self.assertIn("error", res)

    def test_end_to_end_cli_phase1_to_phase2(self):
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            st_path = tdp / "state.json"
            st_path.write_text(json.dumps(_minimal_closed_state()), encoding="utf-8")

            rc, _ = _run_cli("validate", str(st_path))
            self.assertEqual(rc, 0)
            rc, res = _run_cli("plan", str(st_path), "--apply")
            self.assertEqual(rc, 0)
            self.assertTrue(res["applied"])

            p1 = tdp / "p1.txt"
            p1.write_text(
                "Widget A costs less than widget B across standard pricing. "
                "Widget B sells for $25 [src:s2].",
                encoding="utf-8",
            )
            p2 = tdp / "p2.txt"
            p2.write_text(
                "Widget A sells for $10 [src:s1], per \"Widget A is $10 per unit.\"",
                encoding="utf-8",
            )

            self.assertEqual(_run_cli("fill", str(st_path), "p1", str(p1))[0], 0)
            self.assertEqual(_run_cli("fill", str(st_path), "p2", str(p2))[0], 0)

            rc1, r1 = _run_cli("check", str(st_path), "p1", "--accept")
            self.assertEqual(rc1, 0, r1)
            self.assertTrue(r1["accepted"])
            rc2, r2 = _run_cli("check", str(st_path), "p2", "--accept")
            self.assertEqual(rc2, 0, r2)
            self.assertTrue(r2["accepted"])

            rc, v = _run_cli("verdict", str(st_path))
            self.assertEqual(rc, 0)
            self.assertEqual(v["verdict"], "SUPPORTED")
            self.assertIn("judgments", v)
            self.assertGreaterEqual(v["judgments"]["total"], 2)


class TestComputedClaimsAndTelemetry(unittest.TestCase):

    def _computed_state(self, expr="(7995 / 4) > (17.15 * 10)"):
        return {
            "nodes": [
                {"id": "c1", "text": "Robot cost per bed exceeds ten times hourly labor"},
                {"id": "c2", "text": "Robot costs $7,995 and covers 4 beds"},
                {"id": "c3", "text": "Hired labor costs $17.15 per hour"},
                {
                    "id": "c4",
                    "text": "Robot amortization of $1,998.75 per bed exceeds $171.50",
                    "kind": "computed",
                    "derivation": {
                        "inputs": ["c2", "c3"],
                        "formula": "7995 / 4 = 1998.75 vs 17.15 * 10 = 171.50",
                        "expr": expr,
                    },
                },
            ],
            "edges": [
                {"kind": "need", "src": "c1", "dst": "c2"},
                {"kind": "need", "src": "c1", "dst": "c3"},
                {"kind": "need", "src": "c1", "dst": "c4"},
                {"kind": "ground", "claim": "c2", "source": "s1",
                 "locator": "pricing", "quote": "Genesis XL costs $7,995 for 4 beds."},
                {"kind": "ground", "claim": "c3", "source": "s2",
                 "locator": "wage table", "quote": "Median wage is $17.15 per hour."},
            ],
            "sources": [
                {"id": "s1", "ref": "Vendor pricing", "bears_on": "c2"},
                {"id": "s2", "ref": "BLS wages", "bears_on": "c3"},
            ],
            "grades": [
                {"source": "s1", "grade": "LIVE", "date": "2026-08-04"},
                {"source": "s2", "grade": "LIVE", "date": "2026-08-04"},
            ],
            "holes": [],
            "linchpin": ["c4"],
            "leaves": ["c2", "c3", "c4"],
            "specs": [],
            "bindings": [],
            "prose": [],
            "trail": [
                {"event": "grade", "source": "s1", "judgments": 2},
                {"event": "grade", "source": "s2", "judgments": 2},
                {"event": "compute", "claim": "c4", "judgments": 1},
            ],
            "done": [],
        }

    def test_eval_derivation_safe_and_rejects_code_execution(self):
        self.assertAlmostEqual(cg.eval_derivation("7995 / 4"), 1998.75)
        self.assertTrue(cg.eval_derivation("(7995 / 4) > (17.15 * 10)"))
        self.assertFalse(cg.eval_derivation("(7995 / 4) < 17.15"))
        self.assertTrue(cg.eval_derivation("1 < 2 < 3"))
        for bad in (
            "__import__('os').system('echo hi')",
            "open('/etc/passwd')",
            "x + 1",
            "1 / 0",
            "2 ** 10000",
            "'abc'",
            "True",
        ):
            with self.assertRaises(ValueError, msg=f"should reject {bad!r}"):
                cg.eval_derivation(bad)

    def test_computed_true_closes_and_false_refutes(self):
        st_ok = self._computed_state("(7995 / 4) > (17.15 * 10)")
        self.assertTrue(all(c["ok"] for c in cg.validate(st_ok)))
        self.assertEqual(cg.floating(st_ok), [])
        self.assertEqual(cg.try_close(st_ok), ("CLOSED",))

        # False expression refutes mechanically in phase 1
        st_false = self._computed_state("(7995 / 4) < 17.15")
        self.assertTrue(all(c["ok"] for c in cg.validate(st_false)))
        self.assertEqual(cg.try_close(st_false), ("BROKEN", "c4", "derivation false"))

        # Ungrounded input breaks computed linchpin
        st_unlive = self._computed_state("(7995 / 4) > (17.15 * 10)")
        st_unlive["grades"].append({"source": "s2", "grade": "WALLED"})
        self.assertFalse(cg._live_grounded(st_unlive, "c4"))
        self.assertEqual(cg.try_close(st_unlive), ("BROKEN", "c4", "linchpin bare"))

    def test_computed_validation_and_derive_cycle(self):
        st = self._computed_state()
        st["nodes"][1]["kind"] = "computed"
        st["nodes"][1]["derivation"] = {"inputs": ["c4"], "formula": "cyclic"}
        checks = {c["check"]: c for c in cg.validate(st)}
        self.assertFalse(checks["edges.acyclic"]["ok"])
        self.assertEqual(cg.try_close(st)[2], "need cycle")

        bad = self._computed_state("1 / 0")
        checks = {c["check"]: c for c in cg.validate(bad)}
        self.assertFalse(checks["computed.wellformed"]["ok"])

    def test_computed_custody_inherits_input_numerals_and_renders(self):
        st = self._computed_state()
        specs = cg.plan_passages(st)
        cg.materialize(st, specs)
        lp_spec = next(s for s in st["specs"] if s["label"] == "linchpin")
        prose = (
            "Robot amortization of $1,998.75 per bed exceeds $171.50, "
            "derived from $7,995 across 4 beds versus $17.15 per hour."
        )
        an = cg.analyze(st, prose, lp_spec["claims"])
        num_bad, quote_bad = cg.custody_checks(st, an, lp_spec["claims"])
        self.assertEqual(num_bad, [])
        self.assertEqual(quote_bad, [])

        # Drifted numeral in computed claim prose is still caught
        bad_prose = "Robot amortization of $1,998.75 per bed exceeds $999.00."
        an_bad = cg.analyze(st, bad_prose, lp_spec["claims"])
        num_bad, _ = cg.custody_checks(st, an_bad, lp_spec["claims"])
        self.assertEqual(len(num_bad), 1)
        self.assertIn("999.00", num_bad[0])

        # Argdown, SVG, replay, and HTML report include computed derivation metadata
        argdown = cg.to_argdown(st)
        self.assertIn("#computed", argdown)
        self.assertIn("1998.75", argdown)
        steps = cg._replay_steps(st)
        self.assertTrue(any(s["k"] == "COMPUTE" for s in steps))
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "computed.html"
            cg.render(st, out)
            page = out.read_text(encoding="utf-8")
            self.assertIn('id="md-c4-c2"', page)
            self.assertIn('id="md-c4-c3"', page)
            self.assertIn("COMPUTED", page)
            self.assertIn("5 (1.7/leaf)", page)

    def test_judgment_stats_explicit_and_inferred_and_validation(self):
        st = self._computed_state()
        js = cg.judgment_stats(st)
        self.assertEqual(js["source"], "explicit")
        self.assertEqual(js["total"], 5)
        self.assertEqual(js["leaves"], 3)
        self.assertAlmostEqual(js["per_leaf"], 1.67)

        # Inferred fallback when trail has no explicit judgments
        st["trail"] = [{"event": "work_across", "source": "s1"}]
        js_inf = cg.judgment_stats(st)
        self.assertEqual(js_inf["source"], "inferred")
        self.assertEqual(js_inf["total"], 4)  # 2 grades + 0 holes + 1 work_across + 1 computed

        # Invalid judgments value fails validation
        st["trail"].append({"event": "grade", "judgments": -1})
        checks = {c["check"]: c for c in cg.validate(st)}
        self.assertFalse(checks["trail.judgments"]["ok"])


class TestCacheFetchVerifyAndMobileBeats(unittest.TestCase):

    def test_verify_cache_exact_segmented_drifted_and_dom_fallback(self):
        state = {
            "nodes": [
                {"id": "c1", "text": "Widget works"},
                {"id": "c2", "text": "Widget costs $10"},
                {"id": "c3", "text": "Widget measures 2m by 4m"},
                {"id": "c4", "text": "JS widget lasts 5 years"},
                {"id": "c5", "text": "Fabricated claim"},
            ],
            "edges": [
                {"kind": "need", "src": "c1", "dst": "c2"},
                {"kind": "need", "src": "c1", "dst": "c3"},
                {"kind": "need", "src": "c1", "dst": "c4"},
                {"kind": "need", "src": "c1", "dst": "c5"},
                {"kind": "ground", "claim": "c2", "source": "s1",
                 "locator": "pricing", "quote": "Widget costs $10.00"},
                {"kind": "ground", "claim": "c3", "source": "s1",
                 "locator": "specs", "quote": "Width: 2m; Length: 4m"},
                {"kind": "ground", "claim": "c4", "source": "s2",
                 "locator": "warranty", "quote": "Rated for 5 years"},
                {"kind": "ground", "claim": "c5", "source": "s1",
                 "locator": "nowhere", "quote": "Guaranteed for 99 years"},
            ],
            "sources": [
                {"id": "s1", "ref": "Spec page", "bears_on": "c2, c3, c5"},
                {"id": "s2", "ref": "JS app page", "bears_on": "c4"},
            ],
            "grades": [
                {"source": "s1", "grade": "LIVE"},
                {"source": "s2", "grade": "LIVE"},
            ],
            "holes": [],
            "linchpin": ["c2"],
            "leaves": ["c2", "c3", "c4", "c5"],
            "specs": [],
            "bindings": [],
            "prose": [],
            "trail": [],
            "done": [],
        }
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td) / "cache"
            cdir.mkdir()
            (cdir / "s1-spec.html").write_text(
                "<html><body><p>Widget costs $10.00</p>"
                "<ul><li>Width: 2m</li><li>Length: 4m</li></ul></body></html>",
                encoding="utf-8",
            )
            # s2 raw HTML is an empty JS shell, while s2-js.dom.txt has rendered DOM text
            (cdir / "s2-js.html").write_text(
                "<html><body><div id='root'></div><script>render()</script></body></html>",
                encoding="utf-8",
            )
            (cdir / "s2-js.dom.txt").write_text("Rated for 5 years outdoors.", encoding="utf-8")

            res = cg.verify_cache(state, cdir)
            self.assertFalse(res["ok"])
            self.assertEqual(res["counts"]["exact"], 2)      # c2 via HTML, c4 via DOM
            self.assertEqual(res["counts"]["segmented"], 1)  # c3 joined across <li>
            self.assertEqual(res["counts"]["drifted"], 1)    # c5 fabricated quote
            by_claim = {c["claim"]: c for c in res["checks"]}
            self.assertEqual(by_claim["c2"]["status"], "EXACT")
            self.assertEqual(by_claim["c3"]["status"], "SEGMENTED")
            self.assertEqual(by_claim["c4"]["status"], "EXACT")
            self.assertEqual(by_claim["c4"]["file"], "s2-js.dom.txt")
            self.assertEqual(by_claim["c5"]["status"], "DRIFTED")

            # Render surfaces SHA-256 + bytes verified + quote drift badges
            out = Path(td) / "report.html"
            cg.render(state, out, cache_dir=cdir)
            html_out = out.read_text(encoding="utf-8")
            self.assertIn("cached · sha256:", html_out)
            self.assertIn("bytes verified", html_out)
            self.assertIn("quote drift", html_out)

    def test_fetch_sources_local_http_and_walled_detection(self):
        import gzip
        import http.server
        import threading

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/ok":
                    body = gzip.compress(
                        "<html><body><h1>Price</h1><p>Unit sells for £42.</p></body></html>".encode("latin-1")
                    )
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=iso-8859-1")
                    self.send_header("Content-Encoding", "gzip")
                    self.end_headers()
                    self.wfile.write(body)
                elif self.path == "/doc.pdf":
                    body = b"%PDF-1.4\n%fake binary pdf bytes\n"
                    self.send_response(200)
                    self.send_header("Content-Type", "application/pdf")
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    body = b"<html><title>Access Denied</title><body>403 Forbidden</body></html>"
                    self.send_response(403)
                    self.send_header("Content-Type", "text/html")
                    self.end_headers()
                    self.wfile.write(body)

            def log_message(self, fmt, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        th = threading.Thread(target=server.serve_forever, daemon=True)
        th.start()
        try:
            state = {
                "nodes": [
                    {"id": "c1", "text": "Unit costs £42"},
                    {"id": "c2", "text": "Vendor lists £42"},
                    {"id": "c3", "text": "Datasheet confirms spec"},
                ],
                "edges": [
                    {"kind": "need", "src": "c1", "dst": "c2"},
                    {"kind": "need", "src": "c1", "dst": "c3"},
                    {"kind": "ground", "claim": "c2", "source": "s1",
                     "locator": "Price", "quote": "Unit sells for £42."},
                    {"kind": "ground", "claim": "c3", "source": "s3",
                     "locator": "p.1", "quote": "Rated to 10kg"},
                ],
                "sources": [
                    {"id": "s1", "ref": "Local price page",
                     "url": f"http://127.0.0.1:{port}/ok", "bears_on": "c2"},
                    {"id": "s2", "ref": "Blocked gov table",
                     "url": f"http://127.0.0.1:{port}/blocked", "bears_on": "c2"},
                    {"id": "s3", "ref": "Spec sheet",
                     "url": f"http://127.0.0.1:{port}/doc.pdf", "bears_on": "c3"},
                ],
                "grades": [
                    {"source": "s1", "grade": "LIVE"},
                    {"source": "s3", "grade": "LIVE"},
                ],
                "holes": [],
                "linchpin": ["c2"],
                "leaves": ["c2", "c3"],
                "specs": [],
                "bindings": [],
                "prose": [],
                "trail": [],
                "done": [],
            }
            with tempfile.TemporaryDirectory() as td:
                cdir = Path(td) / "cache"
                fres = cg.fetch_sources(state, cdir)
                self.assertEqual(fres["errors"], [])
                self.assertEqual(len(fres["fetched"]), 3)
                self.assertEqual(len(fres["walled"]), 1)
                self.assertEqual(fres["walled"][0]["source"], "s2")
                self.assertTrue((cdir / "index.json").exists())
                pdf_rec = next(r for r in fres["fetched"] if r["id"] == "s3")
                self.assertTrue(pdf_rec["file"].endswith(".pdf"))
                self.assertTrue(pdf_rec["binary"])

                vres = cg.verify_cache(state, cdir)
                self.assertTrue(vres["ok"])
                self.assertFalse(vres["strict_ok"])  # PDF is binary without extracted text
                self.assertEqual(vres["counts"]["exact"], 1)
                self.assertEqual(vres["counts"]["binary_cache"], 1)
                self.assertTrue(vres["sources"]["s2"]["walled"])
                self.assertFalse(vres["sources"]["s3"]["walled"])
        finally:
            server.shutdown()
            server.server_close()

    def test_verify_shipped_robot_cost_gap_strict_and_mobile_beats(self):
        robot_dir = REPO_ROOT / "examples" / "robot-cost-gap"
        st = cg._load(robot_dir / "state.json")
        vres = cg.verify_cache(st, robot_dir / "cache")
        self.assertTrue(vres["strict_ok"])
        self.assertEqual(vres["counts"]["drifted"], 0)
        self.assertTrue(vres["sources"]["s2"]["walled"])

        desk = cg._replay_steps(st, compact=False)
        mob = cg._replay_steps(st, compact=True)
        self.assertLess(len(mob), len(desk) // 2)
        self.assertTrue(any(s["k"] == "GROUND" for s in mob))
        self.assertTrue(any(s["k"] == "COMPOSE" for s in mob))
        self.assertTrue(mob[-1]["cap"].startswith("SUPPORTED"))

    def test_words_handles_decimals_commas_and_units(self):
        # Numbers with decimals, thousands separators, currency, or units count as one word
        self.assertEqual(cg.words("8,760 hours at 18.17 cents"), 5)
        self.assertEqual(cg.words("3.2W costs $5.09 versus $79.58 or 6.4 percent."), 8)

    def test_plan_passages_budgets_computed_linchpin(self):
        st = {
            "nodes": [
                {"id": "c1", "text": "Pi 5 idle power costs less than a tenth of a 50W server"},
                {"id": "c2", "text": "Pi 5 8GB draws 3.2W idle"},
                {"id": "c3", "text": "US residential electricity averages 18.17 cents per kWh"},
                {
                    "id": "c4",
                    "text": "Over 8,760 hours per year at 18.17 cents per kWh, 3.2W idle costs $5.09 annually versus $79.58 for a 50W server, or 6.4 percent",
                    "kind": "computed",
                    "derivation": {
                        "inputs": ["c2", "c3"],
                        "formula": "3.2 * 8760 / 1000 * 0.1817 = $5.09 vs 50 * 8760 / 1000 * 0.1817 = $79.58 (6.4% < 10%)",
                        "expr": "(3.2 * 8760 / 1000 * 0.1817) < 0.1 * (50 * 8760 / 1000 * 0.1817)",
                    },
                },
            ],
            "edges": [
                {"kind": "need", "src": "c1", "dst": "c2"},
                {"kind": "need", "src": "c1", "dst": "c3"},
                {"kind": "need", "src": "c1", "dst": "c4"},
                {"kind": "ground", "claim": "c2", "source": "s1", "locator": "table", "quote": "3.2W"},
                {"kind": "ground", "claim": "c3", "source": "s2", "locator": "table", "quote": "18.17 cents"},
            ],
            "sources": [
                {"id": "s1", "ref": "Benchmark", "bears_on": "c2"},
                {"id": "s2", "ref": "Rate table", "bears_on": "c3"},
            ],
            "grades": [
                {"source": "s1", "grade": "LIVE"},
                {"source": "s2", "grade": "LIVE"},
            ],
            "holes": [],
            "linchpin": ["c4"],
            "leaves": ["c2", "c3", "c4"],
            "specs": [],
            "bindings": [],
            "prose": [],
            "trail": [],
            "done": [],
        }
        specs = cg.plan_passages(st)
        lp_spec = next(s for s in specs if s["claims"] == ["c4"])
        self.assertGreaterEqual(lp_spec["target"], cg.words(st["nodes"][3]["text"]))
        recs = {r["check"]: r for r in cg.mechanical(st, st["nodes"][3]["text"] + ".", lp_spec["target"])}
        self.assertTrue(recs["words.in_range"]["ok"], recs["words.in_range"])

    def test_tavern_theme_rendering_across_outputs(self):
        st = _minimal_closed_state()
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "tavern.html"
            cg.render(st, out, theme="tavern")
            page = out.read_text(encoding="utf-8")
            self.assertIn("class='theme-tavern'", page)
            self.assertIn("TREASURE TAVERN", page)
            self.assertIn("#0b0d17", page)

        svg = cg.map_svg_standalone(st, compact=True, theme="tavern")
        self.assertIn('fill="#0b0d17"', svg)
        rep = cg.to_replay(st, compact=True, theme="tavern")
        self.assertIn("TREASURE TAVERN", rep)
        self.assertIn("class='theme-tavern'", rep)

    def test_sts_theme_rendering_across_outputs(self):
        st = _minimal_closed_state()
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "sts.html"
            cg.render(st, out, theme="sts")
            page = out.read_text(encoding="utf-8")
            self.assertIn("class='theme-sts'", page)
            self.assertIn("STS · LEDGER", page)
            self.assertIn("#020617", page)
            self.assertIn("border-radius:0", page)

        svg = cg.map_svg_standalone(st, compact=True, theme="sts")
        self.assertIn('fill="#020617"', svg)
        self.assertIn("blue: math", svg)
        rep = cg.to_replay(st, compact=True, theme="sts")
        self.assertIn("STS · CLAIM LEDGER", rep)
        self.assertIn("class='theme-sts'", rep)


if __name__ == "__main__":
    unittest.main()
