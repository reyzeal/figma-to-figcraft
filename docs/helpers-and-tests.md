# Helpers and tests

Use these helpers instead of one-off Python or shell snippets for artifact inspection, id mapping, plan conversion, SVG repair, literal text checks or pixel probing. If a genuinely new need appears, add a helper with tests.

## Scripts

| Script | Purpose |
| --- | --- |
| `scripts/figcraft.py` | Command-line entry: one-shot `run` plus `prepare`, `build`, `plan`, `assets`, `verify`, `geometry` subcommands. `run` always creates a new frame in the target file/page; existing frames are never selected, moved or deleted. `plan` emits canonical root-relative geometry with nested-parent conversion; `geometry` checks aspect ratio and position. |
| `scripts/pipeline_async.py` | Seed pending asset URLs from design context, wait for stable sources and merge the staged download results into the annotated `asset-map.json`. |
| `scripts/text_layout.py` | Repair text boxes against the installed fallback face and turn spec `textRuns` into `text.style` range commands applied after the text layers exist. |
| `scripts/workdir_report.py` | Artifact sizes, source info, asset failures, scan gaps, plan and spec counts, build errors, placement failures and FigCraft id to Figma ref reverse map. |
| `scripts/plan_to_dict.py` | Convert plan nodes from list to dict keyed by `dfsRef` or `id`, with a list backup. |
| `scripts/asset_coordinate_fixes.py` | Generate parent-relative `node.set` commands for imported SVG roots. Writes `asset-coordinate-fixes.json`; never applies changes. |
| `scripts/text_literal_check.py` | Find JSX wrappers or `${...}` text left in emitted scan, plan and spec files. `--strict` exits 1 on hits. |
| `scripts/pixel_probe.py` | PIL sampling, color histograms, bounding boxes, row scans and coarse grids comparing the Figma reference with a FigCraft export. |
| `scripts/geometry_analyzer.py` | Normalized geometry IR from `dfs-scan.json`: numeric `aspectRatio`, frame box, intrinsic asset box (SVG painted bounds, raster pixels), layout mode, constraints, sizing, visibility and asset ownership. Writes `geometry-metadata.json`. |
| `scripts/aspect_ratio_validator.py` | Compare the IR with built FigCraft sizes per node role. Reports aspect-ratio error, scale error, status and severity. Writes `distortion-report.json`. |
| `scripts/layout_validator.py` | Compare each node's position and size, in the root frame's space and in its parent's. Aligns the two roots first so a page offset is not scored, divides offsets by the reference box, tolerates sub-pixel text and unchanged text flow. Writes `layout-report.json`. |
| `scripts/aspect_ratio_repair.py` | Turn `distortion-report.json` into safe size corrections. Preserved-aspect roles only; text, layout roles, cropped images and single-hug-axis nodes are refused with a reason. Writes `repair-plan.json`, `repair-journal.json` and `build-spec-repaired.json`; never edits the FigCraft document or the pre-repair spec. |
| `scripts/asset_transaction.py` | Per-asset transaction journal: checkpoints, compensation records, interrupted-asset recovery and final status. |

## Tests

| Test | Purpose |
| --- | --- |
| `tests/test_dfs_scan.py` | Regression tests for DFS parsing, tri-state conditional asset visibility (`active`/`inactive`/`unknown`, including nested `&&` and ternary branches), explicit-sized asset leaf hosts and pending-vs-failed asset gaps. |
| `tests/test_pipeline_async.py` | Regression tests for early pending asset maps, staged map merge, source readiness and stale-source cleanup. |
| `tests/test_text_layout.py` | Regression tests for fallback text-fit widening (including clipping ancestors), Tailwind `var()` colors, inline run extraction and one-batch run styling. |
| `tests/test_helpers.py` | Regression tests for all helpers. Run with the main test file before delivery. |
| `tests/test_asset_transactions.py` | Regression tests for rollback, verification gate, partial status, recovery and dry-run isolation. |
| `tests/test_asset_batch.py` | Regression tests for batch refs, per-asset response extraction, verification and delete batches, placeholder-delete rollback and replacement id mapping. |
| `tests/test_acquisition.py` | Regression tests for MCP SSE retry, bounded asset downloads and deterministic page search. |
| `tests/test_geometry.py` | Regression tests for the geometry IR, asset-host ownership, intrinsic vs frame ratio, role policy, uniform-scale vs distortion and the `geometry` wiring command. |
| `tests/test_layout.py` | Regression tests for the position pass: shared page translation, sidebar width against the artboard, parent-space detection, sub-pixel text, text flow (rewrap vs same content), unmeasured nodes and a missing root. |
| `tests/test_repair.py` | Regression tests for repair classification, the corrected size math (anchor axis and headroom), dry-run vs apply, artifact separation from `prepare` and stale-report rejection. |

Run the full suite after changing the parser, emitter, helpers, wiring or acquisition scripts. It covers tri-state conditional visibility, nested conditions, dynamic conditions that stay `unknown`, icon host sizing, staged asset downloads, batches, rollback, geometry and position checks:

```bash
python3 -m unittest discover -s <skill>/tests -v
python3 -m compileall -q <skill>/scripts <skill>/tests
```
