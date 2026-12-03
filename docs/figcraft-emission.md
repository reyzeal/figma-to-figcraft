# FigCraft emission

Emission consumes `dfs-scan.json`. It never goes back to a screenshot for geometry or style. Verification belongs in [`verification.md`](verification.md), and error recovery belongs in [`troubleshooting.md`](troubleshooting.md).

## Command

```bash
python3 <skill>/scripts/dfs_to_plan.py \
  --scan /absolute/workdir/dfs-scan.json \
  --out /absolute/workdir/figcraft-plan.json \
  --build-spec /absolute/workdir/build-spec.json \
  --layout-filter /absolute/workdir/layout-filter.json
```

Pass the same `--layout-filter` the builder gets, because the plan must describe the tree the builder creates. `--strict` exits 1 when any node is unresolved, has a hard geometry gap, or has an unsupported primitive. Use it before a build attempt.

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

`layout-filter.json` is a JSON list of Figma ref prefixes. Only matching refs keep `layout`, `gap`, padding and alignment keys. `dfs_to_plan.py` takes the same `--layout-filter` and writes the resulting split into the spec's `layout` key: `flow` nodes are positioned by their parent and lose `x`, `y`, `width` and `height`, `absolute` nodes keep the offset from their own parent box, and `flexible` nodes are the ones that still own a layout. The walk runs breadth first from the root so each level uses the answer already made for its parent. A child keeps `sizingH`, `sizingV` and `absolute` only when its parent matches, because those keys need an auto-layout parent. `build_direct.py` sorts by `dfsIndex` and emits `index` so auto-layout children keep Figma reading order. Global auto layout reflows measured nodes and is not allowed.

`build-direct-result.json` holds the Figma ref to FigCraft id map. Place assets with the bundled tool and the same filter:

```bash
python3 <skill>/scripts/asset_placer.py \
  --workdir /absolute/workdir \
  --id-map /absolute/workdir/build-direct-result.json \
  --layout-filter /absolute/workdir/layout-filter.json \
  --document /absolute/workdir/document.figcraft \
  --apply
```

SVG assets use `file.import`, then `node.reparent`; absolute coordinates are set after reparenting. Assets under an allowed prefix flow with the parent layout instead of staying absolute.

`asset_placer.py` expects plan nodes keyed by `dfsRef`. Convert the list emitted by `dfs_to_plan.py` before placing assets:

```bash
python3 <skill>/scripts/plan_to_dict.py \
  --workdir /absolute/workdir --key dfsRef
```

FigCraft treats the x/y of a reparented imported SVG as parent-relative, even when `asset_placer.py` set it with `absolute: true`. Generate the correction commands instead of writing an inline script:

```bash
python3 <skill>/scripts/asset_coordinate_fixes.py \
  --workdir /absolute/workdir
```

Review `asset-coordinate-fixes.json` before applying. An asset with `status: "downloaded"` or `"cached"` and a valid `path` is placeable. A missing local file stays a gap. Do not invent an SVG path for a raster asset.

## Verification and failures

Render comparisons, geometry gates, repair and position checks are in [`verification.md`](verification.md). Gap codes, build errors and recovery rules are in [`troubleshooting.md`](troubleshooting.md).
