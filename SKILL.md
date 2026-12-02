---
name: figma-to-figcraft
description: "Port a Figma frame into FigCraft with one compact scripted run: acquire, DFS scan, precompute all x/y JSON, build, place assets, export and verify. Use for Figma-to-FigCraft ports that need a complete DFS node audit and only directly mappable FigCraft primitives."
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
2. Do not write into `$HOME`. Require an explicit work directory, for example `/home/reyzeal/figcraft-dfs-<node-id>`.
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

## Workflow

### 0. One-shot run (default)

Normal ports use **one command**. Do not manually chain the individual steps below.

```bash
python3 <skill>/scripts/figcraft_wiring.py run \
  --workdir /absolute/workdir \
  --file-key <fileKey> \
  --node-id <nodeId> \
  --figcraft-page-id <figcraftPageId> \
  --offset-x <dx>
```

`--figcraft-page-id` defaults to the current FigCraft page from `inspect_document`; pass it explicitly when that is not the target page. `--offset-x` / `--offset-y` place the new frame away from existing frames. `--layout-refs` is a comma-separated allowlist of Figma ref prefixes allowed to keep auto layout; the default is empty (`[]`). `--page-id` skips the Figma page search, and `--session-id` reuses a session; acquisition retries once with a fresh session if that session fails. `--lookup-workers` bounds parallel Figma page lookups (default 8); `--refresh-page-cache` ignores the cached page report.

The command writes every arithmetic artifact **before** mutating FigCraft: `build-spec-original.json`, `layout-offset.json`, `build-spec.json`, `figcraft-plan.json` (dict form), `asset-placement-ready.json` and `asset-execution-plan.json`. It then builds, dry-runs asset execution, applies it, exports the new frame and runs measured verification. `port-run.json` is the final evidence: every step, warnings and comparison numbers.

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
  --build-spec /absolute/workdir/build-spec.json
```

The plan contains only nodes whose primitive is an allowed direct type or `vector`. Unsupported types are hierarchy anchors in `containers`. Children attach to the nearest emitted ancestor. Nodes with missing coordinates land in `unresolved`. `dfs_to_plan.py` also writes `build-spec.json` with the exact FigCraft `type`, and annotates `asset-map.json` with `nodeRef`.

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

`build-direct-result.json` maps Figma refs to FigCraft ids. Place assets with the bundled tool using that map and the same filter:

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

When a frame must be offset from an existing page, let `figcraft_wiring.py` precompute the offset JSON instead of doing coordinate arithmetic by hand. It wires the existing helpers; it does not change them. Keep the original spec as `build-spec-original.json`.

```bash
python3 <skill>/scripts/figcraft_wiring.py prepare --workdir /absolute/workdir --offset-x 400
python3 <skill>/scripts/figcraft_wiring.py build --workdir /absolute/workdir --root-id <pageId>
python3 <skill>/scripts/figcraft_wiring.py plan --workdir /absolute/workdir --offset-x 400 \
  --source-spec build-spec-original.json
python3 <skill>/scripts/figcraft_wiring.py assets --workdir /absolute/workdir --dry-run
python3 <skill>/scripts/figcraft_wiring.py assets --workdir /absolute/workdir
```

`plan` writes `asset-placement-ready.json` and `asset-execution-plan.json`; review those, then `assets` executes only those precomputed steps via the bundled MCP client. `assets` never calls `open_file`, so the current page stays selected.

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
python3 <skill>/scripts/figcraft_wiring.py verify --workdir /absolute/workdir --offset-x 400 \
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
```

`pixel_probe.py` takes root coordinates from `build-spec.json`. It supports `sample`, `histogram`, `bbox`, `rows` and `grid`. Predicates are `dark`, `nonwhite`, `gray`, `purple`, `orange` and `colored`. Record the numbers in `verify.json`; do not describe differences with adjectives alone.

## Helper scripts

