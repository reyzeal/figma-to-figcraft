# Figma acquisition

The acquisition flow was adopted from the archived `figma-to-figcraft-port` skill. Its scripts are bundled directly under `<skill>/scripts/`, so this skill is standalone. Do not replace it with a screenshot-only workflow.

## Inputs

From the Figma URL:

- `fileKey`: the segment after `figma.com/design/`.
- `nodeId`: the `node-id` query value, either `2973-17883` or `2973:17883`.

Require an explicit absolute work directory outside `$HOME`, for example `/tmp/figcraft-dfs-2973-17883`.

## Command

```bash
python3 <skill>/scripts/acquire.py \
  --workdir /tmp/figcraft-dfs-2973-17883 \
  --file-key <fileKey> \
  --node-id <nodeId>
```

`acquire.py` creates one Figma session, then runs these bundled scripts:

1. `<skill>/scripts/port_files.py init --force` creates `assets/`, `fonts/`, `tmp/`, `raw/`, and placeholder JSON files. It refuses `$HOME`.
2. The session is created once with `create_session({fileKey, description})`. When `--session-id` is supplied, the existing id is written to `raw/session.txt` and no extra `create_session` call is made.
3. `<skill>/scripts/prebuild.py fetch` and `<skill>/scripts/figma_page_lookup.py` then run concurrently with that session:
   - `fetch` calls `get_metadata`, `get_design_context` and `get_screenshot`, downloads the short-lived `image_url` to `reference.png`, and writes `raw/fetch.json`.
   - `lookup` reads top-level metadata, finds pages with the regex `^-\s+(\d+[:-]\d+):\s+(.*)$`, searches uncached pages with `ThreadPoolExecutor(max_workers=<lookup-workers>)`, cancels remaining page requests after the first match, caches page XML to `pages/<page-id>.txt`, and writes `figma-page-lookup.json` with `searchedPages` in file order.

`--lookup-workers` defaults to 8. A higher value can hit the Figma seat's MCP tool-call limit.

`clientLanguages` and `clientFrameworks` are strings, not arrays. Arrays produce `data/clientLanguages must be string` and `data/clientFrameworks must be string`.

The bundled `figma_direct.py` handles MCP OAuth and SSE parsing. Its SSE parser joins continuation lines of a `data:` event with `''`; joining only `data:` lines breaks JSON strings across lines. `post()` retries malformed JSON and transient request failures three times with exponential backoff before raising.

## Reuse

If the page is known:

```bash
--page-id 2918:4490
```

If a session is still live:

```bash
--session-id <uuid>
```

A successful page report is cached at `$FIGCRAFT_ACQUIRE_CACHE` (default `/tmp/figcraft-acquire-cache`) for `--page-cache-ttl` seconds (default 86400). A repeat run of the same file/node skips the lookup and records `pageCacheHit: true`. Use `--refresh-page-cache` or an explicit `--page-id` to bypass the cache. Too many parallel Figma calls can hit the seat's MCP tool-call limit.

The session file is `raw/session.txt`. The node id is canonicalized from `2973-17883` to `2973:17883`.

## Assets

```bash
python3 <skill>/scripts/download_assets.py \
  --workdir /tmp/figcraft-dfs-2973-17883 \
  --workers 4
```

This reads every `const imgX = "https://www.figma.com/api/mcp/asset/..."` from `raw/design-context.txt`, downloads assets concurrently while keeping `asset-map.json` in context order, and writes `asset-map.json`:

```json
{
  "assets": {
    "imgChevronsUpDown": {
      "var": "imgChevronsUpDown",
      "url": "https://www.figma.com/api/mcp/asset/...svg",
      "path": "assets/imgChevronsUpDown-d74c0ae7.svg",
      "bytes": 1234,
      "sha256": "...",
      "status": "downloaded"
    }
  }
}
```

In the one-shot flow, pending URLs are seeded into `asset-map.json` and `asset-map.download.json` before the download finishes. `download_assets.py --map asset-map.download.json` updates only the staging map while scan and plan annotate `nodeRef` in the main map; the staged results are then merged without losing those refs. A failed download stays in the map with `status: "failed"` and `path: null`. An unreferenced failure is a warning; a failed asset referenced by an emitted node is fatal. A URL with no local file after the staged merge is recorded as `missing-asset-file`; a still-pending record during the overlap is not that gap.

## Source shapes

`raw/metadata.txt` contains a selected-node XML tree after `Currently selected nodes:`. Nodes have `id`, `name`, `x`, `y`, `width`, `height`, and optional `hidden="true"`. Root y offsets can be nonzero, so the scan keeps both absolute and root-relative coordinates.

`raw/design-context.txt` contains React/Tailwind JSX. Constants define asset URLs. Rendered tags carry `data-node-id`, `data-name`, `className`, `src={imgX}`, and literal text. Instance sublayers use virtual ids such as `I2981:53601;3340:2356`; the scan canonicalizes them to `2981:53601;3340:2356` and keeps the original in `rawId`.
