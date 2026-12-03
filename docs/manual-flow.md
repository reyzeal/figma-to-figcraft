# Manual flow

`figcraft.py run` is the default port command in [`SKILL.md`](../SKILL.md). Use these steps only when debugging a helper or when the user explicitly asks for a partial run. The one-shot command performs the same work and writes every JSON artifact before it mutates FigCraft.

## 1. Acquire

Get `fileKey` and `nodeId` from the Figma URL. Then run:

```bash
python3 <skill>/scripts/acquire.py \
  --workdir /absolute/workdir \
  --file-key <fileKey> \
  --node-id <nodeId>
```

`acquire.py` uses the bundled scripts under `<skill>/scripts/`:

- `port_files.py init --force` creates the work directory and refuses `$HOME`.
- `create_session` runs once. When `--session-id` is supplied, the session is reused and no extra `create_session` call is made.
- `prebuild.py fetch` and `figma_page_lookup.py` then run concurrently with that session. Fetch calls `get_metadata`, `get_design_context` and `get_screenshot`, then saves `reference.png`. Lookup walks top-level metadata, searches uncached pages with a bounded thread pool, cancels the rest after the first match, caches page XML under `pages/`, and writes `figma-page-lookup.json`.
- A successful page report is cached at `$FIGCRAFT_ACQUIRE_CACHE` (default `/tmp/figcraft-acquire-cache`) for `--page-cache-ttl` seconds (default 86400). A repeat run of the same file and node skips the lookup and records `pageCacheHit: true`. `--refresh-page-cache` forces a fresh lookup. Explicit `--page-id` bypasses the cache.

To reuse a page already found, pass `--page-id`. To reuse a live session, pass `--session-id`. Keep `--lookup-workers` moderate because too many parallel Figma calls can hit the seat's MCP tool-call limit.

Download context-referenced assets:

```bash
python3 <skill>/scripts/download_assets.py --workdir /absolute/workdir --workers 4
```

## 2. Scan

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

## 3. Emit a plan

```bash
python3 <skill>/scripts/dfs_to_plan.py \
  --scan /absolute/workdir/dfs-scan.json \
  --out /absolute/workdir/figcraft-plan.json \
  --build-spec /absolute/workdir/build-spec.json \
  --layout-filter /absolute/workdir/layout-filter.json
```

Pass the same `--layout-filter` the builder gets. The plan must describe the tree that will be built, so the filter decides which nodes own auto layout here too.

Every node gets a `placement`, and the spec records the same split under `layout`:

| `placement` | Meaning |
| --- | --- |
| `flow` | Its parent lays it out. `x`, `y`, `width` and `height` are dropped, along with any `absolute` flag. |
| `absolute` | Placed by the offset from its own parent box. |
| `fixed` | Not reachable from the root it was scanned under. Investigate before building. |

The decision walks the tree breadth first from the root and hands each level the answer already made for the level above, so a child never reads its own classes in isolation. `layout.flexible` lists the nodes that still own a layout after the filter. A node can be in both `absolute` and `flexible` when it is placed itself but lays out its own children.

Names are synced with what a layer shows. A text node keeps its Figma name unless that name only repeats the tag (`p`, `span`, `div`) or React's generated type (`Text`, `Paragraph 12`); then it takes its own text, cut at a word boundary to 60 characters. Layers with no name keep a unique, searchable one (`Text 1:4`, `Frame 1:5`). `dfs_to_plan.py` writes `name-sync.json` next to the plan with every rename and every layer that had no source name, and `summary.renamed` counts them.

The plan contains only nodes whose primitive is an allowed direct type or `vector`. Unsupported types are hierarchy anchors in `containers`. Children attach to the nearest emitted ancestor. Nodes with missing coordinates land in `unresolved`. `dfs_to_plan.py` also writes `build-spec.json` with the exact FigCraft `type`, annotates `asset-map.json` with `nodeRef`, records fallback-font text box repairs under the plan's top-level `textFit`, and copies Figma `inlineRuns` into spec nodes as `textRuns`. The one-shot command applies those runs with `text.style` after the text layers exist.

## 4. Build and place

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

`build-direct-result.json` maps Figma refs to FigCraft ids. A new frame arrives with one white solid fill, so `build_direct.py` clears `fills` explicitly for every frame, component, section and slice whose spec asked for none. Otherwise a wrapper Figma paints with nothing exports as a white card and reads as a wrong background rather than a missing one. Place assets with the bundled tool using that map and the same filter:

```bash
python3 <skill>/scripts/asset_placer.py \
  --workdir /absolute/workdir \
  --id-map /absolute/workdir/build-direct-result.json \
  --layout-filter /absolute/workdir/layout-filter.json \
  --document /absolute/workdir/document.figcraft \
  --apply
```

For live MCP work, inspect the FigCraft file, page and existing top-level layers with `inspect_document` before any mutation. If the target file or page is not certain, stop and ask the user. Select the target page explicitly and choose a position for the new frame that leaves existing frames uncovered. Omit `--document` when the bundled client cannot resolve a numeric document id. SVG assets use `file.import` then `node.reparent`; set absolute coordinates after reparenting.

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

A line drawn as a separator is flat on one axis, for example `0 x 17`. `create_node` drops the other dimension for exactly that shape, so the node arrives `0 x 0` and paints nothing. `build_direct.py` restores the box with one `node.set` right after creation (`degenerate_axis()`), because `node.set` keeps it. A zero-size frame is a real placeholder and is left alone.

An imported SVG does not carry its paint. `file.import` gives every vector the same near-black fill and no stroke, so a stroke-only icon (`<svg fill="none">` with `stroke="#3B0764"` on the paths) arrives as a solid blob and a purple outline arrives black. `svg_ink()` reads the ink the file actually declares, either an explicit shape `fill` first or else the shape `stroke`. `ink_steps()` turns it into one `node.set` on `$importedChild`: stroke ink becomes `strokes` with its `strokeWeight`, fill ink becomes `fills`. Root `fill="none"` is not ink, so it is skipped. Both run inside the wrapper sequence the placer already builds; there is no separate repair pass.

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

Verification is a separate pass. See [`verification.md`](verification.md) for render comparisons, geometry gates, repair and position checks.
