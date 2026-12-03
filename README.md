<p align="right">
  <img src="assets/icon.webp" alt="Figma to FigCraft project icon" width="96">
</p>

# Figma to FigCraft, DFS scan

**Port a Figma frame into FigCraft with one compact scripted run.**

`figma-to-figcraft` is a Pi skill that acquires a Figma frame, audits every node with a depth-first scan, precomputes all coordinates as JSON, builds direct FigCraft primitives, places assets, exports the result and verifies it numerically. The Figma file stays read-only. The agent judges the generated artifacts; it does not hand-write layer geometry or inline placement code.

This is the successor to the archived `figma-to-figcraft-port` skill. It is standalone: every helper it uses is bundled under `scripts/`, with no `vendor/` directory and no runtime dependency on the old skill.

## What changed from the old skill

- One default command, `figcraft.py run`, replaces the manual acquire → scan → plan → build → place chain.
- Coordinate repairs are written to JSON before the build. After the build supplies the ref-to-id map, the final child coordinates and asset command JSON are written before asset placement. LLM work is review, not arithmetic.
- A full DFS node audit is the source of truth. Unsupported nodes stay in `containers` and `gaps` instead of becoming approximate frames.
- The builder emits exact direct types: `frame`, `section`, `slice`, `rectangle`, `ellipse`, `polygon`, `star`, `line`, `text`, `component` and `vector`.
- Asset placement is executed from `asset-execution-plan.json`. SVG imports use `file.import` + `node.reparent`, with parent-relative x/y corrected in advance. Multi-asset runs place all assets in one `batch` call, then verify and delete placeholders in separate batches.
- Verification reports measured `changedPercent`, difference counts, pixel probes and text-literal checks. Adjectives are not evidence.
- Acquisition creates one Figma session and runs fetch plus page lookup concurrently, with a short-lived page-report cache.

## One-shot run

```bash
python3 <skill>/scripts/figcraft.py run \
  --workdir /absolute/workdir \
  --file-key <fileKey> \
  --node-id <nodeId> \
  --figcraft-page-id <figcraftPageId> \
  --offset-x <dx>
```

Useful flags:

| Flag | Meaning |
| --- | --- |
| `--figcraft-page-id` | Target page id. Defaults to the current page from `inspect_document`. |
| `--offset-x`, `--offset-y` | Page position of the ported frame. A rerun rebuilds the previous frame at this position. |
| `--fresh-frame` | Build a new frame instead of rebuilding the previous run's frame. |
| `--layout-refs` | Comma-separated Figma ref prefixes allowed to keep auto layout. Default: empty. |
| `--page-id` | Skip the Figma page search when the owning page is already known. |
| `--session-id` | Reuse a live Figma session; acquisition retries with a fresh session once if it fails. |
| `--lookup-workers` | Parallel page lookups. Default: 8. Too many can hit the Figma seat's MCP limit. |
| `--refresh-page-cache` | Ignore the cached page report. |

Before touching FigCraft, the command writes `build-spec-original.json`, `layout-offset.json`, an initial `build-spec.json` and `figcraft-plan.json`. It then builds or rebuilds the frame, applies inline text-run styles, rewrites `build-spec.json` with the child coordinates actually used, and writes `asset-placement-ready.json` / `asset-execution-plan.json` before placing assets. It dry-runs and applies execution, exports, compares with the Figma reference, and fails unless the shape/position geometry gate passes. `port-run.json` records steps, warnings, timing, reused root id, geometry verdict and comparison numbers.

A failed asset that no emitted node references is a warning. A failed asset that **is** referenced is fatal. If `status: fail` appears, repair the helper or its test and rerun the single command. Do not hand-edit the generated JSON or patch the document manually. Partial runs live in [`docs/manual-flow.md`](docs/manual-flow.md); gates and repair live in [`docs/verification.md`](docs/verification.md).

`assets` executes each placement as a small transaction. It journals every command and created node id, checkpoints after each asset, and rolls back a failed asset (including deleting an orphaned import root) before continuing. More than one asset is placed through one `batch` call with `onError: continue`; imported targets are verified in a second batch, and placeholders are deleted in a third. `$imported`, `$importedChild` and `$placed` become batch `$ref` aliases. Dry runs and single-asset plans keep the sequential path. The placeholder is deleted only after the imported root and child are verified. `asset-execution-result.json` reports `pass` (exit 0), `partial` (exit 2, some assets committed) or `fail` (exit 1, none committed or a session error). An interrupted asset recorded as `running` in the journal is compensated on the next non-dry run.

