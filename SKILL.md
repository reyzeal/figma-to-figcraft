---
name: figma-to-figcraft
description: "Port a Figma frame into FigCraft with one compact scripted run: acquire with concurrent asset download, DFS scan, precompute all x/y JSON, build, place assets, export and verify. Use for Figma-to-FigCraft ports that need a complete DFS node audit and only directly mappable FigCraft primitives."
allowed-tools: Read Write Edit Glob Grep Bash
---

# Figma to FigCraft, DFS scan

This skill bundles the proven Figma acquisition flow directly under `scripts/` and replaces hand-authored layer mapping with a deterministic depth-first scan. The old `figma-to-figcraft-port` skill is archived outside the active skills directory; this skill has no dependency on it. Only directly mappable FigCraft primitives are allowed: `frame`, `section`, `slice`, `rectangle`, `ellipse`, `polygon`, `star`, `line`, `text`, `component`, plus `vector` for native vectors and raster assets. Unsupported Figma types stay in the audit with an `unsupported-primitive` gap instead of becoming approximate layers.

Read these before starting:

- `docs/figma-acquisition.md` for file, page, session, metadata, design context and screenshot retrieval.
- `docs/dfs-schema.md` for the exact JSON contract.
- `docs/figcraft-emission.md` for turning a scan into a FigCraft spec.

Do not write one-off Python or shell snippets for artifact inspection, id mapping, plan shape conversion, SVG coordinate repair, literal text checks or pixel probing. The helper scripts below exist for those jobs. If a genuinely new need appears, add a helper with tests instead of writing inline code.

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
14. Execute multiple asset placements in one FigCraft `batch` call, not one round trip per asset. Use `$ref` aliases for created ids, verify imported targets in a second batch, delete placeholders in a third, and keep per-asset rollback with `onError: "continue"`.
15. A text layer that needs fallback-face width is widened on the layer itself. Never widen its ancestors to make room: that moves measured siblings. Let an ancestor that would crop the label set `clip: false`. Inline spans keep their own colors and weights as `text.style` ranges applied after build.

## Workflow

### 0. One-shot run (default)

Normal ports use **one command**. Do not manually chain the individual steps below.

```bash
python3 <skill>/scripts/figcraft.py run \
  --workdir /absolute/workdir \
  --file-key <fileKey> \
  --node-id <nodeId> \
  --figcraft-page-id <figcraftPageId> \
  --offset-x <dx>
```

`--figcraft-page-id` defaults to the current FigCraft page from `inspect_document`; pass it explicitly when that is not the target page. `--offset-x` / `--offset-y` set the page position of the ported frame. A rerun rebuilds into the frame left by the previous run instead of appending another one; pass `--fresh-frame` when a genuinely new frame is wanted. `--layout-refs` is a comma-separated allowlist of Figma ref prefixes allowed to keep auto layout; the default is empty (`[]`). `--page-id` skips the Figma page search, and `--session-id` reuses a session; acquisition retries once with a fresh session if that session fails. `--lookup-workers` bounds parallel Figma page lookups (default 8); `--refresh-page-cache` ignores the cached page report.

Once `raw/metadata.txt` and `raw/design-context.txt` are stable, the command seeds pending asset URLs, starts `download_assets.py` into `asset-map.download.json`, and runs `dfs_scan.py` / `dfs_to_plan.py` while the download continues. After the plan annotates `nodeRef`/`nodeRefs`/`nodeIndices`, the staged results are merged into `asset-map.json`, so placement sees both downloaded paths and plan refs. Pending assets do not trigger `missing-asset-file`; failed assets still do.

Before touching FigCraft, the command writes `build-spec-original.json`, `layout-offset.json`, an initial `build-spec.json` and `figcraft-plan.json` (dict form). It then builds or rebuilds the frame, applies inline text-run styles, rewrites `build-spec.json` with the parent-relative child coordinates actually used, and only then writes `asset-placement-ready.json` and `asset-execution-plan.json`. Execution is dry-run, applied, exported, followed by measured render comparison and the shape/position geometry gate; a non-passing geometry result fails the run. `port-run.json` is the final evidence: every step, warnings, step timing, reused root id and comparison numbers.

