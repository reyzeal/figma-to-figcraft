---
name: figma-to-figcraft
description: "Port a Figma frame into FigCraft with one compact scripted run: acquire with concurrent asset download, DFS scan, precompute all x/y JSON, build, place assets, export and verify. Always creates a new frame in the already-open FigCraft file and page; never deletes or edits existing layers. Use for Figma-to-FigCraft ports that need a complete DFS node audit and only directly mappable FigCraft primitives."
allowed-tools: Read Write Edit Glob Grep Bash mcp
---

# Figma to FigCraft, DFS scan

This skill uses two MCP servers: `figma` for read-only acquisition and `figcraft` for inspection and mutation. In pi, inspect them directly with `mcp({tool: "figma_get_metadata", args: {...}})` and `mcp({tool: "figcraft_inspect_document"})`; the one-shot runner uses the same backends through the bundled clients. The scripts under `scripts/` turn the Figma payloads into a deterministic depth-first scan, a build spec and verification reports. It is standalone; the old `figma-to-figcraft-port` skill is archived and is not a runtime dependency. Allowed primitives are `frame`, `section`, `slice`, `rectangle`, `ellipse`, `polygon`, `star`, `line`, `text`, `component` and `vector` for native vectors and raster assets. Unsupported Figma types stay in the audit with an `unsupported-primitive` gap instead of becoming approximate layers.

## Agent quick reference

Open scripts only when you are changing them. Running the skill and explaining its results needs just this file, the two MCP tools and the command below.

### Two MCP servers

| Server | Tools you may call directly | Use |
| --- | --- | --- |
| `figma` (Figma stays read-only; the session records work) | `figma_create_session` `{fileKey, description}`; `figma_get_metadata` `{fileKey, nodeId, sessionId}`; `figma_get_design_context` `{fileKey, nodeId, sessionId, clientLanguages: "unknown", clientFrameworks: "unknown"}`; `figma_get_screenshot` `{fileKey, nodeId, sessionId, maxDimension: 1280}` | Session, structure, code and asset URLs, reference PNG. Omit `nodeId` on `figma_get_metadata` to list pages. Load `skill://figma/figma-design-to-code/SKILL.md` before calling `figma_get_design_context`. Save screenshots from the returned URL, not inline base64. |
| `figcraft` (inspect first; the runner mutates) | `figcraft_inspect_document` `{}`; `figcraft_inspect_ui` `{}`; optional `figcraft_export` `{ids: [rootId], format: "png", path: "<workdir>/figcraft-built.png"}` and `figcraft_compare_design` `{id: rootId, image: "<path>", density: 0.8}` | Read the active file, pages, layer bounds and view, then confirm the new frame after the run. |

In pi, call them as `mcp({tool: "figma_get_metadata", args: {...}})`. The runner uses the same backends through bundled clients. Never use direct HTTP/OAuth, the Figma auth JSON, `figcraft-cli mcp`, or hand-written `figcraft_batch` / `figcraft_run_command` / `figcraft_set_properties` / `figcraft_pointer` / `figcraft_key` calls for a normal port.

### One command

```bash
python3 <skill>/scripts/figcraft.py run \
  --workdir /absolute/workdir \
  --file-key <fileKey> \
  --node-id <nodeId> \
  --figcraft-page-id <figcraftPageId> \
  --offset-x <dx> --offset-y <dy>
```

`<skill>` is the directory containing this `SKILL.md`. Accept the defaults for the other flags; the full flag table is in `Workflow` below. Inspect before running: if no file is open or the page is unclear, ask the user.

### What you read back

The command prints a JSON summary:

| Key | Meaning |
| --- | --- |
| `status` | `pass` or `fail`; on `fail`, also `error` and `report`. |
| `workdir`, `figmaNode`, `figcraftPageId`, `rootId` | Which run, which source and the id of the new frame. `rootId` is a new layer; no earlier frame was reused. |
| `assetsPlaced` | Number of asset placements applied. |
| `geometry` | `status`, `shape`, `layout` and `layoutSummary` verdicts from the shape and position gate. |
| `comparisons[]` | `image`, `changedPercent`, `differences` from measured render comparisons. |
| `warnings[]` | Non-fatal findings, for example `unreferenced-assets-failed`. |
| `report` | Path to `<workdir>/port-run.json`. |

