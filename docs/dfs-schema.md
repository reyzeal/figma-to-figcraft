# DFS scan schema

`dfs-scan.json` is the audit and the single source of truth for emission.

## Traversal

The scanner parses the metadata XML tree and walks it in preorder depth-first order. Design context nodes are merged by canonical Figma id. Context-only layers, including virtual instance children and synthetic JSX wrappers, are inserted into the nearest known parent and still receive a DFS index. Nothing is dropped silently.

Top level:

```json
{
  "version": 1,
  "source": {"workdir": "...", "nodeId": "2973:17883"},
  "traversal": {"algorithm": "preorder DFS", "root": "2973:17883", "nodes": 301, "maxDepth": 8},
  "nodes": [],
  "summary": {
    "primitives": {
      "frame": 0, "section": 0, "slice": 0, "rectangle": 0,
      "ellipse": 0, "polygon": 0, "star": 0, "line": 0,
      "text": 0, "component": 0, "vector": 0
    },
    "unsupported": 0
  }
}
```

`summary.primitives` counts every allowed primitive. `summary.unsupported` counts nodes whose source type has no direct FigCraft counterpart.

## Node contract

Every node has these fields:

| Field | Meaning |
| --- | --- |
| `dfsIndex` | Preorder position from the target frame root. |
| `depth` | Distance from the root. |
| `id` | Canonical Figma id, with `I` stripped from virtual instance ids. |
| `rawId` | Original id from metadata or design context. |
| `parentId`, `childIds` | DFS tree links. |
| `name`, `figmaType`, `jsxTag` | Source layer name and type. |
| `primitive` | One of `frame`, `section`, `slice`, `rectangle`, `ellipse`, `polygon`, `star`, `line`, `text`, `component`, `vector`, or `null` with `unsupported-primitive`. |
| `container` | True when the node has children. Containers can also be emitted as direct primitives. |
| `hidden` | True when metadata says `hidden="true"`. Hidden nodes remain in the tree. |
| `position` | Geometry and edge offsets. |
| `alignment` | Flex/grid alignment and text alignment. |
| `rotation` | Degrees, matrix, transform string and transform origin. |
| `layout` | Display, direction, gap, padding, margin, flex, overflow and white space. |
| `appearance` | Opacity, radius, border width, blend mode, visibility and text style. |
| `fill` | Background, gradient, text color and stroke. |
| `effects` | Shadow, drop shadow, blur, backdrop blur, filters and rings. |
| `text` | Text payload. Empty unless `primitive: "text"`. |
| `vector` | Vector payload. Empty unless `primitive: "vector"`. |
| `assets` | Resolved asset constants with local path when downloaded. |
| `evidence` | Metadata attributes, context id, raw className, context index and source presence. |
| `gaps` | Explicit warnings. Never fill a gap with an invented value. |

Each normalized property is shaped as `{"value": ..., "source": "metadata"|"context", "raw": "..."}`. Array properties use a list of those entries. Metadata wins over context. A raw Tailwind token is always retained.

## Position

Expected keys: `x`, `y`, `width`, `height`, `relX`, `relY`, `absX`, `absY`, `offsetX`, `offsetY`, `siblingIndex`, `positionType`, `zIndex`, `order`, `inset`, `insetX`, `insetY`, `top`, `right`, `bottom`, `left`, `width`, `height`, `size`.

Figma metadata `x/y` are parent-relative. The scanner walks preorder and computes `offsetX/Y` as the raw metadata values, `relX/Y` as the sum of offsets from the root, and `absX/Y` as that sum anchored at the root's page coordinates. Emission uses `relX/Y`; it never subtracts the root page offset from a child. `dfs_to_plan.py` therefore writes `build-spec.json` with `coordinateSpace: "root-relative"`; `plan_spec.py` writes `coordinateSpace: "parent-relative"` when it derives a spec from a plan. Consumers must convert explicitly: `figcraft.py plan` resolves the ancestor chain before emitting canonical root-relative `canonicalGeometry` and only converts to parent-relative in the final `node.set`.

