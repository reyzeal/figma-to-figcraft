#!/usr/bin/env python3
"""Check sibling directions, gaps and overlaps between a Figma map and a plan."""

import argparse
import itertools
import json
from pathlib import Path


def number(value):
    if isinstance(value, dict):
        return number(value.get("value"))
    return float(value)


def box(node):
    geometry = node.get("geometry") or node
    return (
        number(geometry["x"]),
        number(geometry["y"]),
        number(geometry["width"]),
        number(geometry["height"]),
    )


def visible(node):
    props = node.get("properties") or {}
    return all(
        value is not False
        for value in (node.get("visible"), props.get("visible"), node.get("isVisible"))
    )


def nodes_from(data):
    if isinstance(data, list):
        return data
    nodes = data.get("nodes", data)
    if isinstance(nodes, dict):
        return list(nodes.values())
    return nodes


def relation(a, b, tolerance, overlap_tolerance):
    ax, ay, aw, ah = box(a)
    bx, by, bw, bh = box(b)
    candidates = []
    gaps = (
        (bx - (ax + aw), "a-left-of-b"),
        (ax - (bx + bw), "b-left-of-a"),
        (by - (ay + ah), "a-above-b"),
        (ay - (by + bh), "b-above-a"),
    )
    for gap, name in gaps:
        if gap >= -tolerance:
            candidates.append((abs(gap), name, gap))
    if candidates:
        _, name, gap = max(candidates, key=lambda item: item[0])
        return {"type": name, "gap": round(gap, 3)}

    overlap_x = max(0.0, min(ax + aw, bx + bw) - max(ax, bx))
    overlap_y = max(0.0, min(ay + ah, by + bh) - max(ay, by))
    smaller = min(aw * ah, bw * bh)
    ratio = 0.0 if smaller == 0 else min(1.0, overlap_x * overlap_y / smaller)
    return {"type": "overlap", "overlapRatio": round(ratio, 3),
            "withinTolerance": ratio <= overlap_tolerance}


def compare_pair(fa, fb, pa, pb, tolerance, gap_tolerance, overlap_tolerance):
    fig = relation(fa, fb, tolerance, overlap_tolerance)
    actual = relation(pa, pb, tolerance, overlap_tolerance)
    reasons = []
    if fig["type"] != actual["type"]:
        reasons.append("direction")
    elif fig["type"] == "overlap":
        if abs(fig["overlapRatio"] - actual["overlapRatio"]) > overlap_tolerance:
            reasons.append("overlap")
    elif abs(fig["gap"] - actual["gap"]) > gap_tolerance:
        reasons.append("gap")
    return {
        "figma": fig,
        "figcraft": actual,
        "reasons": reasons,
    }


def check(figma_data, plan_data, parent=None, tolerance=1.0,
          gap_tolerance=1.0, overlap_tolerance=0.01):
    figma_nodes = nodes_from(figma_data)
    plan_nodes = nodes_from(plan_data)
    hidden = {
        node.get("id") for node in figma_nodes
        if not visible(node) and node.get("id") is not None
    }
    by_ref = {}
    for node in plan_nodes:
        ref = node.get("figmaRef")
        if ref is None:
            continue
        by_ref.setdefault(ref, node)

    hidden_refs_used = sorted(ref for ref in by_ref if ref in hidden)
    groups = {}
    for node in figma_nodes:
        node_parent = node.get("parent")
        if parent is not None and node_parent != parent:
            continue
        if node_parent is None:
            continue
        groups.setdefault(node_parent, []).append(node)

    relationships = []
    violations = []
    pair_count = 0
    for group_parent in sorted(groups, key=str):
        children = [node for node in groups[group_parent] if visible(node)]
        for fa, fb in itertools.combinations(children, 2):
            ref_a, ref_b = fa.get("id"), fb.get("id")
            if ref_a not in by_ref or ref_b not in by_ref:
                continue
            pair_count += 1
            pair = compare_pair(
                fa, fb, by_ref[ref_a], by_ref[ref_b],
                tolerance, gap_tolerance, overlap_tolerance,
            )
            entry = {
                "parent": group_parent,
                "figmaA": ref_a,
                "figmaB": ref_b,
                **pair,
            }
            relationships.append(entry)
            if pair["reasons"]:
                violations.append(entry)

    status = "fail" if violations or hidden_refs_used else "pass"
    return {
        "status": status,
        "parent": parent,
        "checkedPairs": pair_count,
        "hiddenRefsUsed": hidden_refs_used,
        "relationships": relationships,
        "violations": violations,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--figma", required=True, help="figma-map.json")
    parser.add_argument("--plan", required=True, help="figcraft-plan.json")
    parser.add_argument("--parent", help="Only check children of this Figma parent")
    parser.add_argument("--tolerance", type=float, default=1.0)
    parser.add_argument("--gap-tolerance", type=float, default=None)
    parser.add_argument("--overlap-tolerance", type=float, default=0.01)
    parser.add_argument("--out", help="Write the report to a JSON file")
    args = parser.parse_args()

    with Path(args.figma).open(encoding="utf-8") as handle:
        figma_data = json.load(handle)
    with Path(args.plan).open(encoding="utf-8") as handle:
        plan_data = json.load(handle)
    report = check(
        figma_data, plan_data, parent=args.parent, tolerance=args.tolerance,
        gap_tolerance=(args.gap_tolerance if args.gap_tolerance is not None
                       else args.tolerance),
        overlap_tolerance=args.overlap_tolerance,
    )
    if args.out:
        Path(args.out).write_text(
            json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
    print(json.dumps(report, indent=2, sort_keys=True))
    return 1 if report["status"] == "fail" else 0


if __name__ == "__main__":
    raise SystemExit(main())