A failed asset that no emitted node references is a warning. A failed asset that **is** referenced is fatal. If the one-shot run reports `status: fail`, repair the helper or its test and rerun the single command. Do not hand-edit generated JSON, write inline placement code, or patch the document manually.

Sections 1–4 below document what the one-shot command performs. Use them only when debugging a helper or when the user explicitly asks for a partial run.

### 1. Acquire

Get `fileKey` and `nodeId` from the Figma URL. Then run:

```bash
python3 <skill>/scripts/acquire.py \
  --workdir /absolute/workdir \
  --file-key <fileKey> \
  --node-id <nodeId>
```

`acquire.py` uses the bundled scripts under `<skill>/scripts/`:

- `port_files.py init --force` creates the work directory and refuses `$HOME`.
- `create_session` runs once; when `--session-id` is supplied the session is reused and no extra `create_session` call is made.
- `prebuild.py fetch` and `figma_page_lookup.py` then run concurrently with that session. Fetch calls `get_metadata`, `get_design_context` and `get_screenshot`, then saves `reference.png`. Lookup walks top-level metadata, searches uncached pages with a bounded thread pool, cancels the rest after the first match, caches page XML under `pages/`, and writes `figma-page-lookup.json`.
- A successful page report is cached at `$FIGCRAFT_ACQUIRE_CACHE` (default `/tmp/figcraft-acquire-cache`) for `--page-cache-ttl` seconds (default 86400). A repeat run of the same file/node skips the lookup and records `pageCacheHit: true`; `--refresh-page-cache` forces a fresh lookup. Explicit `--page-id` bypasses the cache.

To reuse a page already found, pass `--page-id`. To reuse a live session, pass `--session-id`. Keep `--lookup-workers` moderate: too many parallel Figma calls can hit the seat's MCP tool-call limit.

Download context-referenced assets:

```bash
python3 <skill>/scripts/download_assets.py --workdir /absolute/workdir --workers 4
```

### 2. Scan

```bash
python3 <skill>/scripts/dfs_scan.py \
  --workdir /absolute/workdir \
  --node-id <nodeId> \
  --out /absolute/workdir/dfs-scan.json
```

The scanner merges two sources:

- `raw/metadata.txt`: authoritative XML geometry, hierarchy, names, visibility and Figma node types.
- `raw/design-context.txt`: React/Tailwind JSX with `data-node-id`, `data-name`, `className`, literal text and asset constants.

It writes `dfsIndex`, `depth`, `parentId`, `childIds`, and seven complete property groups for each node: `position`, `alignment`, `rotation`, `layout`, `appearance`, `fill`, `effects`. Add `--strict` to exit 1 when any node has a hard gap.

Inspect the scan summary first, then sample nodes with `--print-id <id>` or `--print-limit`. Do not continue with unresolved top-level geometry.

### 3. Emit a plan

```bash
python3 <skill>/scripts/dfs_to_plan.py \
  --scan /absolute/workdir/dfs-scan.json \
  --out /absolute/workdir/figcraft-plan.json \
  --build-spec /absolute/workdir/build-spec.json \
  --layout-filter /absolute/workdir/layout-filter.json
```

Pass the same `--layout-filter` the builder gets. The plan has to describe the tree that will be built, so the filter decides which nodes own auto layout here too.

Every node gets a `placement`, and the spec records the same split under `layout`:

| `placement` | Meaning |
| --- | --- |
| `flow` | Its parent lays it out. `x`, `y`, `width` and `height` are dropped, and any `absolute` flag with them. |
| `absolute` | Placed by the offset from its own parent box. |
| `fixed` | Not reachable from the root it was scanned under. Investigate before building. |

