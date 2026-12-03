---
name: figma-to-figcraft
description: "Port a Figma frame into FigCraft with one compact scripted run: acquire with concurrent asset download, DFS scan, precompute all x/y JSON, build, place assets, export and verify. Use for Figma-to-FigCraft ports that need a complete DFS node audit and only directly mappable FigCraft primitives."
allowed-tools: Read Write Edit Glob Grep Bash
---

# Figma to FigCraft, DFS scan

This skill bundles Figma acquisition under `scripts/` and replaces hand-authored layer mapping with a deterministic depth-first scan. It is standalone; the old `figma-to-figcraft-port` skill is archived and is not a runtime dependency. Allowed primitives are `frame`, `section`, `slice`, `rectangle`, `ellipse`, `polygon`, `star`, `line`, `text`, `component` and `vector` for native vectors and raster assets. Unsupported Figma types stay in the audit with an `unsupported-primitive` gap instead of becoming approximate layers.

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
14. Execute multiple asset placements in one FigCraft `batch` call, not one round trip per asset. Use `$ref` aliases for created ids, verify imported targets in a second batch, delete placeholders in a third, and keep per-asset rollback with `onError: "continue"`.
15. A text layer that needs fallback-face width is widened on the layer itself. Never widen its ancestors to make room: that moves measured siblings. Let an ancestor that would crop the label set `clip: false`. Inline spans keep their own colors and weights as `text.style` ranges applied after build.
16. Before any FigCraft mutation, use FigCraft MCP to inspect the file, page and layer state. The target file and page must be certain. Ask the user when either is not explicit or cannot be confirmed. Choose `--figcraft-page-id`, `--offset-x` / `--offset-y` and frame reuse or `--fresh-frame` so the result does not cover an existing frame.
17. Aim the ported frame at the centre of the view the user currently has open, not at a hard-coded page origin. Use `figcraft_inspect_ui()` for the active canvas rect and zoom, and `figcraft_inspect_document()` for the `absoluteBounds` of top-level layers. Choose `--offset-x` / `--offset-y` so the frame centre lands there when that spot is free. If the centre is occupied, shift the frame by the smallest margin that clears the nearest blocking layer and keep it inside the visible canvas. Never cover an existing layer to preserve centring. Ask the user when the intended view is uncertain.

## Workflow

Normal ports use one command. Do not manually chain the individual steps in `docs/manual-flow.md`.

```bash
python3 <skill>/scripts/figcraft.py run \
  --workdir /absolute/workdir \
  --file-key <fileKey> \
  --node-id <nodeId> \
  --figcraft-page-id <figcraftPageId> \
  --offset-x <dx>
```

| Flag | Meaning |
| --- | --- |
| `--figcraft-page-id` | Target page id. Defaults to the current page from `inspect_document`. |
| `--offset-x`, `--offset-y` | Page position of the ported frame. Default: `0`. A rerun rebuilds the previous frame at this position instead of appending another one. |
| `--fresh-frame` | Build a genuinely new frame instead of rebuilding the previous run's frame. |
| `--layout-refs` | Comma-separated Figma ref prefixes allowed to keep auto layout. Default: empty (`[]`). |
| `--page-id` | Skip the Figma page search when the owning page is known. |
| `--session-id` | Reuse a live Figma session. Acquisition retries once with a fresh session if it fails. |
| `--lookup-workers` | Parallel Figma page lookups. Default: `8`. Too many can hit the seat's MCP tool-call limit. |
| `--refresh-page-cache` | Ignore the cached page lookup report. |
| `--description` | Scan description. Default: `DFS scan for FigCraft port`. |
| `--density`, `--target-width` | Acquisition density and reference width. Defaults: `0.8` and `1280`. |

Before the run, use FigCraft MCP to inspect the current file, page and existing top-level layers. Confirm the target file and page, and ask the user if either is uncertain. Select the page explicitly and choose a position or frame reuse that leaves existing frames uncovered. Prefer the centre of the open viewport as the placement target, then shift the frame just enough to clear the nearest existing layer instead of covering it. A rerun rebuilds the previous frame by design; `--fresh-frame` is only for a genuinely new frame.

What the command does:

- Writes `layout-filter.json` before the scan and plan, clears stale sources, then acquires Figma metadata, design context and screenshot. A failed acquisition is retried once without the supplied `--session-id`.
- Once `raw/metadata.txt` and `raw/design-context.txt` are stable, it seeds pending asset URLs into `asset-map.json` and a staging map, starts `download_assets.py` and runs `dfs_scan.py` / `dfs_to_plan.py` while the download continues. The plan annotates `nodeRef`/`nodeRefs`/`nodeIndices`, then the staged results merge into `asset-map.json`.
- Before touching FigCraft, it writes `build-spec-original.json`, `layout-offset.json`, an initial `build-spec.json` and `figcraft-plan.json`. It then builds or rebuilds the frame, applies inline text-run styles, rewrites `build-spec.json` with the parent-relative child coordinates actually used, and only then writes `asset-placement-ready.json` and `asset-execution-plan.json`.
- Executes placement as dry run then apply, exports the result, runs measured render comparison and the shape and position geometry gate. A non-passing geometry result fails the run. `port-run.json` carries every step, warning, timing, reused root id and comparison number.

A failed asset that no emitted node references is a warning. A failed asset that **is** referenced is fatal. If the one-shot run reports `status: fail`, repair the helper or its test and rerun the single command. Do not hand-edit generated JSON, write inline placement code or patch the document manually.
