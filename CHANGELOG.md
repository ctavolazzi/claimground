# Changelog

## 0.0.10 (2026-12-25)

Computed claims, judgment telemetry, soundness, custody, cross-platform export, packaging, and tests:

- Computed claim nodes (from `FIXES-0.0.2.md` #5): nodes with
  `"kind": "computed"` and `derivation={inputs, formula, expr?, note?}`
  ground mechanically from their input claims, evaluate optional pure
  arithmetic/comparison `expr` safely via AST (`False` -> `BROKEN:
  derivation false`), inherit input numerals and quotes in Layer 5
  custody, render clickable derivation edges (`md-*`) and receipts across
  HTML, SVG, Argdown, and animated replay (`COMPUTE` step), and reject
  derivation cycles.
- Judgment-count telemetry (from `FIXES-0.0.2.md` #7): first-class
  optional `"judgments"` integer on trail events (validated in
  `validate`), summarized by `judgment_stats()` (with inferred fallback),
  displayed in the report stats strip and `verdict` CLI output.
- Graph soundness: `validate` now checks `edges.acyclic` across `need` and
  `attack` edges and validates claim IDs on claim-scoped grades;
  `try_close` rejects need-edge cycles (`BROKEN: need cycle`) and refuses
  to close when any non-linchpin need-chain leaf has only `WALLED`,
  `DEAD`, or ungraded grounding (`OPEN` instead of falsely `CLOSED`).
- Per-claim grading: `latest_grade` and `latest_grade_rec` accept an
  optional claim ID so dual-testimony sources keep independent grades per
  claim (a global `LIVE` never silently erases a claim-specific
  `SAYS_OTHERWISE`, while explicit claim re-grades or source-wide
  `DEAD`/`WALLED` supersede it); the Sources table annotates attachments
  whose per-claim grade differs from the source-wide grade.
- Layer 3 & 5 fixes: `_claim_overlap` scores the base claim undiluted,
  substantive alternate-phrasing aliases independently, and unioned short
  synonyms without double-counting; `_numerals` strips `[src:...]`
  pointers while preserving numeral drift detection on model/version
  numbers (`v18` -> `v19`); `custody_checks` / `_is_checkable` cover
  typographic double quotes.
- Cross-platform GIF export: `export_gif` reuses a single Playwright
  browser session when available (falling back to cross-platform
  Chrome/Chromium CLI), cleans up temp dirs in `finally`, and falls back
  to Pillow with a shared 128-color palette and variable caption-length
  frame dwell when `ffmpeg` is absent.
- Render and CLI hardening: cycle-safe `_tree_html`, `_tree_text`,
  `to_argdown`, and kill-path walks; empty-graph guards; unique SVG/replay
  IDs for multiple ground edges sharing `(claim, source)`; fixed SVG hover
  JS bug where `walk(id, par, s)` blocked `walk(id, kids, s)` from lighting
  descendants; non-zero exit codes and structured JSON errors on CLI
  failures.
- Mechanical source caching & quote-in-bytes verification (from
  `FIXES-0.0.2.md` #8): `fetch` archives every source URL into `cache/`
  with SHA-256 hashes (`cache/index.json`), automatic `WALLED` detection
  for 401/403/429/451 and bot-block pages, and Playwright headless-DOM
  text fallback (`*.dom.txt`) for JS-rendered shells; `verify` checks
  every recorded `ground` and `SAYS_OTHERWISE` quote against cached HTML
  and DOM bytes (`EXACT`, `SEGMENTED`, or `DRIFTED` with non-zero exit);
  `render` auto-surfaces SHA-256 and `bytes verified` / `quote drift`
  receipts in the Sources table.
- Glanceable mobile-first UI & directional SVG diagrams: unified top
  Verdict + Hypothesis hero (eliminating duplicate titles and 6-box
  above-the-fold stat clutter), vertical directional proof flow with
  crisp inline SVG icons, high-contrast semantic colors (blue claim,
  emerald verified, crimson broken, amber counter/walled, violet math),
  real SVG arrowheads (pointing into computed nodes and along kill
  paths), non-crossing computed/counter tiers, tap-to-expand receipts and
  audit drawers, and 540px `--mobile` portrait replay/GIF exports.
- Treasure Tavern theme (`--theme tavern` or `meta.theme: "tavern"`):
  90/10 chiaroscuro palette (deep night indigo surfaces, electric cyan
  verified glow, amber lantern focus/counters, crimson broken seals,
  Scint violet math) supported across `render`, `map`, `replay`, and
  `gif`.
- Phase 2 numeric & computed prose fixes: `words()` counts decimal,
  comma-grouped, and unit-suffixed numbers (`8,760`, `18.17`, `$5.09`,
  `3.2W`) as one word each, and `plan_passages()` accounts for
  `computed_inputs` and claim length when sizing computed passage bands.
- Packaging and tests: added `pyproject.toml` (`claimground` console entry
  point, zero runtime dependencies) and `tests/` covering unit logic, all
  five check layers, source fetch/verify, shipped examples, Playwright
  desktop & 390px mobile browser interactions, and desktop/mobile GIF
  export.

## 0.0.3 (2026-08-04)

Report usability, all in service of the custody walk:

- Clickable chain of custody: claim ids and source ids cross-link
  everywhere (receipts, tree badges, objections, sources table, dead-claim
  ledger), with target highlighting, so sentence to claim to source to
  locator is literally walkable in the page.
- Stats strip under the hypothesis: leaves live, holes, source grades,
  objections answered, linchpin status. Also in the plain-text copy.
- Per-passage copy buttons (passage text plus its receipts).
- Grounding badges carry the exact quote as a tooltip.
- Argument tree: claim text and badges on separate lines.
- Styled trail (event names highlighted) replacing the raw pre block.
- Section nav in the sticky header; print stylesheet (light palette,
  controls hidden, no mid-card page breaks).

## 0.0.2 (2026-08-04)

Custody fixes from the first real runs (see FIXES-0.0.2.md): WALLED
grade, per-passage receipts, grade dates and notes displayed, tree
hole-badge truncation.

## 0.0.1 (2026-08-04)

First engine: pure append-only logic layer, CLI (validate / close / plan /
fill / check / verdict / render), self-contained HTML report with
copy-page-as-text. Grown from the throwaway terminal prototype.

## 0.0.4 (2026-08-04)

Visualizations:

- Inline SVG argument map in every report: hypothesis at top, needs and
  attacks layered below, source chips along the bottom, ground edges
  colored by grade. Every node and chip links into the same #claim / #src
  custody anchors, so the map is a third entry point into the walk.
  Status is never color alone: dash patterns, worded labels (ATTACK,
  LINCHPIN, HOLE), full-text tooltips, and a worded legend. Validated
  against the dataviz palette checks; the rust/amber adjacency relies on
  documented secondary encoding (patterns plus labels), per status-palette
  rules.
- Argdown export: `argdown state.json out.argdown` serializes the graph
  for Argdown's VS Code argument-map tooling. Export only; the file
  header documents the semantic nuance (Argdown '+' is support,
  claimground's need edge is a necessary condition). Both real runs ship
  with argument.argdown files.

## 0.0.5 (2026-08-04)

Map interactivity and export:

- Hover a node: its full chain of custody lights up (ancestors to the
  hypothesis, descendants, ground edges, source chips) and everything
  else dims. Hover a source chip: every claim it testifies for lights,
  which makes dual-testimony sources visible at a glance. Verified in
  headless Chrome by dispatching a synthetic mouseenter and
  screenshotting the dimmed state.
- Kill-path emphasis: on a BROKEN graph the dead claim and its chain up
  to the root render in rust with a DEAD label, so a REFUTED map reads
  as "here is the wound" at a glance.
- Ground edges carry tooltips: source, claim, locator, grade, and the
  exact quote.
- New `map` CLI command: standalone print-ready map.svg on a light warm
  paper palette (status colors re-stepped to >= 4.5:1 contrast), no
  anchors, in-SVG worded legend. Both real runs ship with map.svg.

## 0.0.6 (2026-08-04)

- Map readability: the map now breaks out of the 76ch text column
  full-bleed and renders at its natural pixel size (horizontal scroll on
  narrow windows) instead of scaling its type down to fit. Node boxes,
  chips, and type enlarged (12.5px body, 11px ids).

## 0.0.7 (2026-08-04)

The check grows from one semantic layer to five, each owning a failure
mode the others cannot catch:

1. bytes: word band, banned strings, pointer resolution (unchanged)
2. extraction: checkable-sentence detection, now including
   existence-negation patterns ("does not exist", "no such")
3. mapping: prose to graph, now with author-declared per-claim aliases
   (recorded in the graph, so every accepted synonym is auditable) and
   fused-pair matching for one sentence expressing two claims
4. coverage: graph to prose, NEW: every spec claim must actually be
   expressed; silent omission is a named failure
5. custody: NEW: every numeral must trace to the mapped claim's text or
   its recorded source quote (a drifted digit previously passed mapping
   at 0.85 overlap); every quoted string must match a recorded quote

Check records carry a layer field. Also fixed: tokenizer kept
apostrophes through stemming ("seeder's" never matched "seeder"). All
previously accepted passages re-verified under the five layers; every
new layer negative-controlled (number drift, silent omission, invented
quote) before shipping.

## 0.0.8 (2026-08-04)

- Animated run replay: new `replay` CLI command emits a self-contained
  page where the argument map builds itself step by step in the
  pipeline's order, narrated from the trail's own notes: intake, source
  registration, decompose questions one at a time, attach with locator
  and quote, fetch-and-grade (chips coloring as grades land, WALLED
  included), work-across, holes declared, the close verdict (kill path
  drawn in rust on BROKEN runs), then phase 2 fills and gate accepts.
  Play / pause / step / scrub / speed; #step=N and #step=end deep-links.
  The replay is an ordered reconstruction from the permanent record, and
  says so. Map elements gained stable per-element ids to support it.

## 0.0.9 (2026-08-04)

- The replay lives inside the report now: "replay the run" in The
  Argument section turns the report's own map into the animated replay
  (controls, caption bar, narrated log appear; hover mode suspends;
  exit restores the final state). "Watch how the run got here" under
  the verdict starts it too. #replay and #step=N deep-links work on
  reports as well as standalone pages.
- Motion smoothed per compositor rules: transform+opacity only, nodes
  rise in with an eased translate, per-element transitions, a gentle
  two-beat pulse on the focused element, caption crossfade, smooth log
  scroll, and bulk jumps (scrub/step-back) apply under a no-animation
  class so there is no transition storm. Autoplay dwell scales with
  caption length so long thoughts get read.
- GIF export: `gif state.json out.gif [width_cap]` renders one frame
  per step via headless Chrome at the map's natural pixel size (frames
  never scale down; a too-wide graph warns instead of shrinking type,
  with multi-row layout deferred until such a graph is real) and
  assembles with ffmpeg (palette pass, first/last frame holds). The
  only command that shells out. README embeds the replay GIF.
