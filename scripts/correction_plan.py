#!/usr/bin/env python3
"""Turn a hierarchical diff into a bounded, dependency-aware correction plan.

The plan chooses the highest failing ancestor inside the changed scope, maps
suspected causes to minimal actions, and refuses to keep iterating an issue
past the configured limit. It does not edit the document.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set

CAUSE_PRIORITY = {
    "structural-mismatch": 0,
    "position-mismatch": 1,
    "size-mismatch": 1,
    "rendering-mismatch": 2,
    "color-mismatch": 2,
    "typography-mismatch": 3,
    "asset-mismatch": 4,
    "unknown": 5,
}

CAUSE_ACTIONS = {
    "structural-mismatch": "restore missing/unexpected children and parent composition",
    "position-mismatch": "correct position, alignment and spacing on the failing parent",
    "size-mismatch": "correct width/height and constraints on the failing parent",
    "rendering-mismatch": "correct fill, stroke, radius, shadow or opacity tokens",
    "color-mismatch": "confirm the resolved fill/stroke tokens on the matched node",
    "typography-mismatch": "verify font family, weight, size, line height and text fit",
    "asset-mismatch": "verify the exported asset, crop, transform and stroke",
    "unknown": "inspect the saved heatmap and per-ROI evidence before editing",
}


def flatten(rows: Iterable[Dict[str, Any]]) -> Iterable[Dict[str, Any]]:
    for row in rows or []:
        yield row
        yield from flatten(row.get("children") or [])


def index_nodes(report: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    return {
        str(node["actualId"]): node
        for node in flatten(report.get("components") or [])
        if node.get("actualId") is not None
    }


def ancestors(node_id: str, nodes: Dict[str, Dict[str, Any]]) -> List[str]:
    result: List[str] = []
    seen: Set[str] = {node_id}
    current = node_id
    while current in nodes:
        parent = str(nodes[current].get("parent") or "")
        if not parent or parent in seen:
            break
        result.append(parent)
        seen.add(parent)
        current = parent
    return result


def descendants(node_id: str, nodes: Dict[str, Dict[str, Any]]) -> Set[str]:
    result: Set[str] = set()
    for key, node in nodes.items():
        if node_id in ancestors(key, nodes):
            result.add(key)
    return result


def scoped_ids(nodes: Dict[str, Dict[str, Any]],
               changed: Sequence[str]) -> Set[str]:
    result: Set[str] = set()
    for value in changed:
        key = str(value)
        if key in nodes:
            result.add(key)
            result.update(ancestors(key, nodes))
            result.update(descendants(key, nodes))
    return result


def issue_priority(node: Dict[str, Any]) -> tuple:
    causes = [str(item) for item in node.get("suspectedCauses") or []]
    rank = min((CAUSE_PRIORITY.get(item, 5) for item in causes), default=5)
    status_rank = 0 if node.get("status") == "fail" else 1
    changed = -(float(node.get("changedPixelPercent") or 0.0))
    depth = int(node.get("depth") or 0)
    return (depth, status_rank, rank, changed)


def build_action(node: Dict[str, Any]) -> Dict[str, Any]:
    causes = [str(item) for item in node.get("suspectedCauses") or []]
    ordered = sorted(causes, key=lambda item: CAUSE_PRIORITY.get(item, 5))
    actions = []
    for cause in ordered:
        action = CAUSE_ACTIONS.get(cause)
        if action and action not in actions:
            actions.append(action)
    if not actions:
        actions.append(CAUSE_ACTIONS["unknown"])
    return {
        "actualId": node.get("actualId"),
        "figmaRef": node.get("figmaRef"),
        "name": node.get("name"),
        "depth": int(node.get("depth") or 0),
        "status": node.get("status"),
        "confidence": node.get("confidence"),
        "suspectedCauses": ordered,
        "changedPixelPercent": node.get("changedPixelPercent"),
        "priority": issue_priority(node),
        "actions": actions,
        "validation": "L2" if node.get("depth", 0) > 0 else "L1",
        "evidence": {
            "geometry": node.get("geometry") or {},
            "structural": node.get("structural") or {},
        },
    }


def parse_time(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def plan(report: Dict[str, Any], changed: Optional[Sequence[str]] = None,
         attempts: Optional[Dict[str, Any]] = None,
         max_iterations: int = 3, started_at: Optional[str] = None,
         finished_at: Optional[str] = None) -> Dict[str, Any]:
    nodes = index_nodes(report)
    scope = scoped_ids(nodes, changed or [])
    failing = [node for node in nodes.values()
               if node.get("status") not in (None, "pass")
               and (not scope or str(node["actualId"]) in scope)]
    root_failures = [
        node for node in failing
        if not any(parent in {str(item["actualId"]) for item in failing}
                   for parent in ancestors(str(node["actualId"]), nodes))
    ]
    issues = [build_action(node) for node in sorted(root_failures,
                                                    key=issue_priority)]
    attempts = attempts or {}
    blocked: List[Dict[str, Any]] = []
    for issue in issues:
        count = int(attempts.get(str(issue["actualId"]), 0) or 0)
        issue["iterationsUsed"] = count
        if count >= max_iterations:
            blocked.append({
                "actualId": issue["actualId"],
                "name": issue["name"],
                "reason": "max iterations reached",
                "iterationsUsed": count,
            })
    issues = [issue for issue in issues if issue["iterationsUsed"] < max_iterations]
    insufficient = list(report.get("insufficientData") or [])
    if report.get("status") == "error":
        insufficient.append("hierarchical report status is error")
    if insufficient:
        blocked.append({"reason": "insufficient validation evidence",
                        "details": insufficient})
    start, finish = parse_time(started_at), parse_time(finished_at)
    elapsed = (finish - start).total_seconds() if start and finish else None
    if report.get("status") in ("pass", None) and not issues and not blocked:
        status = "done"
    elif blocked:
        status = "blocked"
    else:
        status = "ready"
    return {
        "status": status,
        "sourceStatus": report.get("status"),
        "changedScope": sorted(scope),
        "maxIterations": max_iterations,
        "issues": issues,
        "blocked": blocked,
        "stopWhen": [
            "no missing or unexpected critical nodes",
            "geometry is inside tolerance",
            "pixel error is under the configured threshold",
            "no text overflow or clipping",
            "every target viewport passes",
            "all check evidence is saved",
        ],
        "metrics": {
            "issues": len(issues),
            "blocked": len(blocked),
            "iterationsUsed": sum(int(item.get("iterationsUsed") or 0)
                                  for item in issues)
            + sum(int(item.get("iterationsUsed") or 0) for item in blocked),
            "elapsedSeconds": elapsed,
        },
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", required=True, type=Path,
                        help="hierarchical.json from hierarchical_diff.py")
    parser.add_argument("--changed", nargs="*", default=[],
                        help="actual node ids touched in this edit")
    parser.add_argument("--attempts", type=Path,
                        help="JSON map of actual node id to completed iterations")
    parser.add_argument("--max-iterations", type=int, default=3)
    parser.add_argument("--started-at", help="ISO timestamp for elapsed metrics")
    parser.add_argument("--finished-at", help="ISO timestamp for elapsed metrics")
    parser.add_argument("--out", type=Path)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    report = json.loads(args.report.read_text(encoding="utf-8"))
    attempts = (json.loads(args.attempts.read_text(encoding="utf-8"))
                if args.attempts else None)
    result = plan(report, args.changed, attempts, args.max_iterations,
                  args.started_at, args.finished_at)
    body = json.dumps(result, indent=2) + "\n"
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(body, encoding="utf-8")
    else:
        print(body, end="")
    print(json.dumps({
        "status": result["status"],
        "issues": result["metrics"]["issues"],
        "blocked": result["metrics"]["blocked"],
        "report": str(args.out) if args.out else None,
    }, indent=2))
    return 1 if result["status"] == "blocked" else 0


if __name__ == "__main__":
    sys.exit(main())