| Script | Purpose |
| --- | --- |
| `scripts/figcraft_wiring.py` | One-shot `run` plus `prepare`, `build`, `plan`, `assets`, `verify` subcommands. All coordinate arithmetic is emitted as JSON before mutation. |
| `scripts/workdir_report.py` | Artifact sizes, source info, asset failures, scan gaps, plan and spec counts, build errors, placement failures and FigCraft id to Figma ref reverse map. |
| `scripts/plan_to_dict.py` | Convert plan nodes from list to dict keyed by `dfsRef` or `id`, with a list backup. |
| `scripts/asset_coordinate_fixes.py` | Generate parent-relative `node.set` commands for imported SVG roots. Writes `asset-coordinate-fixes.json`; never applies changes. |
| `scripts/text_literal_check.py` | Find JSX wrappers or `${...}` text left in emitted scan, plan and spec files. `--strict` exits 1 on hits. |
| `scripts/pixel_probe.py` | PIL sampling, color histograms, bounding boxes, row scans and coarse grids comparing the Figma reference with a FigCraft export. |
| `tests/test_helpers.py` | Regression tests for all helpers. Run with the main test file before delivery. |
| `tests/test_acquisition.py` | Regression tests for MCP SSE retry, bounded asset downloads and deterministic page search. |

Run all three test files after changing the parser, emitter, helpers, wiring or acquisition scripts:

```bash
python3 <skill>/tests/test_dfs_scan.py
python3 <skill>/tests/test_helpers.py
python3 <skill>/tests/test_acquisition.py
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
| `asset-map.json` | URL to local asset mapping |
| `dfs-scan.json` | complete DFS node audit |
| `figcraft-plan.json` | direct-primitive emission plan |
| `build-spec.json` | exact `create_node` type input |
| `layout-filter.json` | Figma ref prefixes allowed to keep auto-layout props |
| `build-direct-result.json` | Figma ref to FigCraft id map |
| `asset-placement.json` | asset placement report |
| `asset-placement-ready.json` | post-processed placement report with corrected page and parent-relative coordinates |
| `asset-execution-plan.json` | exact command sequence for `figcraft_wiring.py assets` |
| `asset-execution-result.json` | executed asset steps and MCP responses |
| `asset-coordinate-fixes.json` | generated parent-relative SVG root corrections |
| `verify.json` | measured render comparisons from the manual flow |
| `verify-wiring.json` | measured render comparisons from the one-shot run |
| `port-run.json` | one-shot final report: steps, warnings, root id and comparison numbers |

## Failure rules

- A one-shot `status: fail` means the flow is flawed, not that the workdir needs manual repair. Fix the helper or its test and rerun `figcraft_wiring.py run`.
- A stale Figma session that produces malformed SSE is retried once with a fresh session by the one-shot command. Do not reuse the stale `--session-id`.
- `unreferenced-assets-failed` is a warning when the failed asset is not attached to any emitted node; `referenced assets failed to download` is fatal.
- `data/clientLanguages must be string` means the Figma context call used arrays. The acquisition wrapper uses comma-separated strings.
- An unterminated JSON string from Figma MCP can be a truncated SSE event. The bundled `figma_direct.py` joins continuation lines with `''` and retries malformed or failed responses three times with backoff. If it still fails, rerun the fetch before changing the parser.
- `unsupported-primitive` means the source node has no direct FigCraft counterpart. Keep it for audit and hierarchy; do not substitute a frame.
- `Fill needs an auto layout parent` means `sizingH`, `sizingV` or `absolute` reached a child of a static parent. Strip those keys or add the parent to the layout filter.
- `unsupported image: unrecognized image format` means `image.place` was used for an SVG. Use `file.import` plus `node.reparent` instead.
- A missing asset URL means the download step was skipped or the context used a data URI. Record it in `gaps`; do not substitute a generated icon.
- A virtual id such as `I2981:53601;3340:2356` is canonicalized to `2981:53601;3340:2356` in the scan and plan. The raw id stays in `rawId`.
