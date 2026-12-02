#!/usr/bin/env python3
"""Download asset URLs referenced by Figma design context into <workdir>/assets."""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

ASSET_CONST_RE = re.compile(r"const\s+([A-Za-z_$][\w$]*)\s*=\s*[\"'](https://[^\"']+)[\"']")
SAFE = re.compile(r"[^A-Za-z0-9_.-]+")


def extension_of(url: str) -> str:
    path = url.split("?", 1)[0]
    suffix = Path(path).suffix.lower()
    return suffix if suffix in {".svg", ".png", ".jpg", ".jpeg", ".webp", ".gif"} else ".svg"


def fetch_asset(
    var: str,
    url: str,
    workdir: Path,
    assets_dir: Path,
    existing: dict[str, Any],
    timeout: float,
) -> tuple[str, dict[str, Any]]:
    digest = hashlib.sha256(url.encode("utf-8")).hexdigest()[:8]
    name = SAFE.sub("-", var).strip("-") + "-" + digest + extension_of(url)
    destination = assets_dir / name
    entry = dict(existing.get(var, {}))
    entry.update({"url": url, "var": var})
    if destination.is_file() and destination.stat().st_size:
        payload = destination.read_bytes()
        entry.update({"path": str(destination.relative_to(workdir)), "bytes": len(payload),
                      "sha256": hashlib.sha256(payload).hexdigest(), "status": "cached"})
        return var, entry
    request = urllib.request.Request(url, headers={"User-Agent": "curl/8.0"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = response.read()
    except Exception as error:
        entry.update({"path": None, "bytes": 0, "status": "failed", "error": str(error)})
        return var, entry
    if not payload:
        entry.update({"path": None, "bytes": 0, "status": "empty"})
        return var, entry
    destination.write_bytes(payload)
    entry.update({"path": str(destination.relative_to(workdir)), "bytes": len(payload),
                  "sha256": hashlib.sha256(payload).hexdigest(), "status": "downloaded"})
    return var, entry


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workdir", required=True)
    parser.add_argument("--context", help="default <workdir>/raw/design-context.txt")
    parser.add_argument("--map", help="default <workdir>/asset-map.json")
    parser.add_argument("--timeout", type=float, default=60.0)
    parser.add_argument("--workers", type=int, default=4)
    args = parser.parse_args(argv)

    workdir = Path(args.workdir).resolve()
    context_path = Path(args.context).resolve() if args.context else workdir / "raw" / "design-context.txt"
    map_path = Path(args.map).resolve() if args.map else workdir / "asset-map.json"
    if not context_path.is_file():
        raise SystemExit(f"missing {context_path}; run acquire.py first")

    existing: dict[str, Any] = {}
    if map_path.is_file():
        loaded = json.loads(map_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict) and isinstance(loaded.get("assets"), dict):
            existing = loaded["assets"]
        elif isinstance(loaded, dict):
            existing = loaded
    assets_dir = workdir / "assets"
    assets_dir.mkdir(parents=True, exist_ok=True)
    report: dict[str, Any] = {}

    pairs = ASSET_CONST_RE.findall(context_path.read_text(encoding="utf-8"))
    ordered_pairs: list[tuple[str, str]] = []
    seen_urls: set[str] = set()
    for var, url in pairs:
        if url in seen_urls:
            continue
        seen_urls.add(url)
        ordered_pairs.append((var, url))

    def fetch(pair: tuple[str, str]) -> tuple[str, dict[str, Any]]:
        return fetch_asset(pair[0], pair[1], workdir, assets_dir, existing, args.timeout)

    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        for var, entry in pool.map(fetch, ordered_pairs):
            report[var] = entry

    for var, entry in existing.items():
        if var not in report:
            report[var] = entry
    map_path.parent.mkdir(parents=True, exist_ok=True)
    map_path.write_text(json.dumps({"assets": report}, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    summary = {
        "assets": len(report),
        "downloaded": sum(1 for item in report.values() if item.get("status") == "downloaded"),
        "cached": sum(1 for item in report.values() if item.get("status") == "cached"),
        "failed": sum(1 for item in report.values() if item.get("status") == "failed"),
        "map": str(map_path),
    }
    print(json.dumps(summary, indent=2))
    return 1 if summary["failed"] else 0


if __name__ == "__main__":
    sys.exit(main())