The decision walks the tree breadth first from the root and hands each level the answer already made for the level above, so a child never reads its own classes in isolation. `layout.flexible` lists the nodes that still own a layout after the filter; a node can be in both `absolute` and `flexible` when it is placed itself but lays out its own children.

Names are synced with what a layer shows. A text node keeps its Figma name unless that name only repeats the tag (`p`, `span`, `div`) or React's generated type (`Text`, `Paragraph 12`); then it takes its own text, cut at a word boundary to 60 characters. Layers with no name keep a unique, searchable one (`Text 1:4`, `Frame 1:5`). `dfs_to_plan.py` writes `name-sync.json` next to the plan with every rename and every layer that had no source name, and `summary.renamed` counts them.

The plan contains only nodes whose primitive is an allowed direct type or `vector`. Unsupported types are hierarchy anchors in `containers`. Children attach to the nearest emitted ancestor. Nodes with missing coordinates land in `unresolved`. `dfs_to_plan.py` also writes `build-spec.json` with the exact FigCraft `type`, annotates `asset-map.json` with `nodeRef`, records fallback-font text box repairs under the plan's top-level `textFit`, and copies Figma `inlineRuns` into spec nodes as `textRuns`. The one-shot command applies those runs with `text.style` after the text layers exist.

Build parent-first with the direct builder. Dry-run first, then apply:

```bash
python3 <skill>/scripts/build_direct.py \
  --workdir /absolute/workdir \
  --spec build-spec.json \
  --layout-filter /absolute/workdir/layout-filter.json
python3 <skill>/scripts/build_direct.py \
  --workdir /absolute/workdir \
  --spec build-spec.json \
  --root-id <figcraftParentId> \
  --layout-filter /absolute/workdir/layout-filter.json \
  --apply
```

`layout-filter.json` is a JSON list of Figma ref prefixes that own auto layout. A node keeps its own layout keys only when its ref matches. A child keeps `sizingH`, `sizingV` and `absolute` only when its parent matches, because those keys need an auto-layout parent. `build_direct.py` also emits `index` from the DFS sibling order so auto-layout children keep Figma reading order.

`build-direct-result.json` maps Figma refs to FigCraft ids. A new frame arrives with one white solid fill, so `build_direct.py` clears `fills` explicitly for every frame, component, section and slice whose spec asked for none — otherwise a wrapper Figma paints with nothing exports as a white card and reads as a wrong background rather than a missing one. Place assets with the bundled tool using that map and the same filter:

```bash
python3 <skill>/scripts/asset_placer.py \
  --workdir /absolute/workdir \
  --id-map /absolute/workdir/build-direct-result.json \
  --layout-filter /absolute/workdir/layout-filter.json \
  --document /absolute/workdir/document.figcraft \
  --apply
```

For live MCP work, select the target page first and omit `--document` when the bundled client cannot resolve a numeric document id. SVG assets use `file.import` then `node.reparent`; set absolute coordinates after reparenting.

Keep the plan's `dfsRef` on every emitted node. It is the audit trail back to the Figma layer.

`asset_placer.py` expects `figcraft-plan.json` nodes as an object keyed by `dfsRef`, while `dfs_to_plan.py` writes a list. Convert the plan with the helper before placing assets:

```bash
python3 <skill>/scripts/plan_to_dict.py --workdir /absolute/workdir --key dfsRef
```

The helper saves the original list as `figcraft-plan-list.json`. Use `--key id` only for a workflow that explicitly expects ids.

Imported SVG roots use absolute Figma coordinates during `file.import`, then become parent-relative after `node.reparent`. Generate the correction commands with the helper and review the report before applying:

```bash
python3 <skill>/scripts/asset_coordinate_fixes.py --workdir /absolute/workdir
python3 <skill>/scripts/asset_coordinate_fixes.py --workdir /absolute/workdir --commands-only
```

