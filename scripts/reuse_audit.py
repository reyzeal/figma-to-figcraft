#!/usr/bin/env python3
"""Audit duplicated FigCraft layers against the approved port plan.

``port_state.py compare`` reports position and pixel change, but a duplicated
layer can sit at the right coordinates and still carry the old label (for
example a Back button reading ``Discard & Cancel``). This script compares
plan characters, name, visibility and box size with the saved FigCraft context
and reports stale reuse explicitly.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

from containment_audit import absolute_rect, context_roots, number, state_refs


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def flatten(data: Any) -> Dict[str, Dict[str, Any]]:
    result: Dict[str, Dict[str, Any]] = {}

    def walk(node: Dict[str, Any], parent_rect: Optional[Dict[str, float]]) -> None:
        rect = absolute_rect(node, parent_rect)
        ident = node.get("id")
        if ident is not None:
            result[str(ident)] = {
                "id": str(ident),
                "name": str(node.get("name") or ""),
                "characters": node.get("characters", node.get("text")),
                "visible": node.get("visible", True) is not False,
                "rect": rect,
            }
        for child in node.get("children") or []:
            if isinstance(child, dict):
                walk(child, rect)

    for root in context_roots(data):
        walk(root, None)
    return result


def plan_entries(plan: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    nodes = plan.get("nodes") or {}
    if not isinstance(nodes, dict):
        return {}
    return {str(ref): entry for ref, entry in nodes.items() if isinstance(entry, dict)}


def characters_of(entry: Dict[str, Any]) -> Optional[str]:
    direct = entry.get("text") or (entry.get("properties") or {}).get("characters")
    return str(direct) if direct is not None else None


def audit(plan: Dict[str, Any], context: Any, state: Dict[str, Any],
          tolerance: float = 1.0) -> Dict[str, Any]:
    nodes = flatten(context)
    entries = plan_entries(plan)
    refs = state_refs(state)
    by_id = {ident: ref for ref, ident in ((v, k) for k, v in refs.items())}
    by_id.update({str(entry.get("figcraftId")): ref
                  for ref, entry in entries.items() if entry.get("figcraftId") is not None})
    texts = {characters_of(entry): ref for ref, entry in entries.items()
             if characters_of(entry)}

    issues: List[Dict[str, Any]] = []
    checked = 0
    for ident, ref in by_id.items():
        if ident not in nodes or ref not in entries:
            continue
        checked += 1
        entry = entries[ref]
        node = nodes[ident]
        expected_text = characters_of(entry)
        actual_text = str(node["characters"]) if node["characters"] is not None else None
        if expected_text and actual_text and expected_text.strip() != actual_text.strip():
            origin = texts.get(actual_text.strip())
            issues.append({
                "id": ident,
                "figmaRef": ref,
                "kind": "staleLabel",
                "expected": {"characters": expected_text},
                "actual": {"characters": actual_text, "name": node["name"]},
                "copiedFrom": origin if origin and origin != ref else None,
                "recommendation": "replace the reused layer's text with the plan characters",
            })
        elif expected_text and not actual_text:
            issues.append({
                "id": ident,
                "figmaRef": ref,
                "kind": "missingCharacters",
                "expected": {"characters": expected_text},
                "actual": {"characters": None, "name": node["name"]},
                "recommendation": "restore the text layer or clear the stale plan ref",
            })
        if node["visible"] is False:
            issues.append({
                "id": ident, "figmaRef": ref, "kind": "hidden",
                "expected": {"visible": True}, "actual": {"visible": False},
                "recommendation": "show the layer or remove it from the port plan",
            })
        expected_name = str(entry.get("name") or "").strip()
        if expected_name and node["name"].strip() and expected_name != node["name"].strip():
            issues.append({
                "id": ident, "figmaRef": ref, "kind": "name",
                "expected": {"name": expected_name},
                "actual": {"name": node["name"]},
                "recommendation": "rename the reused layer to the planned name",
            })
        geometry = entry.get("geometry") or {}
        diffs = {}
        for axis in ("width", "height"):
            if geometry.get(axis) is None:
                continue
            delta = round(node["rect"][axis] - number(geometry[axis]), 3)
            if abs(delta) > tolerance:
                diffs[axis] = delta
        if diffs:
            issues.append({
                "id": ident, "figmaRef": ref, "kind": "geometry",
                "expected": {axis: number(geometry[axis]) for axis in diffs},
                "actual": diffs,
                "recommendation": "resize the reused layer to the planned box",
            })

    return {
        "status": "fail" if issues else "pass",
        "tolerance": tolerance,
        "checkedLayers": checked,
        "issues": issues,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan", required=True, help="figcraft-plan.json")
    parser.add_argument("--context", required=True, help="saved FigCraft context JSON")
    parser.add_argument("--state", required=True, help="port-state.json")
    parser.add_argument("--out", help="optional JSON report path")
    parser.add_argument("--tolerance", type=float, default=1.0)
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    report = audit(
        read_json(Path(args.plan).expanduser().resolve()),
        read_json(Path(args.context).expanduser().resolve()),
        read_json(Path(args.state).expanduser().resolve()),
        tolerance=args.tolerance,
    )
    text = json.dumps(report, indent=2, sort_keys=True) + "\n"
    if args.out:
        output = Path(args.out).expanduser().resolve()
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(text, encoding="utf-8")
    print(text, end="")
    return 1 if report["status"] == "fail" else 0


if __name__ == "__main__":
    raise SystemExit(main())
