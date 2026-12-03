# Work directory files

Every run works in an explicit absolute directory outside `$HOME`, for example `/tmp/figcraft-dfs-<node-id>`. The files below are generated artifacts. Read or repair them with the bundled helpers described in [`helpers-and-tests.md`](helpers-and-tests.md); do not hand-author geometry.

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
