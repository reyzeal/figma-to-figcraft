#!/usr/bin/env python3
"""Workdir-scoped mapping, asset download and recheck helpers for FigCraft ports.

Nothing here writes to the home directory. Every file is created under an
explicit --workdir (or FIGPORT_WORKDIR), and every transient file is created
inside <workdir>/tmp via tempfile.

Workflow:

    port_files.py --workdir work init --file-key KEY --node-id 4978:15979
    # fill work/figma-map.json from figma_get_metadata + figma_get_design_context
    port_files.py --workdir work download
    # fill work/figcraft-plan.json from the Figma map before building
    port_files.py --workdir work recheck
    port_files.py --workdir work cleanup
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import tempfile
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from text_fit import check as text_fit_check

VERSION = 1


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def home() -> Path:
    return Path.home().resolve()


def workdir_from_args(args: argparse.Namespace) -> Path:
    value = getattr(args, "workdir", None) or os.environ.get("FIGPORT_WORKDIR")
    if not value:
        raise SystemExit("pass --workdir DIR or set FIGPORT_WORKDIR; no home-directory default")
    path = Path(value).expanduser().resolve()
    if path == home():
        raise SystemExit("refuse to use the home directory as a port workdir")
    return path


def read_json(path: Path) -> dict:
    with path.open(encoding="utf-8") as handle:
        return json.load(handle)


def write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2, ensure_ascii=False, sort_keys=True)
            handle.write("\n")
        os.replace(temp_name, path)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def rel(path: Path, root: Path) -> str:
    return str(path.resolve().relative_to(root.resolve()))


def cmd_init(args: argparse.Namespace) -> int:
    root = workdir_from_args(args)
    for child in ("assets", "fonts", "tmp"):
        (root / child).mkdir(parents=True, exist_ok=True)

    figma_map_path = root / "figma-map.json"
    plan_path = root / "figcraft-plan.json"
    asset_map_path = root / "asset-map.json"
    if any(path.exists() for path in (figma_map_path, plan_path, asset_map_path)) and not args.force:
        raise SystemExit("mapping files already exist; pass --force to replace them")

    temp_root = Path(args.temp_root).expanduser().resolve() if args.temp_root else root / "tmp"
    temp_root.mkdir(parents=True, exist_ok=True)
    temp_dir = Path(tempfile.mkdtemp(prefix="figport-", dir=temp_root)).resolve()

    figma_map = {
        "version": VERSION,
        "createdAt": now(),
        "source": {
            "fileKey": args.file_key,
            "nodeId": args.node_id,
            "sessionId": args.session_id,
        },
        "files": {
            "reference": "reference.png",
            "assetMap": "asset-map.json",
            "figcraftPlan": "figcraft-plan.json",
            "tempDir": rel(temp_dir, root),
        },
        "nodes": {},
        "assets": {},
        "properties": {},
    }
    plan = {
        "version": VERSION,
        "createdAt": now(),
        "figmaMap": "figma-map.json",
        "target": {"pageId": args.page_id, "rootId": args.root_id},
        "nodes": {},
        "assets": {},
        "properties": {},
        "checks": {"lastCompare": None},
    }
    asset_map = {
        "version": VERSION,
        "createdAt": now(),
        "figmaMap": "figma-map.json",
        "assets": {},
    }
    write_json(figma_map_path, figma_map)
    write_json(plan_path, plan)
    write_json(asset_map_path, asset_map)
    print(json.dumps({
        "workdir": str(root),
        "tempDir": str(temp_dir),
        "figmaMap": str(figma_map_path),
        "figcraftPlan": str(plan_path),
        "assetMap": str(asset_map_path),
    }, indent=2))
    return 0


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def fetch_one(url: str, destination: Path, temp_dir: Path, root: Path, expected: dict,
              retries: int, timeout: float) -> dict:
    expected_hash = expected.get("sha256")
    min_bytes = int(expected.get("minBytes") or 1)
    if destination.is_file() and destination.stat().st_size >= min_bytes:
        if not expected_hash or sha256_file(destination) == expected_hash:
            return {"status": "cached", "path": rel(destination, root)}

    parsed = urllib.parse.urlparse(url)
    last_error = None
    for attempt in range(1, retries + 1):
        fd, temp_name = tempfile.mkstemp(prefix="asset-", dir=temp_dir)
        try:
            if parsed.scheme in ("", "file"):
                source = Path(urllib.parse.unquote(parsed.path))
                with source.open("rb") as src, os.fdopen(fd, "wb") as dst:
                    shutil.copyfileobj(src, dst)
                content_type = expected.get("mediaType")
            else:
                request = urllib.request.Request(
                    url, headers={"User-Agent": "figcraft-port-asset-downloader/1"}
                )
                with urllib.request.urlopen(request, timeout=timeout) as response:
                    content_type = response.headers.get("Content-Type")
                    with os.fdopen(fd, "wb") as dst:
                        shutil.copyfileobj(response, dst)
            temp_path = Path(temp_name)
            size = temp_path.stat().st_size
            if size < min_bytes:
                raise ValueError(f"asset too small: {size} < {min_bytes}")
            if expected_hash and sha256_file(temp_path) != expected_hash:
                raise ValueError("sha256 mismatch")
            if content_type and content_type.lower().startswith("text/html"):
                raise ValueError("received HTML instead of an asset")
            destination.parent.mkdir(parents=True, exist_ok=True)
            os.replace(temp_path, destination)
            return {
                "status": "downloaded",
                "path": rel(destination, root),
                "bytes": size,
                "sha256": sha256_file(destination),
                "mediaType": content_type,
                "attempts": attempt,
            }
        except Exception as exc:  # network, TLS, tray and validation errors
            last_error = f"{type(exc).__name__}: {exc}"
            if os.path.exists(temp_name):
                os.unlink(temp_name)
            if attempt < retries:
                time.sleep(min(2 ** (attempt - 1), 8))
    return {"status": "failed", "error": last_error}


def cmd_download(args: argparse.Namespace) -> int:
    root = workdir_from_args(args)
    figma_map_path = root / args.map
    mapping = read_json(figma_map_path)
    temp_dir = root / mapping.get("files", {}).get("tempDir", "tmp")
    temp_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = root / args.manifest
    manifest = read_json(manifest_path) if manifest_path.is_file() else {
        "version": VERSION, "createdAt": now(), "figmaMap": args.map, "assets": {}
    }

    results = {}
    failures = []
    manifest["assets"] = {}
    for key, entry in mapping.get("assets", {}).items():
        url = entry.get("url")
        if not url:
            failures.append(key)
            results[key] = {"status": "failed", "error": "no url in figma-map.json"}
            continue
        filename = entry.get("filename") or Path(urllib.parse.urlparse(url).path).name or key
        destination = root / "assets" / filename
        record = fetch_one(
            url, destination, temp_dir, root, entry, args.retries, args.timeout
        )
        record.update({
            "url": url,
            "nodeRef": entry.get("nodeRef"),
            "filename": filename,
        })
        results[key] = record
        manifest["assets"][key] = record
        if record["status"] == "failed":
            failures.append(key)

    manifest["updatedAt"] = now()
    write_json(manifest_path, manifest)
    print(json.dumps({"results": results, "failures": failures}, indent=2))
    return 1 if failures else 0


def flatten(data: dict, prefix: str = "") -> dict:
    out = {}
    for key, value in data.items():
        name = f"{prefix}.{key}" if prefix else str(key)
        if isinstance(value, dict):
            out.update(flatten(value, name))
        else:
            out[name] = value
    return out


def context_nodes(context: dict) -> dict:
    nodes = context.get("nodes", context)
    if isinstance(nodes, list):
        return {str(node.get("id")): node for node in nodes}
    return {str(key): value for key, value in nodes.items()}


def cmd_recheck(args: argparse.Namespace) -> int:
    root = workdir_from_args(args)
    mapping = read_json(root / args.figma_map)
    plan = read_json(root / args.plan)
    tolerance = args.tolerance

    geometry_diffs = []
    property_diffs = []
    asset_diffs = []
    missing_refs = []

    source_nodes = mapping.get("nodes", {})
    plan_nodes = plan.get("nodes", {})
    for key, target in plan_nodes.items():
        ref = target.get("figmaRef")
        if not ref or ref not in source_nodes:
            if ref:
                missing_refs.append({"key": key, "figmaRef": ref})
            continue
        source = source_nodes[ref]
        expected_geometry = source.get("geometry") or {
            field: source[field]
            for field in ("x", "y", "width", "height") if field in source
        }
        actual_geometry = target.get("geometry") or {}
        for field in ("x", "y", "width", "height"):
            if field not in expected_geometry or field not in actual_geometry:
                continue
            delta = float(actual_geometry[field]) - float(expected_geometry[field])
            if abs(delta) > tolerance:
                geometry_diffs.append({
                    "key": key, "figmaRef": ref, "field": field,
                    "expected": expected_geometry[field],
                    "actual": actual_geometry[field], "delta": delta,
                })
        expected_props = flatten(source.get("properties", {}))
        actual_props = flatten(target.get("properties", {}))
        for field, expected in expected_props.items():
            if field not in actual_props:
                continue
            actual = actual_props[field]
            if actual != expected:
                property_diffs.append({
                    "key": key, "figmaRef": ref, "field": field,
                    "expected": expected, "actual": actual,
                })

    manifest_path = root / args.asset_map
    manifest = read_json(manifest_path).get("assets", {}) if manifest_path.is_file() else {}
    for key, target in plan.get("assets", {}).items():
        ref = target.get("figmaRef") or key
        if ref not in mapping.get("assets", {}):
            missing_refs.append({"key": key, "figmaRef": ref, "kind": "asset"})
            continue
        record = manifest.get(ref, {})
        path_value = record.get("path") or target.get("path")
        local = (root / path_value) if path_value and not Path(path_value).is_absolute() else Path(path_value) if path_value else None
        if not local or not local.is_file():
            asset_diffs.append({"key": key, "figmaRef": ref, "error": "asset file missing", "path": path_value})

    context_diffs = []
    if args.context:
        context = context_nodes(read_json(root / args.context))
        for key, target in plan_nodes.items():
            ident = str(target.get("figcraftId") or target.get("id") or "")
            node = context.get(ident)
            if not node:
                continue
            explicit = node.get("explicit", node)
            for field in ("x", "y", "width", "height"):
                if field not in target.get("geometry", {}) or field not in explicit:
                    continue
                delta = float(explicit[field]) - float(target["geometry"][field])
                if abs(delta) > tolerance:
                    context_diffs.append({
                        "key": key, "figcraftId": target.get("figcraftId"),
                        "field": field, "planned": target["geometry"][field],
                        "actual": explicit[field], "delta": delta,
                    })

    text_fit_report = text_fit_check(
        mapping, plan, root, min_slack=args.min_text_slack
    )
    report = {
        "at": now(),
        "figmaMap": args.figma_map,
        "plan": args.plan,
        "checkedNodes": len(plan_nodes),
        "missingRefs": missing_refs,
        "geometryDiffs": geometry_diffs,
        "propertyDiffs": property_diffs,
        "assetDiffs": asset_diffs,
        "contextDiffs": context_diffs,
        "textFit": text_fit_report,
        "ok": not (missing_refs or geometry_diffs or property_diffs or asset_diffs or context_diffs)
        and text_fit_report["status"] == "pass",
    }
    output = root / args.output if args.output else None
    if output:
        write_json(output, report)
    print(json.dumps(report, indent=2))
    return 0 if report["ok"] or args.allow_diffs else 1


def cmd_cleanup(args: argparse.Namespace) -> int:
    root = workdir_from_args(args)
    temp_root = root / "tmp"
    removed = []
    if temp_root.is_dir():
        for path in sorted(temp_root.glob("figport-*")):
            if path.is_dir():
                shutil.rmtree(path)
                removed.append(rel(path, root))
    print(json.dumps({"removed": removed}, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workdir", help="port work directory; no home default")
    sub = parser.add_subparsers(dest="command", required=True)

    init = sub.add_parser("init")
    init.add_argument("--file-key", required=True)
    init.add_argument("--node-id", required=True)
    init.add_argument("--session-id")
    init.add_argument("--page-id", type=int)
    init.add_argument("--root-id", type=int)
    init.add_argument("--temp-root")
    init.add_argument("--force", action="store_true")
    init.set_defaults(func=cmd_init)

    download = sub.add_parser("download")
    download.add_argument("--map", default="figma-map.json")
    download.add_argument("--manifest", default="asset-map.json")
    download.add_argument("--retries", type=int, default=5)
    download.add_argument("--timeout", type=float, default=30)
    download.set_defaults(func=cmd_download)

    recheck = sub.add_parser("recheck")
    recheck.add_argument("--figma-map", default="figma-map.json")
    recheck.add_argument("--plan", default="figcraft-plan.json")
    recheck.add_argument("--asset-map", default="asset-map.json")
    recheck.add_argument("--context", help="optional saved figcraft_design_context JSON")
    recheck.add_argument("--output")
    recheck.add_argument("--tolerance", type=float, default=0.01)
    recheck.add_argument("--min-text-slack", type=float, default=2.0)
    recheck.add_argument("--allow-diffs", action="store_true")
    recheck.set_defaults(func=cmd_recheck)

    sub.add_parser("cleanup").set_defaults(func=cmd_cleanup)
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
