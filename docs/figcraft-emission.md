# FigCraft emission

Emission consumes `dfs-scan.json`. It never goes back to a screenshot for geometry or style.

## Command

```bash
python3 /home/reyzeal/.pi/agent/skills/figma-to-figcraft/scripts/dfs_to_plan.py \
  --scan /absolute/workdir/dfs-scan.json \
  --out /absolute/workdir/figcraft-plan.json \
  --build-spec /absolute/workdir/build-spec.json
```

`--strict` exits 1 when any node is unresolved, has a hard geometry gap, or has an unsupported primitive. Use it before a build attempt.

## Plan

`figcraft-plan.json` preserves the scan's primitive model:

```json
{
  "payloadModel": ["frame", "section", "slice", "rectangle", "ellipse", "polygon", "star", "line", "text", "component", "vector"],
  "containers": [],
  "nodes": [
    {
      "id": "frame:2973:17883",
      "dfsRef": "2973:17883",
      "parentRef": null,
      "depth": 0,
      "kind": "frame",
      "geometry": {"x": 0, "y": 0, "width": 1280, "height": 1076},
      "visible": true,
      "payload": {}
    }
  ],
  "unresolved": []
}
```

Rules:

- Emitted nodes have a `kind` in the allowed primitive set. `frame` is a real layer, not just a hierarchy anchor.
- `containers` holds unsupported source types. They are kept for audit and hierarchy, never approximated as frames.
- Children attach to the nearest emitted ancestor, which can be a `frame`, `section` or `component`.
- `geometry` prefers `relX/relY`, which the scanner derives by accumulating Figma's parent-relative `x/y` down the metadata tree. `absX/absY` are the same walk anchored at the page position of the root. A node without numeric x, y, width or height goes to `unresolved`.
- `build_direct.py` subtracts the parent's `x/y` from each node's `x/y` before calling `node.create`, because `node.create` coordinates are parent-relative. Passing root-relative coordinates to a child pushes it under sibling fills and makes the page look blank or covered.
- Text color is inherited from the nearest ancestor with `fill.color` when the text node has no explicit `text-[color:...]` class. Without this, text nodes can be created with no fills and render invisible.
- An icon asset is hosted by the nearest wrapper with its own `size-*`, `w-*` or `h-*` class. Only asset leaf descendants are marked `merged-into-parent`; the sized wrapper remains a layer. Do not attach an icon SVG to a large button or field wrapper.
- `border-[var(token,fallback)]` becomes `fill.stroke`; `border-[length:var(token,1px)]` and numeric px values become `borderWidth`. A stroke color such as `length:var(border,1px)` is invalid for `node.create` and fails the apply.
- Text with no literal value goes to `unresolved`. Missing geometry is never replaced with `0`.
- `payload` carries the scan's text or vector data plus appearance, fill, alignment, rotation, layout and effects. `build_properties()` emits FigCraft auto-layout keys into `build-spec.json`: `layout`, `gap`, `crossGap`, padding, `mainAlign`, `crossAlign`, `sizingH`, `sizingV` and `absolute`. `build_direct.py` sends them only for refs covered by `--layout-filter`; every other node keeps its measured coordinates.

## Build spec

`build-spec.json` uses the exact FigCraft `node.create` type. No layer is collapsed into a generic shape.

| Scan primitive | Build spec `type` |
| --- | --- |
| `frame` | `frame` |
| `section` | `section` |
| `slice` | `slice` |
| `rectangle` | `rectangle` |
| `ellipse` | `ellipse` |
| `polygon` | `polygon` |
| `star` | `star` |
| `line` | `line` |
| `text` | `text` |
| `component` | `component` |
| `INSTANCE` source | `component` |
| `vector` | `vector` |

A vector with a generated path carries `path`. A vector with a downloaded asset carries the asset var in `assets`; it is still `vector`. `dfs_to_plan.py` annotates `asset-map.json` with `nodeRef`, `nodeRefs` and `nodeIndices` for each asset var. `nodeIndices` preserves sibling order when an SVG is reparented into an auto-layout frame.

Build parent-first with `build_direct.py`. Dry-run first, then apply:

```bash
python3 /home/reyzeal/.pi/agent/skills/figma-to-figcraft/scripts/build_direct.py \
  --workdir /absolute/workdir \
  --spec build-spec.json \
  --layout-filter /absolute/workdir/layout-filter.json

python3 /home/reyzeal/.pi/agent/skills/figma-to-figcraft/scripts/build_direct.py \
  --workdir /absolute/workdir \
  --spec build-spec.json \
  --root-id <figcraftParentId> \
  --layout-filter /absolute/workdir/layout-filter.json \
  --apply
```

`layout-filter.json` is a JSON list of Figma ref prefixes. Only matching refs keep `layout`, `gap`, padding and alignment keys. `dfs_to_plan.py` takes the same `--layout-filter` and writes the resulting split into the spec's `layout` key: `flow` nodes are positioned by their parent and lose `x`, `y`, `width` and `height`, `absolute` nodes keep the offset from their own parent box, and `flexible` nodes are the ones that still own a layout. The walk runs breadth first from the root so each level uses the answer already made for its parent. A child keeps `sizingH`, `sizingV` and `absolute` only when its parent matches, because those keys need an auto-layout parent. `build_direct.py` sorts by `dfsIndex` and emits `index` so auto-layout children keep Figma reading order. Global auto layout reflows measured nodes and is not allowed.