When a frame must be offset from an existing page, let `figcraft.py` precompute the offset JSON instead of doing coordinate arithmetic by hand. It wires the existing helpers; it does not change them. Keep the original spec as `build-spec-original.json`.

Build specs declare `coordinateSpace`: `dfs_to_plan.py` emits `root-relative`, `plan_spec.py` emits `parent-relative`. Legacy specs without the field are treated as root-relative. `figcraft.py plan` converts both to one canonical root-relative `canonicalGeometry` for `file.import`, derives the parent's root-relative position from the full `parentRef` chain, and converts to parent-relative only in the final `node.set`. Never subtract a raw parent-local `x/y` from a root-relative target; nested parents make that arithmetic wrong. `verify` rechecks `pageX/pageY`, `canonicalGeometry` and `relativeX/relativeY` in the same space.

A line drawn as a separator is flat on one axis: `0 x 17`. `create_node` drops the other dimension for exactly that shape, so the node arrives `0 x 0` and paints nothing. `build_direct.py` restores the box with one `node.set` right after creation (`degenerate_axis()`), because `node.set` keeps it. A zero-size frame is a real placeholder and is left alone.

An imported SVG does not carry its paint. `file.import` gives every vector the same near-black fill and no stroke, so a stroke-only icon (`<svg fill="none">` with `stroke="#3B0764"` on the paths) arrives as a solid blob and a purple outline arrives black. `svg_ink()` reads the ink the file actually declares — an explicit shape `fill` first, else the shape `stroke` — and `ink_steps()` turns it into one `node.set` on `$importedChild`: stroke ink becomes `strokes` with its `strokeWeight`, fill ink becomes `fills`. Root `fill="none"` is not ink, so it is skipped. Both run inside the wrapper sequence the placer already builds; there is no separate repair pass.

Conditional JSX assets are classified as `active`, `inactive` or `unknown` from function defaults. Only statically known-false branches are skipped: `showBadge = false` with `showBadge && (...)`, `showBadge ? <A /> : null`, the else branch when the default is true, and nested `&&` whose effective value is false. Dynamic conditions such as `items.length > 0 && <ItemIcon />` or an untyped prop remain `unknown` and keep their assets. Never treat `unknown` as false.

```bash
python3 <skill>/scripts/figcraft.py prepare --workdir /absolute/workdir --offset-x 400
python3 <skill>/scripts/figcraft.py build --workdir /absolute/workdir --root-id <pageId>
python3 <skill>/scripts/figcraft.py plan --workdir /absolute/workdir --offset-x 400 \
  --source-spec build-spec-original.json
python3 <skill>/scripts/figcraft.py assets --workdir /absolute/workdir --dry-run
python3 <skill>/scripts/figcraft.py assets --workdir /absolute/workdir
```

`plan` writes `asset-placement-ready.json` and `asset-execution-plan.json`; review those, then `assets` executes only those precomputed steps via the bundled MCP client. `assets` never calls `open_file`, so the current page stays selected. With more than one placement, the non-dry run calls `batch` with `onError: "continue"`: `asset_batch.py` maps `$imported`/`$importedChild`/`$placed` to `$ref` aliases, `asset_batch_executor.py` journals the result, verifies replacements, and deletes placeholders only for verified assets. Failed assets still roll back independently. Dry runs and a single placement use the sequential `_execute_asset` path.

### 4. Verify

Render the FigCraft result and the Figma reference at the same target width from `raw/fetch.json`. Use `figcraft_compare_design` first, then mask comparisons for the highest-scoring mismatched ancestors. Record numbers in `<workdir>/verify.json`:

- `figcraft_compare_design` score and mismatched node ids.
- `figcraft_compare_design_mask` score per fixed ancestor.
- `figcraft_design_context` and `figcraft_export` tool names. Unprefixed tool names are used with `figcraft-cli mcp`; prefixed names are used through the gateway.

Correct the scan or emission, not the screenshot. Re-run the scanner after any source correction. Keep a correction log with at most three iterations per issue.

