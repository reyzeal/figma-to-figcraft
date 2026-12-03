# Failure rules

Read the report artifact named in each rule. Fix the helper, its input rule or its test, then rerun `figcraft.py run`. Do not patch generated JSON or the FigCraft document by hand.

## One-shot run

- `status: fail` means the flow is flawed, not that the work dir needs manual repair. Fix the helper or its test and rerun `figcraft.py run`.
- A one-shot run also fails when `geometry-validation.json` is not `pass`, even if the render comparison looks acceptable. Read its shape verdict, `distortion-report.json` and `layout-report.json` before rebuilding. See [`verification.md`](verification.md).
- A stale Figma session producing malformed SSE is retried once with a fresh session by the one-shot command. Do not reuse the stale `--session-id`.
- `unreferenced-assets-failed` is a warning when the failed asset is not attached to any emitted node. `referenced assets failed to download` is fatal.
- `data/clientLanguages must be string` means the Figma context call used arrays. The acquisition wrapper uses comma-separated strings.
- An unterminated JSON string from Figma MCP can be a truncated SSE event. The bundled `figma_direct.py` joins continuation lines with `''` and retries malformed or failed responses three times with backoff. If it still fails, rerun the fetch before changing the parser.

## Scan and emission

- `missing-position`, `missing-width`, `missing-height`: report the Figma layer id and leave it unresolved.
- `metadata-node-missing`: the layer came only from design context. It stays in the scan but contributes no geometry unless a class supplies one.
- `missing-geometry` must never become `(0,0)` in the build. Defer the node to `unresolved`.
- `merged-into-parent`: an asset leaf whose fill and geometry are hosted by the nearest explicitly sized wrapper. The wrapper emits the vector; the leaf is not created.
- `missing-asset-file`: the URL exists but no local file was downloaded after the staged merge. Do not substitute a generated icon. A missing asset URL means the download step was skipped or the context used a data URI, so record it in `gaps`.
- `hidden-node`: keep the node for audit; emit it with `visible: false`.
- `orphan-node`: the context node could not be attached to the metadata tree. Inspect the design context before emitting it.
- `unsupported-primitive` means the source node has no direct FigCraft counterpart. Keep it in `containers` and in the audit, report it as a gap, and do not substitute a frame.
- A virtual id such as `I2981:53601;3340:2356` is canonicalized to `2981:53601;3340:2356` in the scan and plan. The raw id stays in `rawId`.
- `Fill needs an auto layout parent` means `sizingH`, `sizingV` or `absolute` reached a child of a static parent. Strip those keys or add the parent to the layout filter.
- Global auto layout reflows measured nodes and is not allowed. Keep static coordinates unless the node's ref is in `layout-filter.json`.

## Asset execution

- `figcraft.py assets` exits 0 for `pass`, 2 for `partial` (at least one asset committed, another failed) and 1 for `fail`. Read `asset-execution-result.json` for the per-asset errors; the final report is written even when a session-level exception occurs.
- Placeholder `edit.delete` runs only after `verify_replacement` confirms the imported root and child. If verification fails, the asset is rolled back (import root deleted) and the placeholder stays.
- An asset journaled as `running` is an interrupted transaction. The next non-dry `assets` run compensates it before executing the new plan. `rollback_incomplete` means an operation had no automatic undo; do not treat it as a clean rollback.
- `unsupported image: unrecognized image format` means `image.place` was used for an SVG. Use `file.import` plus `node.reparent` and set absolute coordinates after reparenting.
- `icon art clipped at its own corner`: the imported frame clips the art with its own bounds, which are the SVG's populated bounds and can start at -0.5 (Figma exports stroke icons with a half-pixel bleed). The placers set `clip: false` on the imported wrapper unless the source is a rounded avatar wrapper. Anything drawn as a crop needs the source's own `clipPath` to decide it.
