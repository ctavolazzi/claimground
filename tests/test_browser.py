"""Browser and GIF verification tests for claimground reports and replays.

Requires Playwright (skips cleanly if Playwright is not installed).
"""

import tempfile
import unittest
from pathlib import Path

import claimground_lib as cg

REPO_ROOT = Path(__file__).resolve().parent.parent
ROBOT_STATE = REPO_ROOT / "examples" / "robot-cost-gap" / "state.json"
REFUTED_STATE = REPO_ROOT / "examples" / "johnny-autoseed-cost" / "state.json"

try:
    from playwright.sync_api import sync_playwright
    HAS_PLAYWRIGHT = True
except ImportError:
    HAS_PLAYWRIGHT = False


@unittest.skipUnless(HAS_PLAYWRIGHT, "playwright not installed")
class TestBrowserReportAndReplay(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls._pw = sync_playwright().start()
        cls._browser = cls._pw.chromium.launch()

    @classmethod
    def tearDownClass(cls):
        cls._browser.close()
        cls._pw.stop()

    def test_supported_report_hover_and_embedded_replay(self):
        state = cg._load(ROBOT_STATE)
        with tempfile.TemporaryDirectory() as td:
            report_path = Path(td) / "report.html"
            cg.render(state, report_path)

            page = self._browser.new_page(viewport={"width": 1440, "height": 900})
            errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)

            page.goto(report_path.as_uri(), wait_until="load")
            self.assertEqual(errors, [], f"Browser errors: {errors}")

            # Verify unique SVG IDs inside the argument map
            dup_ids = page.evaluate("""() => {
                const els = Array.from(document.querySelectorAll('.mapwrap svg [id]'));
                const seen = new Set(), dups = [];
                for (const el of els) {
                    if (seen.has(el.id)) dups.push(el.id);
                    seen.add(el.id);
                }
                return dups;
            }""")
            self.assertEqual(dup_ids, [])

            # Hover dual-testimony source chip s7: both c7 and a2 should stay lit
            page.dispatch_event('a.mapchip[data-id="s7"]', "mouseenter")
            lit_state = page.evaluate("""() => ({
                s7Dim: document.querySelector('a.mapchip[data-id="s7"]').classList.contains('dim'),
                c7Dim: document.querySelector('a.mapnode[data-id="c7"]').classList.contains('dim'),
                a2Dim: document.querySelector('a.mapnode[data-id="a2"]').classList.contains('dim'),
                c2Dim: document.querySelector('a.mapnode[data-id="c2"]').classList.contains('dim'),
            })""")
            self.assertFalse(lit_state["s7Dim"])
            self.assertFalse(lit_state["c7Dim"])
            self.assertFalse(lit_state["a2Dim"])
            self.assertTrue(lit_state["c2Dim"])

            page.dispatch_event('a.mapchip[data-id="s7"]', "mouseleave")
            any_dim = page.evaluate(
                "() => document.querySelectorAll('.mapwrap .dim').length"
            )
            self.assertEqual(any_dim, 0)

            # Enter embedded replay, step forward/back, scrub, and exit cleanly
            page.click("#rplay")
            self.assertTrue(page.evaluate(
                "() => document.getElementById('replayroot').classList.contains('replaying')"
            ))
            page.click("#rnext")
            page.wait_for_timeout(200)
            step_text = page.locator("#rstep").inner_text()
            self.assertIn("/", step_text)
            self.assertTrue(len(page.locator("#capbar").inner_text().strip()) > 0)

            # Exit replay restores final graph state
            page.click("#rplay")
            self.assertFalse(page.evaluate(
                "() => document.getElementById('replayroot').classList.contains('replaying')"
            ))
            future_count = page.evaluate(
                "() => document.querySelectorAll('.mapwrap .fut').length"
            )
            self.assertEqual(future_count, 0)
            self.assertEqual(errors, [])
            page.close()

    def test_refuted_standalone_replay_framemode(self):
        state = cg._load(REFUTED_STATE)
        with tempfile.TemporaryDirectory() as td:
            replay_path = Path(td) / "replay.html"
            replay_path.write_text(cg.to_replay(state), encoding="utf-8")

            page = self._browser.new_page(viewport={"width": 1440, "height": 900})
            errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.goto(replay_path.as_uri() + "#step=end&frame", wait_until="load")
            page.wait_for_timeout(250)

            self.assertEqual(errors, [])
            self.assertTrue(page.evaluate(
                "() => document.getElementById('replayroot').classList.contains('framemode')"
            ))
            cap = page.locator("#capbar").inner_text()
            self.assertIn("VERDICT", cap)
            self.assertIn("REFUTED", cap)
            # Kill path should be highlighted on the dead claim c6
            self.assertTrue(page.evaluate(
                "() => document.getElementById('mn-c6').classList.contains('n-dead')"
            ))
            page.close()

    def test_computed_claim_hover_and_replay(self):
        state = {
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
                        "expr": "(7995 / 4) > (17.15 * 10)",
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
            "trail": [],
            "done": [],
        }
        with tempfile.TemporaryDirectory() as td:
            report_path = Path(td) / "computed.html"
            cg.render(state, report_path)

            page = self._browser.new_page(viewport={"width": 1440, "height": 900})
            errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.goto(report_path.as_uri(), wait_until="load")
            self.assertEqual(errors, [])

            # Hovering computed node c4 lights its inputs (c2, c3) and their chips (s1, s2)
            page.dispatch_event('a.mapnode[data-id="c4"]', "mouseenter")
            lit = page.evaluate("""() => ({
                c4Dim: document.querySelector('a.mapnode[data-id="c4"]').classList.contains('dim'),
                c2Dim: document.querySelector('a.mapnode[data-id="c2"]').classList.contains('dim'),
                c3Dim: document.querySelector('a.mapnode[data-id="c3"]').classList.contains('dim'),
                s1Dim: document.querySelector('a.mapchip[data-id="s1"]').classList.contains('dim'),
                s2Dim: document.querySelector('a.mapchip[data-id="s2"]').classList.contains('dim'),
                mdVisible: !!document.getElementById('md-c4-c2') && !!document.getElementById('md-c4-c3'),
            })""")
            self.assertFalse(lit["c4Dim"])
            self.assertFalse(lit["c2Dim"])
            self.assertFalse(lit["c3Dim"])
            self.assertFalse(lit["s1Dim"])
            self.assertFalse(lit["s2Dim"])
            self.assertTrue(lit["mdVisible"])
            page.close()

    def test_mobile_viewport_report_layout(self):
        state = cg._load(ROBOT_STATE)
        with tempfile.TemporaryDirectory() as td:
            report_path = Path(td) / "report.html"
            cg.render(state, report_path)

            page = self._browser.new_page(viewport={"width": 390, "height": 844})
            errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.goto(report_path.as_uri(), wait_until="load")
            self.assertEqual(errors, [])

            metrics = page.evaluate("""() => {
                const hdr = document.querySelector('header.top').getBoundingClientRect();
                const vc = document.querySelector('.verdict-card').getBoundingClientRect();
                const badges = Array.from(document.querySelectorAll('.badge'))
                    .map(el => el.getBoundingClientRect().right);
                return {
                    headerHeight: hdr.height,
                    verdictBottom: vc.bottom,
                    maxBadgeRight: Math.max(...badges, 0),
                    scrollWidth: document.documentElement.scrollWidth,
                };
            }""")
            # Compact 1-row sticky header, verdict visible above the fold, zero badge clipping
            self.assertLessEqual(metrics["headerHeight"], 64)
            self.assertLessEqual(metrics["verdictBottom"], 844)
            self.assertLessEqual(metrics["maxBadgeRight"], 390)
            self.assertLessEqual(metrics["scrollWidth"], 390)
            page.close()