## Pipeline

```text
       FIGMA (read-only)
             |
             v
  acquire: session + metadata + context + screenshot
             |
             +--> download_assets (starts once design context is stable)
             |          |
             v          |
  dfs_scan: every node, preorder DFS, explicit gaps
             |          |
             v          |
  dfs_to_plan: direct primitives + build spec
             |          |
             v          v
  merge staged download results into the annotated asset map
             |
             v
  wiring: offset JSON + initial build spec
             |
             v
  build_direct -> text run styles -> final build spec + placement JSON
             |
             v
  asset execution -> export
             |
             v
  compare_design + pixel/text + geometry gates -> port-run.json
```

## Non-negotiables

1. Fetch from Figma. Never reconstruct from a screenshot alone.
2. Work in an explicit absolute directory outside `$HOME`.
3. Keep Figma read-only.
4. Scan every node under the target frame, including hidden nodes, instance sublayers and synthetic wrappers.
5. Download assets in a staging map while scan/plan runs; merge only after the plan has annotated node refs.
6. Never invent geometry. Metadata wins; context classes are fallbacks with source evidence.
7. Only directly mappable primitives are emitted. Unsupported types stay in the audit, not in the layer tree.
8. Only asset leaves are `merged-into-parent`; a sized wrapper remains its own layer.
9. Auto layout is emitted only for an explicit allowlist. Static measured coordinates stay authoritative everywhere else.
10. Place multiple assets in one `batch`, never one MCP round trip per asset. Verify before deleting placeholders, and keep per-asset rollback.
11. Widen a text layer for the fallback face without widening its ancestors; an ancestor that would crop it gets `clip: false` instead. Inline spans become `text.style` ranges, not a single painted layer.
12. Report measured render comparisons, not adjectives.
13. Inspect FigCraft with MCP before any mutation. Confirm the target file and page, ask the user if either is uncertain, and place the result so it does not cover an existing frame.

The full contract is in [`SKILL.md`](SKILL.md).

## Example result

A real port of Figma node `8575:99232` onto a new FigCraft page produced:

```text
DFS nodes scanned:            72
Layers emitted:               68
SVG assets placed:            10
built vs built:               changedPercent 0.0, 0 differences
reference vs built:           changedPercent 3.3, 40 differences
unreferenced asset failures:  1 (Figma footer-only placeholder, not node-referenced)
```

The remaining differences were text antialiasing and SVG colour/opacity values, recorded per node id. The run saved the document with `dirty: false`.

## Installation