`<workdir>/port-run.json` is the full log: `status`, `steps[]` and `warnings[]`. Step names, in order, are `layout_filter`, `acquire`, `dfs_scan`, `dfs_to_plan`, `download_assets`, `merge_asset_map`, `text_fit`, `freeze_spec`, `plan_to_dict`, `prepare`, `build`, `text_run_styles`, `reposition_children`, `asset_plan`, `asset_dry_run`, `asset_apply`, `export`, `verify`, `geometry`. `acquire` appears once per attempt. A fresh workdir per port matters: a `pass` in an old `port-run.json` says nothing about the current run.

Report `rootId`, `assetsPlaced`, geometry verdicts and comparison numbers. Do not say a port looks close without them.

### Artifacts you may open instead of source

| Path in workdir | What it answers |
| --- | --- |
| `reference.png` | Target render from Figma at `--target-width` (default 1280). |
| `dfs-scan.json` | Full DFS audit, geometry sources and `gaps`. |
| `figcraft-plan.json`, `build-spec.json`, `build-spec-original.json` | Placement decisions and the parent-relative coordinates actually emitted. |
| `asset-map.json`, `asset-execution-result.json` | Asset URLs, local files, status and placement results. |
| `build-direct-result.json` | Figma ref to FigCraft id map; its `errors` fail the run. |
| `verify-wiring.json`, `figcraft-built.png` | Comparison details and the built render. |
| `geometry-validation.json`, `distortion-report.json`, `layout-report.json` | Shape and position verdicts behind `geometry`. |
| `port-run.json` | Final step log and warnings. |

These are generated files. Never hand-edit them to make a run pass; fix the helper or its test and rerun the one command.

### Failures you can classify without reading code

| Message or field | Meaning and next move |
| --- | --- |
| `no open FigCraft file; ask the user which file and page to use` | No active document. Ask the user; do not open or create one silently. |
| `no FigCraft page in the open file; ask the user which page to use` | Page id missing. Ask or pass `--figcraft-page-id`. |
| `unreferenced-assets-failed` in `warnings` | An unused asset failed to download. Safe to continue. |
| `referenced assets failed to download` | An emitted node needs that asset. Fatal: rerun acquisition or download. |
| `build placed N layer(s) wrong` | The document refused or moved layers. Read `build-direct-result.json` errors and rerun. |
| `geometry failed: shape ... layout ...` | Shape or position gate rejected the build. Read `distortion-report.json` and `layout-report.json`, fix the helper or test, rerun. |
| `status: fail` in `port-run.json` | Any step failed. Never patch the document or generated JSON by hand. |
| `spec-changed-since-report` | A repair report is stale. Regenerate the repair and pass `--use-repair` on build. |

### Helpers that run for you

| Helper | Role |
| --- | --- |
| `pipeline_async.py` | Seeds pending asset URLs, waits for stable sources, merges staged downloads. |
| `dfs_scan.py`, `dfs_to_plan.py`, `plan_to_dict.py` | DFS audit, plan, dict-shaped plan. |
| `text_layout.py` | Fallback-face text width and inline `text.style` runs. |
| `build_direct.py` | Emits layers and rewrites the spec with parent-relative child coordinates. |
| `asset_coordinate_fixes.py`, `asset_transaction.py` | Imported SVG coordinate fixes and per-asset journal. |
| `workdir_report.py`, `text_literal_check.py`, `pixel_probe.py` | Artifact report, literal-text check, pixel sampling. |
| `geometry_analyzer.py`, `aspect_ratio_validator.py`, `layout_validator.py`, `aspect_ratio_repair.py` | Geometry IR, shape verdict, position verdict, safe size repairs. |

