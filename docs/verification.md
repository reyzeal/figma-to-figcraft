# Verification, geometry and repair

Verification compares the FigCraft result with the Figma reference at the same target width. It reports measured numbers in `<workdir>/verify.json` for a manual run and `<workdir>/verify-wiring.json` for the one-shot run. Adjectives are not evidence.

## Render comparison

Render the FigCraft result and the Figma reference at the same target width from `raw/fetch.json`. `fetch` asks Figma for `maxDimension` = `--target-width`, so `reference.png` is 1:1 with the export. A reference captured without it is capped at 1024 px on the long edge, and every downstream number then compares two scales. Verify the two sizes match (`pixel_probe.py` reports them) before trusting a score.

Record:

- root `figcraft_compare_design` score and mismatched node ids.
- `figcraft_compare_design_mask` score for each fixed ancestor.
- tool names actually used. `figcraft-cli mcp` uses unprefixed `design_context`/`export`; the gateway uses `figcraft_design_context`/`figcraft_export`.

Use `figcraft_compare_design` first, then mask comparisons for the highest-scoring mismatched ancestors. Correct the scan or emission, not the screenshot. Re-run the scanner after any source correction. Stop after three failed correction iterations on the same issue and report it.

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

`workdir_report.py --ids` maps FigCraft ids back to Figma refs using `build-direct-result.json`. `text_literal_check.py --strict` exits 1 when a parser wrapper survives into emitted text. `pixel_probe.py` takes root coordinates from `build-spec.json`. Its actions are `sample`, `histogram`, `bbox`, `rows` and `grid`. Its predicates are `dark`, `nonwhite`, `gray`, `purple`, `orange` and `colored`. Record the numbers, do not describe differences with adjectives alone.

## Geometry gate

`geometry` measures the built layers and compares every node against `geometry-metadata.json`, using the IR described in [`dfs-schema.md`](dfs-schema.md). Read `distortion-report.json` before calling a build correct. `distorted` means an element that must keep its proportion changed shape; `scaled` means the proportion held and only the size differs; `free` means the role follows layout, so the ratio is not a constraint. `--strict` exits 1 when a preserved-aspect node is distorted, and a non-passing geometry result fails the one-shot run.

Evidence is reported, not implied. `geometry-validation.json` carries `evidence.source`:

- `figcraft-document`: the document answered and `evidence.layersMappedToFigma` layers were matched to a Figma ref. This is the only result that says anything about the render.
- `build-spec`: only reached with an explicit `--no-document`. It compares input geometry with itself and proves arithmetic, not rendering.

When a document is requested (`--root-id` or `--ids`) but no layer carries a `figmaRef`, the command exits 1 with `no-layer-mapped-to-a-figma-ref` instead of falling back to the spec.

FigCraft has no API that stores a layer's originating Figma node, so no document ever carries `figmaRef` on its own. Pass the mapping explicitly:

```bash
python3 <skill>/scripts/figcraft.py geometry --workdir /tmp/port \
  --fixture build-direct-result.json
```

`--fixture` accepts `build-direct-result.json` (its `ids` object is already `figmaRef -> layerId`), a flat `{"1:2": 14030}` map, or `{"nodes": {...}}`. Each mapped layer is then measured by id, and the run reports `fixture-measured: 194 of 217` so a partial map is visible rather than assumed complete.

## Repair

Repair is opt-in and never touches the FigCraft document. It writes `build-spec-repaired.json`, a sibling of the spec it came from, then the normal build applies it:

```bash
python3 <skill>/scripts/figcraft.py geometry --workdir /absolute/workdir --repair-dry-run
python3 <skill>/scripts/figcraft.py geometry --workdir /absolute/workdir --repair
python3 <skill>/scripts/figcraft.py build --workdir /absolute/workdir \
  --root-id <parentId> --use-repair
python3 <skill>/scripts/figcraft.py geometry --workdir /absolute/workdir \
  --root-id <newFrameId> --refresh --strict
```

The repaired spec is deliberately separate: `prepare` regenerates `build-spec.json` from `build-spec-original.json`, so an in-place repair would be erased by the next `prepare`. `--use-repair` fails loudly when no repaired spec exists instead of silently building the unrepaired one.

Only roles with a deterministic geometry rule are corrected: `image`, `vector`, `icon`, `logo` whose policy sets `preserveAspect`. Text is never resized by ratio, containers and frames follow layout, and a `cropped` image keeps its crop. A node whose spec hugs one axis is `unsafe`, because the document owns that dimension. Everything else lands in `repair-plan.json` under `review` with the reason it was refused; show that list, do not overrule it by hand.

`repair-plan.json` is the plan, `repair-journal.json` records what changed (`before`, `after`, `keptAxis`, `confidence`), and `build-spec-repaired.json` is the corrected input. A repair is a hypothesis: a spec that changed since the report is rejected as `spec-changed-since-report`, and nothing counts as fixed until the rebuilt geometry validates. If `--strict` still fails, fix the helper that emits the wrong size rather than patching the result.

## Position, not just shape

Aspect ratio answers whether it is the right shape. It cannot answer whether it is in the right place: a sidebar 48px wide in Figma and 320px wide in the build keeps every internal proportion and is still wrong. `layout_validator.py` covers that half, on the same measured tree, so it costs no extra document reads.

Two coordinate spaces, because they fail differently:

| space | reference | catches |
| --- | --- | --- |
| `root` | the Figma root frame | a panel framed against the artboard instead of its own parent |
| `parent` | the node's nearest measured ancestor | a band that starts 114px too low inside a correct shell |

Both sides are moved into the same space before they are subtracted: a build that sits elsewhere on the page is not a layout error, so the two roots are aligned first and only the remaining delta is scored. Offsets are divided by the reference box, never by the element, so 2px is 2px whether the element is 8px or 800px wide.

Thresholds (`POSITION_SEVERITY`, applied to both offset and size): `high` at 5%, `medium` at 2%, `low` at 1%, and `none` below that or within `SUBPIXEL_PX` (1px) on a size.

Two exceptions keep the report honest rather than quiet:

- Sub-pixel text. A measured text width carries a fraction of a pixel of rasterisation, so 1px on a 40px word is not reported.
- Text flow. A text box is as big as its glyphs. Line count and characters are both read; when both match, a size difference is how the renderer reports the box and is not scored. A rewrap is scored.

`geometry` runs it automatically and writes `layout-report.json`. The command's `status` is `pass` only when the shape pass and the position pass both pass. `--no-layout` skips it, `--layout-out` moves the report.

A measured parent that says only where it sits still owns a content box, so its `relX`/`relY` is the origin for the context-only children inside it. Summing such a chain across several context-only levels is `child_offset()` in `dfs_scan.py`. Dropping the measured term collapses a 32px avatar to `(0,0)`; adding it twice doubles the offset.