Use the helper scripts for repeated verification queries:

```bash
python3 <skill>/scripts/workdir_report.py --workdir /absolute/workdir
python3 <skill>/scripts/workdir_report.py --workdir /absolute/workdir --ids 12242,12388
python3 <skill>/scripts/text_literal_check.py --workdir /absolute/workdir --strict
python3 <skill>/scripts/figcraft.py verify --workdir /absolute/workdir --offset-x 400 \
  --root-id <newFrameId> --compare-image /absolute/workdir/figcraft-built.png \
  --compare-image /absolute/workdir/reference.png
python3 <skill>/scripts/pixel_probe.py \
  --ref /absolute/workdir/reference.png \
  --built /absolute/workdir/figcraft-built.png \
  --target-width 1280 sample --points '32,826 1071,690'
python3 <skill>/scripts/pixel_probe.py \
  --ref /absolute/workdir/reference.png \
  --built /absolute/workdir/figcraft-built.png \
  --target-width 1280 bbox --region 960,670,1032,710 --predicate dark
python3 <skill>/scripts/figcraft.py geometry --workdir /absolute/workdir \
  --root-id <newFrameId> --strict
```

`pixel_probe.py` takes root coordinates from `build-spec.json`. It supports `sample`, `histogram`, `bbox`, `rows` and `grid`. Predicates are `dark`, `nonwhite`, `gray`, `purple`, `orange` and `colored`. Record the numbers in `verify.json`; do not describe differences with adjectives alone.

`geometry` measures the built layers and compares every node against `geometry-metadata.json`. Read `distortion-report.json` before calling a build correct. `distorted` means an element that must keep its proportion changed shape; `scaled` means the proportion held and only the size differs; `free` means the role follows layout, so the ratio is not a constraint.

Evidence is reported, not implied. `geometry-validation.json` carries `evidence.source`:

- `figcraft-document` — the document answered and `evidence.layersMappedToFigma` layers were matched to a Figma ref. This is the only result that says anything about the render.
- `build-spec` — only reached with an explicit `--no-document`. It compares input geometry with itself and proves arithmetic, not rendering.

When a document is requested (`--root-id` or `--ids`) but **no** layer carries a `figmaRef`, the command exits 1 with `no-layer-mapped-to-a-figma-ref` instead of falling back to the spec.

FigCraft has no API that stores a layer's originating Figma node, so no document ever carries `figmaRef` on its own. Pass the mapping explicitly:

    geometry --workdir /tmp/port --fixture build-direct-result.json

`--fixture` accepts `build-direct-result.json` (its `ids` object is already `figmaRef -> layerId`), a flat `{"1:2": 14030}` map, or `{"nodes": {...}}`. Each mapped layer is then measured by id, and the run reports `fixture-measured: 194 of 217` so a partial map is visible rather than assumed complete.

Repair is opt-in and never touches the FigCraft document. It writes **`build-spec-repaired.json`**, a sibling of the spec it came from, then the normal build applies it:

```bash
python3 <skill>/scripts/figcraft.py geometry --workdir /absolute/workdir --repair-dry-run
python3 <skill>/scripts/figcraft.py geometry --workdir /absolute/workdir --repair
python3 <skill>/scripts/figcraft.py build --workdir /absolute/workdir \
  --root-id <parentId> --use-repair
python3 <skill>/scripts/figcraft.py geometry --workdir /absolute/workdir \
  --root-id <newFrameId> --refresh --strict
```

The repaired spec is deliberately separate: `prepare` regenerates `build-spec.json` from `build-spec-original.json`, so an in-place repair would be erased by the next `prepare`. `--use-repair` fails loudly when no repaired spec exists instead of silently building the unrepaired one.

