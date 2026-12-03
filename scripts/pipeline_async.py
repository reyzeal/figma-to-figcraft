#!/usr/bin/env python3
"""Helpers for overlapping asset downloads with scan and plan work."""
from __future__ import annotations

import copy
import time
from pathlib import Path
from typing import Any, Callable, Iterable

from download_assets import ASSET_CONST_RE

STAGING_MAP = "asset-map.download.json"


def pending_asset_map(context_source: str) -> dict[str, dict[str, Any]]:
    """Seed URL records before the downloader has written any file."""
    assets: dict[str, dict[str, Any]] = {}
    seen: set[str] = set()
    for var, url in ASSET_CONST_RE.findall(context_source):
        if url in seen:
            continue
        seen.add(url)
        assets[var] = {"url": url, "path": None, "status": "pending"}
    return assets


def merge_asset_maps(base: dict[str, Any], downloaded: dict[str, Any] | None) -> dict[str, Any]:
    """Overlay download results while keeping the refs plan annotation added."""
    merged = copy.deepcopy(base)
    nested = base.get("assets")
    assets = nested if isinstance(nested, dict) else base
    result: dict[str, Any] = {}
    downloaded_assets: dict[str, Any] = {}
    if isinstance(downloaded, dict):
        nested = downloaded.get("assets")
        downloaded_assets = nested if isinstance(nested, dict) else downloaded
    for var, entry in assets.items():
        record = copy.deepcopy(entry) if isinstance(entry, dict) else {"path": entry}
        update = downloaded_assets.get(var)
        if isinstance(update, dict):
            record.update(copy.deepcopy(update))
        elif record.get("status") == "pending":
            record["status"] = "failed"
            record["error"] = "download map has no record for this asset"
        result[var] = record
    for var, entry in downloaded_assets.items():
        if var not in result:
            result[var] = copy.deepcopy(entry)
    merged["assets"] = result
    return merged


def clear_sources(workdir: Path) -> None:
    """Drop outputs from a previous attempt so readiness means this attempt."""
    for name in ("raw/metadata.txt", "raw/design-context.txt",
                 "raw/fetch.json", "reference.png"):
        (workdir / name).unlink(missing_ok=True)


def wait_for_sources(paths: Iterable[Path], *, done: Callable[[], bool] | None = None,
                     timeout: float = 300.0, interval: float = 0.2) -> None:
    """Return when all sources exist, are non-empty, and stopped changing."""
    wanted = [Path(path) for path in paths]
    deadline = time.monotonic() + timeout
    previous: dict[Path, int] = {}
    while time.monotonic() < deadline:
        current = {path: path.stat().st_size for path in wanted if path.is_file()}
        if len(current) == len(wanted) and all(current.values()) and current == previous:
            return
        if done is not None and done():
            missing = ", ".join(str(path) for path in wanted
                                if not current.get(path))
            raise RuntimeError(f"acquisition finished before sources were ready: {missing}")
        previous = current
        time.sleep(interval)
    raise TimeoutError(f"timed out waiting for sources: {', '.join(str(p) for p in wanted)}")
