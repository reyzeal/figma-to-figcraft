#!/usr/bin/env python3
"""Capture FigCraft design context and actual PNG into a port workdir.

The workflow contract asks for figcraft-context.json and figcraft.png before
L2/L3 comparison. Calling the MCP tools by hand and copying their payloads is
easy to get out of sync with the ids used in the plan. This tool writes both
artifacts in one deterministic step and records the requested ids.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, Dict, List, Optional

try:
    from mcp_client import Client
except ImportError:  # package import
    from .mcp_client import Client

VERSION = 1

# figcraft-cli mcp exposes unprefixed names; the gateway adds the figcraft_ prefix.
DESIGN_CONTEXT_TOOL = "design_context"
EXPORT_TOOL = "export"


def parse_ids(raw: Optional[str]) -> List[int]:
    if not raw:
        return []
    result: List[int] = []
    for part in raw.split(","):
        token = part.strip()
        if token:
            result.append(int(token))
    return result


def capture(opts: argparse.Namespace) -> Dict[str, Any]:
    workdir = Path(opts.workdir).expanduser().resolve()
    workdir.mkdir(parents=True, exist_ok=True)
    ids = parse_ids(opts.ids)
    context_args: Dict[str, Any] = {
        "depth": opts.depth,
        "maxNodes": opts.max_nodes,
        "maxBytes": opts.max_bytes,
    }
    if ids:
        context_args["ids"] = ids
    if opts.scope:
        context_args["scope"] = opts.scope
    if opts.document:
        context_args["document"] = opts.document

    export_args: Dict[str, Any] = {
        "format": "png",
        "path": str(workdir / opts.png),
        "size": opts.size,
    }
    if ids:
        export_args["ids"] = ids
    if opts.document:
        export_args["document"] = opts.document

    with Client() as client:
        context = client.tool(DESIGN_CONTEXT_TOOL, context_args)
        export = client.tool(EXPORT_TOOL, export_args)

    if not isinstance(context, dict):
        raise RuntimeError(f"{DESIGN_CONTEXT_TOOL} returned {type(context).__name__}, expected dict")
    if context.get("truncated"):
        print(json.dumps(context["truncated"], indent=2, ensure_ascii=False))

    context_file = workdir / opts.context
    context_file.write_text(json.dumps(context, indent=2, ensure_ascii=False) + "\n",
                            encoding="utf-8")
    png_file = Path(export.get("path", workdir / opts.png))
    if not png_file.is_file():
        raise RuntimeError(f"{EXPORT_TOOL} did not write {png_file}")

    manifest = {
        "version": VERSION,
        "workdir": str(workdir),
        "document": opts.document,
        "ids": ids,
        "scope": opts.scope,
        "contextFile": str(context_file),
        "pngFile": str(png_file),
        "pngBytes": png_file.stat().st_size,
        "export": export,
    }
    manifest_file = workdir / opts.manifest
    manifest_file.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
                             encoding="utf-8")
    return {"status": "pass", "context": str(context_file), "png": str(png_file),
            "pngBytes": manifest["pngBytes"], "manifest": str(manifest_file)}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workdir", required=True, help="port work directory")
    parser.add_argument("--ids", help="comma-separated FigCraft layer ids (default: selection)")
    parser.add_argument("--scope", choices=["selection", "page", "document"])
    parser.add_argument("--document", help="open FigCraft document id or path")
    parser.add_argument("--depth", type=int, default=32)
    parser.add_argument("--max-nodes", type=int, default=2000)
    parser.add_argument("--max-bytes", type=int, default=8 * 1024 * 1024)
    parser.add_argument("--size", default="1280w", help="export size, e.g. 1280w or 2x")
    parser.add_argument("--context", default="figcraft-context.json")
    parser.add_argument("--png", default="figcraft.png")
    parser.add_argument("--manifest", default="capture.json")
    print(json.dumps(capture(parser.parse_args()), indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