`build-direct-result.json` holds the Figma ref to FigCraft id map. Place assets with the bundled tool and the same filter:

```bash
python3 /home/reyzeal/.pi/agent/skills/figma-to-figcraft/scripts/asset_placer.py \
  --workdir /absolute/workdir \
  --id-map /absolute/workdir/build-direct-result.json \
  --layout-filter /absolute/workdir/layout-filter.json \
  --document /absolute/workdir/document.figcraft \
  --apply
```

SVG assets use `file.import`, then `node.reparent`; absolute coordinates are set after reparenting. Assets under an allowed prefix flow with the parent layout instead of staying absolute.

`asset_placer.py` expects plan nodes keyed by `dfsRef`. Convert the list emitted by `dfs_to_plan.py` before placing assets:

```bash
python3 /home/reyzeal/.pi/agent/skills/figma-to-figcraft/scripts/plan_to_dict.py \
  --workdir /absolute/workdir --key dfsRef
```

FigCraft treats the x/y of a reparented imported SVG as parent-relative, even when `asset_placer.py` set it with `absolute: true`. Generate the correction commands instead of writing an inline script:

```bash
python3 /home/reyzeal/.pi/agent/skills/figma-to-figcraft/scripts/asset_coordinate_fixes.py \
  --workdir /absolute/workdir
```

Review `asset-coordinate-fixes.json` before applying. An asset with `status: "downloaded"` or `"cached"` and a valid `path` is placeable. A missing local file stays a gap. Do not invent an SVG path for a raster asset.

## Verification

Render the FigCraft result and the Figma reference at the same target width from `raw/fetch.json`. `fetch` asks Figma for `maxDimension` = `--target-width`, so `reference.png` is 1:1 with the export; a reference captured without it is capped at 1024 px on the long edge and every downstream number then compares two scales. Verify the two sizes match (`pixel_probe.py` reports them) before trusting a score. Record numbers in `<workdir>/verify.json`:

- root `figcraft_compare_design` score and mismatched node ids.
- `figcraft_compare_design_mask` score for each fixed ancestor.
- tool names actually used: `figcraft-cli mcp` uses unprefixed `design_context`/`export`; the gateway uses `figcraft_design_context`/`figcraft_export`.

Use helpers for the repeated inspection work instead of inline Python:

```bash
python3 /home/reyzeal/.pi/agent/skills/figma-to-figcraft/scripts/workdir_report.py \
  --workdir /absolute/workdir --ids 12242,12388
python3 /home/reyzeal/.pi/agent/skills/figma-to-figcraft/scripts/text_literal_check.py \
  --workdir /absolute/workdir --strict
python3 /home/reyzeal/.pi/agent/skills/figma-to-figcraft/scripts/pixel_probe.py \
  --ref /absolute/workdir/reference.png \
  --built /absolute/workdir/figcraft-built.png \
  --target-width 1280 bbox --region 960,670,1032,710 --predicate dark
```

`pixel_probe.py` takes root coordinates. Its actions are `sample`, `histogram`, `bbox`, `rows` and `grid`. Its predicates are `dark`, `nonwhite`, `gray`, `purple`, `orange` and `colored`. `workdir_report.py --ids` maps FigCraft ids back to Figma refs using `build-direct-result.json`. `text_literal_check.py --strict` exits 1 when a parser wrapper survives into emitted text.

Fix the scan or emission rule that produced the mismatch. Re-run `dfs_scan.py` after any source correction. Stop after three failed correction iterations on the same issue and report it.

## Failure rules

- `missing-position`, `missing-width`, `missing-height`: report the Figma layer id and leave it unresolved.
- `metadata-node-missing`: the layer came only from design context. It stays in the scan but contributes no geometry unless a class supplies one.
- `merged-into-parent`: an asset leaf whose fill and geometry are hosted by the nearest explicitly sized wrapper. The wrapper emits the vector; the leaf is not created.
- `missing-asset-file`: the URL exists but no local file was downloaded. Do not substitute a generated icon.
- `hidden-node`: keep the node for audit; emit it with `visible: false`.
- `orphan-node`: the context node could not be attached to the metadata tree. Inspect the design context before emitting it.
- `unsupported-primitive`: the source type has no direct counterpart. Keep it in `containers` and report it; do not approximate it with a frame.
- `Fill needs an auto layout parent`: strip `sizingH`, `sizingV` and `absolute` from children of static parents, or allowlist the parent.
- `unsupported image: unrecognized image format`: SVG was sent to `image.place`. Use `file.import` plus `node.reparent`, and set absolute coordinates after reparenting.
- `icon art clipped at its own corner`: the imported frame clips the art with its own bounds, which are the SVG's populated bounds and can start at -0.5 (Figma exports stroke icons with a half-pixel bleed). The placers set `clip: false` on the imported wrapper unless the source is a rounded avatar wrapper; anything drawn as a crop needs the source's own `clipPath` to decide it.