For [Pi](https://github.com/earendil-works/pi):

```bash
git clone https://github.com/reyzeal/figma-to-figcraft.git \
  ~/.pi/agent/skills/figma-to-figcraft
```

Then run `/reload` inside Pi. For project-local use, clone into `.pi/skills/figma-to-figcraft` instead. Pi also discovers `~/.agents/skills/` and `.agents/skills/`; keep the directory name equal to the `name:` in `SKILL.md`.

## Requirements

Required:

- Pi with the `figma` and `figcraft` MCP servers connected.
- Figma access to the source file.
- FigCraft desktop app with its control port, e.g. `/usr/bin/figcraft --control 7979` and `figcraft-cli mcp --attach 7979`.
- Python 3 for the bundled scripts.

Optional:

- `pillow` and `numpy` for `pixel_probe.py`, `pixel_diff.py`, `image_metrics.py` and golden-fixture helpers.
- An image-capable model for qualitative review. Numeric gates remain the proof.
- `FIGCRAFT_CONTROL_PORT`, `FIGCRAFT_CLI` and `FIGCRAFT_ACQUIRE_CACHE` to override defaults.

## Architecture

```text
figma-to-figcraft/
├── SKILL.md                    # runtime contract, non-negotiables and one-shot command
├── assets/icon.webp            # project icon shown in this README
├── docs/
│   ├── figma-acquisition.md    # session, metadata, context, screenshot, page cache
│   ├── dfs-schema.md           # exact dfs-scan.json contract
│   ├── figcraft-emission.md    # plan rules and build spec
│   ├── manual-flow.md          # partial runs for helper debugging
│   ├── verification.md         # render comparison, geometry, repair, position
│   ├── workdir-artifacts.md    # generated file inventory
│   ├── helpers-and-tests.md    # helper inventory and validation commands
│   └── troubleshooting.md      # gap codes, build errors and recovery
├── scripts/
│   ├── figcraft.py             # CLI: run + prepare/build/plan/assets/verify/geometry
│   ├── figcraft_wiring.py      # handlers and coordinate arithmetic behind the CLI
│   ├── acquire.py              # concurrent Figma fetch + bounded page lookup
│   ├── dfs_scan.py             # preorder DFS audit
│   ├── dfs_to_plan.py          # direct-primitive emission plan and build spec
│   ├── build_direct.py         # parent-first create_node calls
│   ├── download_assets.py      # context-referenced asset download
│   ├── plan_to_dict.py         # plan list -> dfsRef-keyed dict
│   ├── asset_coordinate_fixes.py
│   ├── asset_placer.py
│   ├── asset_batch.py            # pure batch plan, ref mapping and result parsing
│   ├── asset_batch_executor.py   # batched placement, verification and rollback
│   ├── asset_transaction.py      # per-asset journal, compensation and recovery
│   ├── pipeline_async.py         # pending asset map, staged merge, source readiness
│   ├── pixel_probe.py
│   ├── text_layout.py           # fallback text-fit repair and inline run styling
│   ├── text_literal_check.py
│   ├── workdir_report.py
│   ├── mcp_client.py
│   ├── measurement/            # geometry, spatial and report helpers
│   └── ...                     # other bundled inspection/debug helpers
├── tests/                      # regression tests
├── LICENSE
└── .gitignore
```

There is no `scripts/vendor/` directory. All helpers are first-class files in `scripts/`.

## Work directory artifacts

| Path | Purpose |
| --- | --- |
| `raw/fetch.json` | fileKey, nodeId, sessionId, density, targetWidth |
| `raw/metadata.txt` | selected-node XML from Figma |
| `raw/design-context.txt` | generated React/Tailwind context |
| `reference.png` | downloaded Figma reference |
| `figma-page-lookup.json` | owning page id and name |
| `asset-map.download.json` | staged download results merged into `asset-map.json` after plan annotation |
| `dfs-scan.json` | complete DFS node audit |
| `figcraft-plan.json` | direct-primitive emission plan with per-node `placement` and top-level `textFit` |
| `build-spec.json` | exact `create_node` type input; rewritten after the build with final child coordinates |
| `build-direct-result.json` | Figma ref to FigCraft id map |
| `asset-placement-ready.json` | placement with page and parent-relative coordinates corrected |
| `asset-execution-plan.json` | exact command sequence for `assets` |
| `asset-execution-result.json` | per-asset statuses, errors and MCP responses |
| `asset-execution-journal.json` | transaction journal: operations, created ids, compensations and checkpoints |
| `geometry-validation.json` | shape and position verdict, including evidence source |
| `figcraft-built.png` | exported result frame |
| `verify-wiring.json` | measured comparison numbers |
| `port-run.json` | final one-shot report: steps, warnings, timing, reused root id, geometry verdict and comparisons |

## Documentation

- [`SKILL.md`](SKILL.md): runtime contract, non-negotiables and one-shot command.
- [`docs/figma-acquisition.md`](docs/figma-acquisition.md): Figma URL inputs, session reuse, cache flags and source shapes.
- [`docs/dfs-schema.md`](docs/dfs-schema.md): node fields, geometry, layout, payloads and gap codes.
- [`docs/figcraft-emission.md`](docs/figcraft-emission.md): plan rules and build spec.
- [`docs/manual-flow.md`](docs/manual-flow.md): acquire, scan, plan, build and place steps for debugging.
- [`docs/verification.md`](docs/verification.md): render comparison, geometry gate, repair and position checks.
- [`docs/workdir-artifacts.md`](docs/workdir-artifacts.md): every generated file and its role.
- [`docs/helpers-and-tests.md`](docs/helpers-and-tests.md): helper inventory, regression tests and validation commands.
- [`docs/troubleshooting.md`](docs/troubleshooting.md): gap codes, build errors and recovery rules.

## Development and testing

```bash
python3 -m unittest discover -s tests -v
python3 -m compileall -q scripts tests
```

The suite covers DFS parsing, primitive emission, acquisition retry and bounded parallelism, coordinate arithmetic, plan conversion, helper reports, the one-shot wiring parser, canonical root-relative execution coordinates with nested parents, transactional asset execution with compensation and recovery, tri-state conditional asset visibility with nested `&&` and ternary branches, explicit-sized asset leaves used as the placement host, staged asset downloads, text width repair and inline text runs, aspect-ratio and position gates, and repair classification.

## License

MIT. See [`LICENSE`](LICENSE).