Only roles with a deterministic geometry rule are corrected: `image`, `vector`, `icon`, `logo` whose policy sets `preserveAspect`. Text is never resized by ratio, containers and frames follow layout, and a `cropped` image keeps its crop. A node whose spec hugs one axis is `unsafe`, because the document owns that dimension. Everything else lands in `repair-plan.json` under `review` with the reason it was refused — show that list, do not overrule it by hand.

`repair-plan.json` is the plan, `repair-journal.json` records what changed (`before`, `after`, `keptAxis`, `confidence`), and `build-spec-repaired.json` is the corrected input. A repair is a hypothesis: a spec that changed since the report is rejected as `spec-changed-since-report`, and nothing counts as fixed until the rebuilt geometry validates. If `--strict` still fails, fix the helper that emits the wrong size rather than patching the result.

### Position, not just shape

Aspect ratio answers "is it the right shape". It cannot answer "is it in the right place": a sidebar 48px wide in Figma and 320px wide in the build keeps every internal proportion and is still wrong. `layout_validator.py` covers that half, on the same measured tree, so it costs no extra document reads.

Two coordinate spaces, because they fail differently:

| space | reference | catches |
| --- | --- | --- |
| `root` | the Figma root frame | a panel framed against the artboard instead of its own parent |
| `parent` | the node's nearest measured ancestor | a band that starts 114px too low inside a correct shell |

Both sides are moved into the same space before they are subtracted: a build that sits elsewhere on the page is not a layout error, so the two roots are aligned first and only the remaining delta is scored. Offsets are divided by the *reference* box, never by the element — 2px is 2px whether the element is 8px or 800px wide.

Thresholds (`POSITION_SEVERITY`, applied to both offset and size): `high` at 5%, `medium` at 2%, `low` at 1%, and `none` below that or within `SUBPIXEL_PX` (1px) on a size.

Two exceptions keep the report honest rather than quiet:

- **Sub-pixel text.** A measured text width carries a fraction of a pixel of rasterisation, so 1px on a 40px word is not reported.
- **Text flow.** A text box is as big as its glyphs. Line count and characters are both read; when both match, a size difference is how the renderer reports the box and is not scored. A rewrap is scored.

`geometry` runs it automatically and writes `layout-report.json`. The command's `status` is `pass` only when the shape pass and the position pass both pass. `--no-layout` skips it, `--layout-out` moves the report.

A measured parent that says only where it sits still owns a content box, so its `relX`/`relY` is the origin for the context-only children inside it. Summing such a chain across several context-only levels is `child_offset()` in `dfs_scan.py`. Dropping the measured term collapses a 32px avatar to `(0,0)`; adding it twice doubles the offset.

## Helper scripts

