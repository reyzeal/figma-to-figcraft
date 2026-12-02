#!/usr/bin/env python3
"""Convert dfs_to_plan list output to the dict shape asset_placer expects.

The scanner's natural plan has nodes as a list. The bundled asset placer
looks nodes up by dfsRef. This helper keeps the original list as a backup and
rewrites the plan in place, or writes a separate output path.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any


def convert(data: dict[str, Any], key: str) -> tuple[dict[str, Any], bool]:
    nodes = data.get("nodes")
    if isinstance(nodes, dict):
        return data, False
    if not isinstance(nodes, list):
        raise SystemExit(f"unexpected nodes type: {type(nodes).__name__}")

    converted: dict[str, Any] = {}
    for node in nodes:
        node_key = node.get(key)
        if not node_key:
            raise SystemExit(f"node missing {key}: {node.get('id')}")
        if node_key in converted:
            raise SystemExit(f"duplicate {key}: {node_key}")
        converted[str(node_key)] = node
    data["nodes"] = converted
    return data, True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workdir", help="work directory containing figcraft-plan.json")
    parser.add_argument("--plan", help="explicit plan path, overrides --workdir")
    parser.add_argument("--out", help="output path, defaults to the input plan")
    parser.add_argument("--key", choices=("dfsRef", "id"), default="dfsRef")
    parser.add_argument("--no-backup", action="store_true")
    args = parser.parse_args(argv)

    if not args.plan and not args.workdir:
        raise SystemExit("pass --workdir or --plan")
    plan_path = Path(args.plan).resolve() if args.plan else Path(args.workdir).resolve() / "figcraft-plan.json"
    if not plan_path.is_file():
        raise SystemExit(f"plan not found: {plan_path}")

    with plan_path.open(encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise SystemExit(f"plan root must be an object, got {type(data).__name__}")

    raw_backup = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    converted, changed = convert(data, args.key)
    out_path = Path(args.out).resolve() if args.out else plan_path
    report: dict[str, object] = {
        "converted": changed,
        "key": args.key,
        "nodes": len(converted["nodes"]),
        "out": str(out_path),
    }
    if changed and not args.no_backup and out_path == plan_path:
        backup = plan_path.with_name(f"{plan_path.stem}-list.json")
        backup.write_text(raw_backup, encoding="utf-8")
        report["backup"] = str(backup)
    print(json.dumps(report, indent=2))

    out_path.write_text(json.dumps(converted, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