Metadata numbers come from XML attributes. Context fallbacks come from `inset-*`, `top-*`, `right-*`, `bottom-*`, `left-*`, `w-*`, `h-*`, `size-*`, `z-*`, `order-*`, and `static|relative|absolute|fixed|sticky`. When a context-only child has no metadata box, inferred geometry applies absolute `left-*`/`top-*` before the flex cursor advances; ignoring them places knobs and other absolute children at the parent origin.

## Alignment

Expected keys: `alignItems`, `justifyContent`, `alignContent`, `alignSelf`, `placeItems`, `placeContent`, `verticalAlign`, `textAlign`.

Parsed from `items-*`, `justify-*`, `content-*`, `self-*`, `place-items-*`, `place-content-*`, `align-*`, `vertical-align-*`, and `text-left|center|right|justify`. Text payloads also carry `align` and `alignV`. A text layer filling a centered parent inherits `textAlign: center` and `textAlignVertical: middle`. A text layer in a horizontal flex parent inherits vertical centering but keeps glyph alignment left unless Figma explicitly centered it.

## Rotation

Expected keys: `degrees`, `matrix`, `transform`, `origin`.

Parsed from `rotate-[12deg]`, `-rotate-[12deg]`, `rotate-45`, `[transform:rotate(12deg)]`, `[transform:matrix(...)]`, and `origin-*`.

## Layout

Expected keys: `display`, `direction`, `wrap`, `gridCols`, `gridRows`, `gap`, `gapX`, `gapY`, `padding`, `margin`, `flex`, `grow`, `shrink-0`, `overflow`, `whiteSpace`, `truncate`.

Arbitrary Tailwind values with spaces are tokenized correctly. Examples: `grid-cols-[repeat(2,minmax(0,1fr))]`, `flex-[1_0_0]`, `gap-[12px_8px]`. `gap-[12px_8px]` becomes `gapX: 12` and `gapY: 8`.

Emission maps `display: flex|inline-flex` to FigCraft `layout: horizontal`, `direction: col` to `vertical`, `gap` to `gap`, padding shorthand to `[top,right,bottom,left]`, `alignItems` to `crossAlign`, `justifyContent` to `mainAlign`, and `flex-[1...]` to `sizingH` or `sizingV: fill`. A `shrink-0` text layer uses `sizingH` and `sizingV: hug`. These keys are emitted into `build-spec.json`, but `build_direct.py` only sends them for refs matching `--layout-filter`; otherwise measured coordinates stay authoritative. Whether a node is laid out by its parent or placed by its own offset is decided once per tree in `dfs_to_plan.resolve_layout`, root first, and recorded as `placement` on every plan node.

## Appearance

Expected keys: `opacity`, `radius`, `borderWidth`, `blendMode`, `visibility`, `paint`, `fontFamily`, `fontStyle`, `fontWeight`, `fontSize`, `lineHeight`, `letterSpacing`, `italic`.

## Fill

Expected keys: `background`, `gradient`, `color`, `stroke`.

Parsed from `bg-*`, `from-*|via-*|to-*`, `text-[color:...]`, hex/rgb/hsl colors, `border-*` colors and local SVG asset fills. `unwrap()` strips Tailwind's `var(--token,fallback)` wrapper and records the fallback value. `border-[var(primary,#9333ea)]` becomes `fill.stroke`, while `border-[length:var(border,1px)]` and numeric px values become `appearance.borderWidth`; a length must never become a stroke color.

## Effects

Expected keys: `shadow`, `dropShadow`, `ring`, `blur`, `backdropBlur`, `filter`, `mix-blend-mode`, `clip-path`, `mask-image`.

Parsed from `shadow*`, `drop-shadow*`, `ring*`, `blur*`, `backdrop-blur*`, `filter*`, `brightness-*`, `contrast-*`, `saturate-*`, `grayscale`, `invert`, `sepia`, and arbitrary CSS properties in brackets.

## Allowed primitives