class TestGifExport(unittest.TestCase):

    def test_export_gif_on_minimal_state(self):
        chrome = cg._find_chrome()
        if not chrome and not HAS_PLAYWRIGHT:
            self.skipTest("Chrome/Chromium or Playwright not installed")
        state = {
            "nodes": [
                {"id": "c1", "text": "Widget A costs less than widget B"},
                {"id": "c2", "text": "Widget A sells for $10"},
            ],
            "edges": [
                {"kind": "need", "src": "c1", "dst": "c2"},
                {"kind": "ground", "claim": "c2", "source": "s1",
                 "locator": "pricing", "quote": "Widget A is $10."},
            ],
            "sources": [{"id": "s1", "ref": "Price sheet", "bears_on": "c2"}],
            "grades": [{"source": "s1", "grade": "LIVE", "date": "2026-08-04"}],
            "holes": [],
            "linchpin": ["c2"],
            "leaves": ["c2"],
            "specs": [],
            "bindings": [],
            "prose": [],
            "trail": [],
            "done": [],
        }
        with tempfile.TemporaryDirectory() as td:
            out_gif = Path(td) / "replay.gif"
            res = cg.export_gif(state, str(out_gif))
            self.assertNotIn("error", res, res)
            self.assertTrue(out_gif.exists())
            header = out_gif.read_bytes()[:6]
            self.assertIn(header, (b"GIF87a", b"GIF89a"))
            self.assertGreater(res["frames"], 0)
            self.assertEqual(res["layout"], "desktop")

            out_mob = Path(td) / "replay_mobile.gif"
            mob_html = cg.to_replay(state, compact=True)
            self.assertIn("svg-compact", mob_html)
            self.assertIn("card-rcpt", mob_html)
            res_mob = cg.export_gif(state, str(out_mob), compact=True)
            self.assertNotIn("error", res_mob, res_mob)
            self.assertTrue(out_mob.exists())
            self.assertEqual(res_mob["layout"], "mobile")
            self.assertIn(out_mob.read_bytes()[:6], (b"GIF87a", b"GIF89a"))


if __name__ == "__main__":
    unittest.main()