`docs/helpers-and-tests.md` has the full inventory and validation commands. Open a helper's source only when you are changing that helper.

## Read first

| Document | Use |
| --- | --- |
| [`docs/figma-acquisition.md`](docs/figma-acquisition.md) | File, page, session, metadata, design context and screenshot retrieval. |
| [`docs/dfs-schema.md`](docs/dfs-schema.md) | Exact `dfs-scan.json` contract, geometry, gaps and report schemas. |
| [`docs/figcraft-emission.md`](docs/figcraft-emission.md) | Plan rules, build spec and direct emission. |
| [`docs/manual-flow.md`](docs/manual-flow.md) | Partial run or helper debugging only. |
| [`docs/verification.md`](docs/verification.md) | Render comparisons, geometry gate, repair and position checks. |
| [`docs/workdir-artifacts.md`](docs/workdir-artifacts.md) | Generated file inventory. |
| [`docs/helpers-and-tests.md`](docs/helpers-and-tests.md) | Helper inventory, tests and validation commands. |
| [`docs/troubleshooting.md`](docs/troubleshooting.md) | Error messages and recovery rules. |

Do not write one-off Python or shell snippets for artifact inspection, id mapping, plan shape conversion, SVG coordinate repair, literal text checks or pixel probing. Use the bundled helpers. If a genuinely new need appears, add a helper with tests.

## Non-negotiables

1. Fetch from Figma. Never implement from a screenshot alone.
2. Do not write into `$HOME`. Require an explicit absolute work directory outside it, for example `/tmp/figcraft-dfs-<node-id>` or `/var/tmp/figcraft-dfs-<node-id>`.
3. Keep the Figma file read-only.
4. Scan every node under the target frame in preorder DFS, including hidden nodes, instance sublayers and synthetic wrappers. Record them with gaps instead of dropping them.
5. Never invent geometry. Metadata geometry wins. Context classes are fallbacks with source evidence. Missing geometry stays in `gaps`. `build_direct.py` converts the scan's root-relative geometry to parent-relative x/y for `node.create`; never pass root coordinates as child coordinates.
6. A primitive is only ever one of the allowed direct types or `vector`. Native vectors and raster assets both use `primitive: "vector"`. Unsupported types get `primitive: null` and an `unsupported-primitive` gap; never approximate them as a frame.
7. Only asset leaves are marked `merged-into-parent`. A wrapper with its own `size-*`, `w-*` or `h-*` class stays a node and hosts the asset at that size. Never attach an icon SVG to a larger button or field wrapper.
8. Tailwind `border-[var(token,fallback)]` colors become `fill.stroke`; `border-[length:var(token,1px)]` and numeric px values become `borderWidth`, never a stroke color. Absolute `left-*`/`top-*` values are applied to inferred geometry.
9. Every normalized value keeps its raw Tailwind token and source. Do not silently translate a class into a different value.
10. Do not emit a FigCraft node at `(0, 0)` for a node whose coordinates are unknown. Defer it to `unresolved`.
11. Report measured render comparisons, not adjectives.
12. Figma auto layout is emitted only for an explicit allowlist passed with `--layout-filter`. Enabling it globally reflows measured layers. Keep static coordinates for every other node.
13. Placement is decided once, from the root down, and written into the plan and the spec. A node inside an auto-layout parent is positioned by that parent and carries no x/y of its own. Every other node carries the offset from its own parent box, because the Figma parent and the FigCraft parent are the same node. Never work the choice out per node: a `flex` class on a node whose parent was built static describes a parent that does not exist.
14. Execute multiple asset placements in one FigCraft `batch` call, not one round trip per asset. Use `$ref` aliases for created ids, verify imported targets in a second batch with `onError: "continue"`, and import/reparent directly into the new frame. Deferred cleanup may delete only placeholder layers this run created inside the new frame; never delete an existing layer or an earlier port's frame.
15. A text layer that needs fallback-face width is widened on the layer itself. Never widen its ancestors to make room: that moves measured siblings. Let an ancestor that would crop the label set `clip: false`. Inline spans keep their own colors and weights as `text.style` ranges applied after build.
16. Before any FigCraft mutation, call `figcraft_inspect_document()` and `figcraft_inspect_ui()`. If no FigCraft file is open, or the target file/page cannot be identified, ask the user first. Build into the already-open file and page by default and create a new frame there. Never delete, move or edit an existing layer, and never rebuild or overwrite a previous port's frame. Pick the new frame's offset so it clears existing frames.
17. Keep the new frame in or near the view the user currently has open. `figcraft_inspect_ui()` gives the active canvas rect and zoom; `figcraft_inspect_document()` gives the `absoluteBounds` of top-level layers. Choose an offset that puts the frame visibly in that view without covering existing layers. Exact centring is not required, and a hard-coded page origin is not a placement rule. Ask the user when the intended view is uncertain.