Direct counterparts: `FRAME` to `frame`, `SECTION` to `section`, `SLICE` to `slice`, `RECTANGLE` to `rectangle`, `ELLIPSE` to `ellipse`, `POLYGON` to `polygon`, `STAR` to `star`, `LINE` to `line`, `TEXT` to `text`, `COMPONENT` to `component`, `INSTANCE` to `component`, `VECTOR` to `vector`. An instance is created with `node.create(type="component")`; its resolved children are walked by the DFS and emitted as text or vector.

Metadata type wins. A downloaded asset always makes the node `vector`, so raster images use the same payload primitive as native vectors. Context-only wrappers fall back to their JSX tag: `img` or SVG shape tags become `vector`, text tags with literal text become `text`, and known container tags become `frame`.

Asset ownership uses the nearest wrapper with its own `size-*`, `w-*` or `h-*` class. Only the asset leaf descendants under that host are marked `merged-into-parent`; the sized wrapper stays a node. Without this rule an icon SVG can be attached to a large button or field wrapper and stretched to the wrapper's size.

Unsupported types such as `GROUP`, `COMPONENT_SET`, `BOOLEAN_OPERATION`, `TRANSFORM_GROUP`, media, FigJam and slide layers are not approximated. They keep `primitive: null`, gain `unsupported-primitive`, and stay in the DFS tree for hierarchy.

## Text and vector payloads

Text nodes carry `value`, `rawValue`, `fontFamily`, `fontStyle`, `fontWeight`, `fontSize`, `lineHeight`, `letterSpacing`, `color`, `align` and `alignV`.

Vector nodes carry `role` (`container`, `leaf`, `painted-rectangle`), `assetRefs` when an asset exists, `path` for a generated rectangle, and `paint: false` for unpainted vectors. A generated rectangle is marked `generated: true`; it is not presented as an original Figma vector path.

## Gaps

Common gap codes:

- `metadata-node-missing`: the layer came only from design context.
- `missing-position`: no x or y in metadata or context.
- `missing-width`, `missing-height`: no size in metadata or context.
- `missing-text-value`: classified as text but literal value is empty.
- `missing-asset-file`: asset URL exists but no local file was downloaded after the staged merge; a still-pending asset during the download overlap is not this gap.
- `hidden-node`: node exists but is hidden.
- `merged-into-parent`: an asset leaf whose fill and geometry are hosted by the nearest explicitly sized wrapper. The wrapper emits the vector; the leaf is not created.
- `orphan-node`: context node could not be attached to a known parent.
- `unsupported-primitive`: source type has no direct FigCraft counterpart.

Run with `--strict` to exit 1 on a hard geometry gap or an unsupported primitive.

## Geometry metadata

`scripts/geometry_analyzer.py` turns `dfs-scan.json` into `geometry-metadata.json`. Nothing here invents geometry; it normalizes what the scan already has.

Per node: `nodeId`, `nodeType`, `primitive`, `parentId`, `depth`, `dfsIndex`, `layoutMode`, `sizing`, `constraints`, `frameBox`, `geometryState` (`measured`, `missing`, `degenerate`), `layoutBox`, `isAsset`, `assets`, `fillMedia`, `isVisible`, `hidden`, `childIds`, `container`, `mergedIntoParent`, `gaps`. Documents carry a `contentBox` equal to their frame size; non-frames may add an `intrinsicBox`.

`aspectRatio` is always `width / height` as a number, or `null` when a side is unknown or zero. It is never rounded, never a string, and `0` is never used to mean "unknown".

Two boxes are kept apart, because conflating them is what hides a distortion:

- `frameBox`: the layer's layout box, the size Figma reports.
- `intrinsicBox`: the asset's own bounds, with `source` saying where it came from. `svg-painted-bounds` is the painted extent from `svg_geometry.analyze_svg` (a 24px icon whose stroke insets the paint has an 18px painted box); `intrinsic-pixels` is the raster's pixel size. `viewBox` and `viewBoxAspectRatio` are kept beside it because a viewBox with padding is a different quantity from the painted bounds.

`constraints` is `null` when the metadata has no constraint attributes. Absent evidence is not `NONE`: `get_metadata` often omits constraints for a node that has them.

