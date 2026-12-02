#!/usr/bin/env python3
"""Scan emitted artifacts for JSX literal wrappers left in text values.

This replaces ad hoc brace and backtick scans after a parser fix. rawText may
keep the original source for audit, but emitted characters in the scan, plan
and build spec should be clean UI text.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any, Iterator

WRAPPER_RE = re.compile(r"[{}`]|\$\{")
TEXT_KEYS = ("characters", "value", "text")


def load(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    with path.open(encoding="utf-8") as handle:
        return json.load(handle)


def nodes_of(data: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not data:
        return []
    nodes = data.get("nodes", [])
    return list(nodes.values()) if isinstance(nodes, dict) else nodes


def text_values(node: dict[str, Any]) -> Iterator[tuple[str, str]]:
    for key in TEXT_KEYS:
        value = node.get(key)
        if isinstance(value, str):
            yield key, value
    properties = node.get("properties")
    if isinstance(properties, dict):
        for key in TEXT_KEYS:
            value = properties.get(key)
            if isinstance(value, str):
                yield f"properties.{key}", value
    payload = node.get("payload")
    if isinstance(payload, dict):
        text = payload.get("text")
        if isinstance(text, dict) and isinstance(text.get("value"), str):
            yield "payload.text.value", text["value"]


def check_file(path: Path) -> dict[str, Any]:
    data = load(path)
    hits = []
    for node in nodes_of(data):
        for key, value in text_values(node):
            if WRAPPER_RE.search(value):
                hits.append({
                    "ref": node.get("id") or node.get("dfsRef") or node.get("figmaRef"),
                    "key": key,
                    "value": value,
                })
    return {"file": str(path), "available": data is not None, "hits": hits}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workdir", required=True)
    parser.add_argument("--strict", action="store_true", help="exit 1 when any wrapper is found")
    args = parser.parse_args(argv)

    workdir = Path(args.workdir).resolve()
    names = ("dfs-scan.json", "figcraft-plan.json", "build-spec.json")
    results = [check_file(workdir / name) for name in names]
    total = sum(len(result["hits"]) for result in results)
    print(json.dumps({"workdir": str(workdir), "total": total, "files": results}, indent=2, ensure_ascii=False))
    return 1 if args.strict and total else 0


if __name__ == "__main__":
    sys.exit(main())