| Script | Purpose |
| --- | --- |
| `scripts/figcraft.py` | Command-line entry: one-shot `run` plus `prepare`, `build`, `plan`, `assets`, `verify`, `geometry` subcommands. `run` rebuilds the previous frame by default; `--fresh-frame` creates a new one. `plan` emits canonical root-relative geometry with nested-parent conversion; `geometry` checks aspect ratio and position. |
| `scripts/pipeline_async.py` | Seed pending asset URLs from design context, wait for stable sources and merge the staged download results into the annotated `asset-map.json`. |
| `scripts/text_layout.py` | Repair text boxes against the installed fallback face and turn spec `textRuns` into `text.style` range commands applied after the text layers exist. |
| `scripts/workdir_report.py` | Artifact sizes, source info, asset failures, scan gaps, plan and spec counts, build errors, placement failures and FigCraft id to Figma ref reverse map. |
| `scripts/plan_to_dict.py` | Convert plan nodes from list to dict keyed by `dfsRef` or `id`, with a list backup. |
| `scripts/asset_coordinate_fixes.py` | Generate parent-relative `node.set` commands for imported SVG roots. Writes `asset-coordinate-fixes.json`; never applies changes. |
| `scripts/text_literal_check.py` | Find JSX wrappers or `${...}` text left in emitted scan, plan and spec files. `--strict` exits 1 on hits. |
| `scripts/pixel_probe.py` | PIL sampling, color histograms, bounding boxes, row scans and coarse grids comparing the Figma reference with a FigCraft export. |
| `scripts/geometry_analyzer.py` | Normalized geometry IR from `dfs-scan.json`: numeric `aspectRatio`, frame box, intrinsic asset box (SVG painted bounds, raster pixels), layout mode, constraints, sizing, visibility, asset ownership. Writes `geometry-metadata.json`. |
| `scripts/aspect_ratio_validator.py` | Compare the IR with built FigCraft sizes per node role. Reports aspect-ratio error, scale error, status, severity. Writes `distortion-report.json`. |
| `scripts/layout_validator.py` | Compare each node's position and size, in the root frame's space and in its parent's. Aligns the two roots first so a page offset is not scored, divides offsets by the reference box, tolerates sub-pixel text and unchanged text flow. Writes `layout-report.json`. |
| `scripts/aspect_ratio_repair.py` | Turn `distortion-report.json` into safe size corrections. Preserved-aspect roles only; text, layout roles, cropped images and single-hug-axis nodes are refused with a reason. Writes `repair-plan.json`, `repair-journal.json` and `build-spec-repaired.json`; never edits the FigCraft document or the pre-repair spec. |
| `scripts/asset_transaction.py` | Per-asset transaction journal: checkpoints, compensation records, interrupted-asset recovery and final status. |
| `tests/test_dfs_scan.py` | Regression tests for DFS parsing, tri-state conditional asset visibility (`active`/`inactive`/`unknown`, including nested `&&` and ternary branches), explicit-sized asset leaf hosts, and pending-vs-failed asset gaps. |
| `tests/test_pipeline_async.py` | Regression tests for early pending asset maps, staged map merge, source readiness and stale-source cleanup. |
| `tests/test_text_layout.py` | Regression tests for fallback text-fit widening (including clipping ancestors), Tailwind `var()` colors, inline run extraction and one-batch run styling. |
| `tests/test_helpers.py` | Regression tests for all helpers. Run with the main test file before delivery. |
| `tests/test_asset_transactions.py` | Regression tests for rollback, verification gate, partial status, recovery and dry-run isolation. |
| `tests/test_asset_batch.py` | Regression tests for batch refs, per-asset response extraction, verification/delete batches, placeholder-delete rollback and replacement id mapping. |
| `tests/test_acquisition.py` | Regression tests for MCP SSE retry, bounded asset downloads and deterministic page search. |
| `tests/test_geometry.py` | Regression tests for the geometry IR, asset-host ownership, intrinsic vs frame ratio, role policy, uniform-scale vs distortion, and the `geometry` wiring command. |
| `tests/test_layout.py` | Regression tests for the position pass: shared page translation, sidebar width against the artboard, parent-space detection, sub-pixel text, text flow (rewrap vs same content), unmeasured nodes and a missing root. |
| `tests/test_repair.py` | Regression tests for repair classification, the corrected size math (anchor axis and headroom), dry-run vs apply, artifact separation from `prepare`, and stale-report rejection. |

Run the full suite after changing the parser, emitter, helpers, wiring or acquisition scripts. It covers tri-state conditional visibility, nested conditions, dynamic conditions that stay `unknown`, icon host sizing, staged asset downloads, batches, rollback, geometry and position checks:

```bash
python3 -m unittest discover -s <skill>/tests -v
python3 -m compileall -q <skill>/scripts <skill>/tests
```

## Work directory files