Asset ownership follows the scanner: the asset hangs on the sized JSX wrapper, and the vector inside it carries no asset of its own. The metadata mirrors that, so the wrapper is the node whose `intrinsicBox` exists.

## Distortion report

`scripts/aspect_ratio_validator.py` compares the metadata with built FigCraft sizes. Size evidence priority is the FigCraft document, then `build-spec.json` (input geometry, only a fallback), then the build result ids (which prove creation, not size).

`E_r = |R_c - R_f| / R_f` per node. Roles decide whether that error is a defect at all: `image`, `vector`, `icon` and `logo` preserve their aspect; `text` is judged by typography; `rectangle`, `container`, `frame` and `unclassified` follow layout.

Statuses: `ok`, `distorted` (proportion changed), `scaled` (proportion held, size differs, so a 24px icon built at 48px is not a distortion), `cropped` (a frame ratio that differs from the intrinsic ratio, or an explicit `FILL`/`CROP` scaleMode), `free` (role not bound by the ratio), `asset-host`, `not-compared`.

`cropped` from class-derived fill evidence carries a `crop-assumed-without-node-api-evidence` warning: the role is inferred, so verify the Figma `scaleMode` before treating the crop as intended.

## Layout report

`scripts/layout_validator.py` reads `geometry-metadata.json` and a measured FigCraft tree keyed by `figmaRef`, then compares each node's position and size in two spaces. It writes `layout-report.json`.

| Field | Meaning |
| --- | --- |
| `summary.rootId` | the Figma root the root space is anchored to |
| `summary.compared` | nodes measured on both sides |
| `summary.placed` / `summary.misplaced` | under tolerance / over it |
| `summary.unmeasured` | Figma nodes with no measured layer, so unverified |
| `nodes[].spaces.root` | deltas against the root frame |
| `nodes[].spaces.parent` | deltas against the nearest measured ancestor |
| `spaces.*.offsetError` / `sizeError` | relative to the reference box, not the element |
| `nodes[].grows` | `height`/`width` for a content-driven text box |
| `nodes[].textFlow` | `figmaLines`, `craftLines`, `reflowed`, `sameContent`, `characters` |

`figma` and `figcraft` boxes are reported in the root's coordinate space. Neither side is parent-relative in the report, because the two spaces are already broken out per node.

## Repair plan

`scripts/aspect_ratio_repair.py` reads `distortion-report.json` and decides, per node, whether a corrected size may be written into the build spec. It never writes to the FigCraft document: the spec is the input, so the fix is a rebuild, not a patch.

| Evidence | Action |
| --- | --- |
| `preserveAspect` role, measured box, no hug axis | `safe` — both dimensions rewritten |
| `text` | `skip` — height follows font metrics |
| `container`, `frame`, `rectangle`, `unclassified` | `review` — forcing a ratio breaks the layout the parent designed |
| `cropped` image | `review` — the frame ratio is meant to differ from the intrinsic ratio |
| one axis `hug` in the spec | `review` — the document owns that dimension |
| no spec node, or spec changed since the report | `review` / not applied |

Corrected size keeps the anchor axis and derives the other: `H_c' = W_c / r` for a width anchor, `W_c' = H_c * r` for a height anchor. The anchor is the spec-fixed axis when only one exists; with both axes fixed, or none, it is the axis whose error from Figma is smaller. Growth on the anchor axis is capped at `--repair-headroom` (default 2%), so a repair never silently enlarges the layout to reach the ratio. `keptAxis` and `anchorReason` record the decision.

Outputs: `build-spec-repaired.json` (the corrected input; the pre-repair spec is left alone), `repair-plan.json` (`repairs`, `review` with a reason per refusal, `skipped`) and `repair-journal.json` (`before`, `after`, `keptAxis`, `confidence`, `applied`). `status` is `repair` when something is safe, `fail` when any node needs manual review, `pass` otherwise.

The corrected spec is a sibling file because `prepare` regenerates `build-spec.json` from `build-spec-original.json`; an in-place repair would not survive the next `prepare`. Apply it with `figcraft.py build --use-repair`, which raises instead of quietly building the unrepaired spec.