## Workflow

Normal ports use one command. `docs/manual-flow.md` is for helper debugging, not a normal port.

```bash
python3 <skill>/scripts/figcraft.py run \
  --workdir /absolute/workdir \
  --file-key <fileKey> \
  --node-id <nodeId> \
  --figcraft-page-id <figcraftPageId> \
  --offset-x <dx> --offset-y <dy>
```

| Flag | Meaning |
| --- | --- |
| `--figcraft-page-id` | Target page in the open file. Defaults to `currentPage` from `inspect_document`. |
| `--offset-x`, `--offset-y` | Page position of the new frame this run creates. Existing frames are never selected, moved or deleted. Default: `0`. |
| `--layout-refs` | Comma-separated Figma ref prefixes allowed to keep auto layout. Default: empty (`[]`). |
| `--page-id` | Skip the Figma page search when the owning page is known. |
| `--session-id` | Reuse a live Figma session. Acquisition retries once with a fresh session if it fails. |
| `--lookup-workers` | Parallel Figma page lookups. Default: `8`. Too many can hit the seat's MCP tool-call limit. |
| `--refresh-page-cache` | Ignore the cached page lookup report. |
| `--description` | Scan description. Default: `DFS scan for FigCraft port`. |
| `--density`, `--target-width` | Acquisition density and reference width. Defaults: `0.8` and `1280`. |

Before the run, call `figcraft_inspect_document()` and `figcraft_inspect_ui()` through the FigCraft MCP. If no file is open, or the target page cannot be identified, ask the user first. Choose `--figcraft-page-id` and an offset that puts the new frame in or near the open view without covering an existing frame. The runner always creates a new frame: there is no `--fresh-frame`, no frame selection, no `transform.moveTo` and no `edit.delete` on an existing layer.

What the command does:

- Writes `layout-filter.json` before the scan and plan, clears stale sources in the workdir, then acquires Figma metadata, design context and screenshot. A failed acquisition is retried once without the supplied `--session-id`.
- Once `raw/metadata.txt` and `raw/design-context.txt` are stable, it seeds pending asset URLs into `asset-map.json` and a staging map, starts `download_assets.py` and runs `dfs_scan.py` / `dfs_to_plan.py` while the download continues. The plan annotates `nodeRef`/`nodeRefs`/`nodeIndices`, then the staged results merge into `asset-map.json`.
- Before touching FigCraft, it writes `build-spec-original.json`, `layout-offset.json`, an initial `build-spec.json` and `figcraft-plan.json`. It then creates a new frame in the target page, applies inline text-run styles, rewrites `build-spec.json` with the parent-relative child coordinates actually used, and only then writes `asset-placement-ready.json` and `asset-execution-plan.json`.
- Executes placement as dry run then apply, exports the result, runs measured render comparison and the shape and position geometry gate. A non-passing geometry result fails the run. `port-run.json` carries every step, warning, timing, new root id and comparison number.

A failed asset that no emitted node references is a warning. A failed asset that **is** referenced is fatal. If the one-shot run reports `status: fail`, repair the helper or its test and rerun the single command. Do not hand-edit generated JSON, write inline placement code or patch the document manually.