| Path | Purpose |
| --- | --- |
| `raw/fetch.json` | fileKey, nodeId, sessionId, density, targetWidth |
| `raw/metadata.txt` | selected-node XML from Figma |
| `raw/design-context.txt` | generated React/Tailwind context |
| `raw/screenshot.txt` | screenshot tool response |
| `reference.png` | downloaded Figma reference |
| `figma-page-lookup.json` | owning page id and name |
| `pages/<page-id>.txt` | cached page metadata |
| `assets/` | downloaded SVG/PNG assets |
| `asset-map.json` | URL to local asset mapping, annotated with plan refs after the staged merge |
| `asset-map.download.json` | staged download results merged into `asset-map.json` after plan annotation |
| `dfs-scan.json` | complete DFS node audit |
| `figcraft-plan.json` | direct-primitive emission plan, with per-node `placement` |
| `name-sync.json` | renamed layers and layers that had no Figma name |
| `build-spec.json` | exact `create_node` type input |
| `layout-filter.json` | Figma ref prefixes allowed to keep auto-layout props |
| `build-direct-result.json` | Figma ref to FigCraft id map |
| `asset-placement.json` | asset placement report |
| `asset-placement-ready.json` | post-processed placement report with corrected page and parent-relative coordinates |
| `asset-execution-plan.json` | exact command sequence for `figcraft.py assets` |
| `asset-execution-result.json` | per-asset statuses, errors and MCP responses |
| `asset-execution-journal.json` | transaction journal: operations, created ids, compensations and checkpoints |
| `asset-coordinate-fixes.json` | generated parent-relative SVG root corrections |
| `geometry-validation.json` | shape and position verdict from `geometry`, including evidence source |
| `distortion-report.json` | per-node aspect-ratio and scale verdicts |
| `layout-report.json` | root-space and parent-space position comparisons |
| `verify.json` | measured render comparisons from the manual flow |
| `verify-wiring.json` | measured render comparisons from the one-shot run |
| `port-run.json` | one-shot final report: steps, warnings, timing, reused root id, geometry verdict and comparison numbers |

## Failure rules

- A one-shot `status: fail` means the flow is flawed, not that the workdir needs manual repair. Fix the helper or its test and rerun `figcraft.py run`.
- One-shot also fails when `geometry-validation.json` is not `pass`, even if the render comparison looks acceptable. Read its shape verdict, `distortion-report.json` and `layout-report.json` before rebuilding.
- `figcraft.py assets` exits 0 for `pass`, 2 for `partial` (at least one asset committed, another failed) and 1 for `fail`. Read `asset-execution-result.json` for the per-asset errors; the final report is written even when a session-level exception occurs.
- Placeholder `edit.delete` runs only after `verify_replacement` confirms the imported root and child. If verification fails, the asset is rolled back (import root deleted) and the placeholder stays.
- An asset journaled as `running` is an interrupted transaction: the next non-dry `assets` run compensates it before executing the new plan. `rollback_incomplete` means an operation had no automatic undo; do not treat it as a clean rollback.
- A stale Figma session that produces malformed SSE is retried once with a fresh session by the one-shot command. Do not reuse the stale `--session-id`.
- `unreferenced-assets-failed` is a warning when the failed asset is not attached to any emitted node; `referenced assets failed to download` is fatal.
- `data/clientLanguages must be string` means the Figma context call used arrays. The acquisition wrapper uses comma-separated strings.
- An unterminated JSON string from Figma MCP can be a truncated SSE event. The bundled `figma_direct.py` joins continuation lines with `''` and retries malformed or failed responses three times with backoff. If it still fails, rerun the fetch before changing the parser.
- `unsupported-primitive` means the source node has no direct FigCraft counterpart. Keep it for audit and hierarchy; do not substitute a frame.
- `Fill needs an auto layout parent` means `sizingH`, `sizingV` or `absolute` reached a child of a static parent. Strip those keys or add the parent to the layout filter.
- `unsupported image: unrecognized image format` means `image.place` was used for an SVG. Use `file.import` plus `node.reparent` instead.
- A missing asset URL means the download step was skipped or the context used a data URI. Record it in `gaps`; do not substitute a generated icon.
- A virtual id such as `I2981:53601;3340:2356` is canonicalized to `2981:53601;3340:2356` in the scan and plan. The raw id stays in `rawId`.
