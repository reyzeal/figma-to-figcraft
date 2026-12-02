#!/usr/bin/env python3
"""Compare Figma and FigCraft node JSON across fidelity dimensions.

Usage:
    python3 scripts/measurement/report.py \
      --reference figma-context.json --actual figcraft-context.json \
      --reference-root-id "11:802" --actual-root-id "32" \
      [--id-map ids.json] [--min-coverage 0.8] [--out report.json]

Dimensions: geometric, spatial, structural, typography, rendering,
responsive, and visual. Visual fidelity is not computed here; run
figcraft_compare_design for pixels. A domain with no comparable data is
reported as `not-computed`, never as `pass`.
"""

import argparse
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from bbox import boxes_from_tree
    from nodes import node_kind, nodes_from_tree
    from relationships import build_relationships
    from rendering import compare_rendering
    from responsive import compare_responsive
    from typography import compare_typography
else:
    from .bbox import boxes_from_tree
    from .nodes import node_kind, nodes_from_tree
    from .relationships import build_relationships
    from .rendering import compare_rendering
    from .responsive import compare_responsive
    from .typography import compare_typography


NUMERIC_KEYS = ["gap", "alignment_delta", "left", "right", "top", "bottom"]


def load_json(path: Path) -> Any:
    with path.open(encoding="utf-8") as handle:
        return json.load(handle)


def status_for(value: float, limit: float) -> str:
    if value <= limit:
        return "pass"
    if value <= limit * 3.0:
        return "review"
    return "fail"


@dataclass
class MatchResult:
    map: Dict[str, Any]
    methods: Dict[str, str] = field(default_factory=dict)
    unmatched_reference: List[Dict[str, Any]] = field(default_factory=list)
    unmatched_actual: List[Dict[str, Any]] = field(default_factory=list)
    invalid_id_map: List[Dict[str, Any]] = field(default_factory=list)
    ambiguous_matches: List[Dict[str, Any]] = field(default_factory=list)
    coverage: Dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "status": self.coverage.get("status"),
            "referenceNodes": self.coverage.get("referenceNodes"),
            "actualNodes": self.coverage.get("actualNodes"),
            "matched": self.coverage.get("matched"),
            "referenceCoverage": self.coverage.get("referenceCoverage"),
            "actualCoverage": self.coverage.get("actualCoverage"),
            "minCoverage": self.coverage.get("minCoverage"),
            "byMethod": self.coverage.get("byMethod"),
            "unmatchedReference": self.unmatched_reference,
            "unmatchedActual": self.unmatched_actual,
            "invalidIdMap": self.invalid_id_map,
            "ambiguousMatches": self.ambiguous_matches,
        }


def child_order_map(boxes: List[Any]) -> Dict[str, List[str]]:
    result: Dict[str, List[str]] = {}
    for box in boxes:
        if box.id is None or box.parent is None:
            continue
        result.setdefault(str(box.parent), []).append(str(box.id))
    return result


def sibling_index_map(child_order: Dict[str, List[str]]) -> Dict[str, int]:
    result: Dict[str, int] = {}
    for children in child_order.values():
        for index, node_id in enumerate(children):
            result[node_id] = index
    return result


def fingerprint(
    box: Any,
    nodes: Dict[str, Dict[str, Any]],
    sibling_index: Dict[str, int],
    child_order: Dict[str, List[str]],
    parent_override: Dict[str, Any],
) -> Tuple[Any, ...]:
    node_id = str(box.id)
    parent = parent_override.get(node_id, box.parent)
    return (
        "root" if parent is None else str(parent),
        sibling_index.get(node_id, -1),
        node_kind(nodes.get(node_id, {})),
        len(child_order.get(node_id, [])),
        str(box.name),
    )


def build_matches(
    reference_ids: List[Any],
    reference_names: Dict[Any, str],
    actual_ids: List[Any],
    actual_names: Dict[Any, str],
    reference_nodes: Dict[str, Dict[str, Any]],
    actual_nodes: Dict[str, Dict[str, Any]],
    reference_boxes: List[Any],
    actual_boxes: List[Any],
    id_map: Optional[Dict[str, Any]],
    min_coverage: float = 0.8,
) -> MatchResult:
    """Match actual nodes to Figma nodes with auditable fallbacks.

    Order: explicit id map, exact id, unique name, structural fingerprint.
    A fingerprint uses parent, sibling order, node kind and child count plus a
    name tiebreak, so repeated names do not create silent guesses.
    """
    reference_keys = [str(item) for item in reference_ids]
    actual_keys = [str(item) for item in actual_ids]
    reference_set = set(reference_keys)
    reference_name_set = {str(name) for name in reference_names.values() if name}

    result = MatchResult(map={})
    used_reference: set = set()

    def accept(actual_id: Any, ref_id: Any, method: str) -> None:
        actual_key = str(actual_id)
        reference_key = str(ref_id)
        if actual_key in result.map or reference_key in used_reference:
            return
        result.map[actual_key] = ref_id
        result.methods[actual_key] = method
        used_reference.add(reference_key)

    # 1. Explicit map supplied by the caller (actual id -> Figma id).
    for actual_id, ref_id in (id_map or {}).items():
        actual_key = str(actual_id)
        reference_key = str(ref_id)
        if actual_key not in actual_keys:
            result.invalid_id_map.append({
                "actual": actual_id, "reference": ref_id, "reason": "actual id not in tree"
            })
            continue
        if reference_key not in reference_set:
            result.invalid_id_map.append({
                "actual": actual_id, "reference": ref_id, "reason": "reference id not in tree"
            })
            continue
        accept(actual_id, ref_id, "id-map")

    # 2. Exact id.
    for actual_id in actual_keys:
        if actual_id in reference_set:
            accept(actual_id, actual_id, "exact-id")

    # 3. Unique name.
    ref_by_name: Dict[str, List[Any]] = {}
    for node_id, name in reference_names.items():
        if name:
            ref_by_name.setdefault(str(name), []).append(node_id)
    for actual_id in actual_keys:
        if actual_id in result.map:
            continue
        name = actual_names.get(actual_id, "")
        candidates = ref_by_name.get(str(name), [])
        if len(candidates) == 1 and str(candidates[0]) not in used_reference:
            accept(actual_id, candidates[0], "unique-name")
        elif len(candidates) > 1:
            result.ambiguous_matches.append({
                "actual": actual_id, "name": str(name),
                "reason": "duplicate-name",
                "candidates": [str(item) for item in candidates],
            })

    # 4. Structural fingerprint, iterated so parent mappings can refine.
    ref_children = child_order_map(reference_boxes)
    act_children = child_order_map(actual_boxes)
    ref_siblings = sibling_index_map(ref_children)
    act_siblings = sibling_index_map(act_children)
    ref_boxes = {str(box.id): box for box in reference_boxes if box.id is not None}
    act_boxes = {str(box.id): box for box in actual_boxes if box.id is not None}

    for _ in range(3):
        parent_override = {
            actual_id: str(result.map.get(str(box.parent), box.parent))
            for actual_id, box in act_boxes.items()
            if box.parent is not None
        }
        ref_index: Dict[Tuple[Any, ...], List[str]] = {}
        for ref_id, box in ref_boxes.items():
            signature = fingerprint(box, reference_nodes, ref_siblings, ref_children, {})
            ref_index.setdefault(signature, []).append(ref_id)
        changed = False
        for actual_id, box in act_boxes.items():
            if actual_id in result.map:
                continue
            signature = fingerprint(box, actual_nodes, act_siblings, act_children, parent_override)
            candidates = [
                ref_id for ref_id in ref_index.get(signature, [])
                if ref_id not in used_reference
            ]
            if not candidates:
                continue
            if len(candidates) > 1:
                named = [
                    ref_id for ref_id in candidates
                    if str(reference_names.get(ref_id, "")) == str(box.name)
                ]
                if len(named) != 1:
                    result.ambiguous_matches.append({
                        "actual": actual_id, "name": str(box.name),
                        "reason": "ambiguous-fingerprint",
                        "candidates": [str(item) for item in candidates],
                    })
                    continue
                candidates = named
            accept(actual_id, candidates[0], "structural-fingerprint")
            changed = True
        if not changed:
            break

    matched_reference = {str(value) for value in result.map.values()}
    result.unmatched_reference = [
        {"id": node_id, "name": str(reference_names.get(node_id, ""))}
        for node_id in reference_keys if node_id not in matched_reference
    ]
    result.unmatched_actual = [
        {"id": node_id, "name": str(actual_names.get(node_id, ""))}
        for node_id in actual_keys if node_id not in result.map
    ]
    ref_count = len(reference_keys)
    act_count = len(actual_keys)
    matched = len(result.map)
    ref_ratio = matched / ref_count if ref_count else 0.0
    act_ratio = matched / act_count if act_count else 0.0
    by_method: Dict[str, int] = {}
    for method in result.methods.values():
        by_method[method] = by_method.get(method, 0) + 1
    coverage_ok = (
        ref_count > 0 and act_count > 0
        and ref_ratio >= min_coverage and act_ratio >= min_coverage
        and not result.invalid_id_map
    )
    result.coverage = {
        "status": "pass" if coverage_ok else "insufficient-data",
        "referenceNodes": ref_count,
        "actualNodes": act_count,
        "matched": matched,
        "referenceCoverage": ref_ratio,
        "actualCoverage": act_ratio,
        "minCoverage": min_coverage,
        "byMethod": by_method,
    }
    return result


def build_match_map(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """Compatibility wrapper returning only the actual-to-reference map."""
    return build_matches(*args, **kwargs).map


def compare_geometric(
    reference: Dict[str, Any],
    actual: Dict[str, Any],
    matches: Dict[str, Any],
    tolerance: float,
) -> Dict[str, Any]:
    rows: List[Dict[str, Any]] = []
    for actual_id, ref_id in matches.items():
        a = actual.get(actual_id)
        r = reference.get(str(ref_id))
        if a is None or r is None:
            continue
        deltas = {
            "x": a.x - r.x,
            "y": a.y - r.y,
            "width": a.width - r.width,
            "height": a.height - r.height,
        }
        maximum = max(abs(value) for value in deltas.values())
        rows.append({
            "actual": actual_id,
            "reference": ref_id,
            "max_abs_delta": maximum,
            "deltas": deltas,
        })
    rows.sort(key=lambda row: row["max_abs_delta"], reverse=True)
    maximum = rows[0]["max_abs_delta"] if rows else 0.0
    return {
        "status": status_for(maximum, tolerance) if rows else "not-computed",
        "max_abs_delta": maximum,
        "matched": len(rows),
        "pass_limit": tolerance,
        "differences": rows[:20],
    }


def graph_index(graph: Dict[str, Any], matches: Dict[str, Any]) -> Dict[Tuple[Any, Any, str], Dict[str, Any]]:
    index: Dict[Tuple[Any, Any, str], Dict[str, Any]] = {}
    for entry in graph.get("nodes", []):
        source = matches.get(str(entry["node"]), entry["node"])
        for item in entry.get("relationships", []):
            target = matches.get(str(item.get("target")), item.get("target"))
            key = (source, target, item.get("type"))
            index[key] = item
    return index


def compare_spatial(
    reference_graph: Dict[str, Any],
    actual_graph: Dict[str, Any],
    matches: Dict[str, Any],
    tolerance: float,
    alignment_tolerance: float,
) -> Dict[str, Any]:
    ref_index = graph_index(reference_graph, {})
    act_index = graph_index(actual_graph, matches)
    rows: List[Dict[str, Any]] = []
    missing = 0

    for key, item in act_index.items():
        other = ref_index.get(key)
        if other is None:
            missing += 1
            continue
        deltas = {}
        for name in NUMERIC_KEYS:
            a, b = item.get(name), other.get(name)
            if isinstance(a, (int, float)) and isinstance(b, (int, float)):
                deltas[name] = float(a) - float(b)
        if not deltas:
            continue
        limit = alignment_tolerance if "alignment_delta" in deltas and len(deltas) == 1 else tolerance
        maximum = max(abs(value) for value in deltas.values())
        rows.append({
            "from": key[0],
            "to": key[1],
            "type": key[2],
            "max_abs_delta": maximum,
            "pass_limit": limit,
            "deltas": deltas,
        })

    rows.sort(key=lambda row: row["max_abs_delta"], reverse=True)
    maximum = rows[0]["max_abs_delta"] if rows else 0.0
    return {
        "status": status_for(maximum, tolerance) if rows else "not-computed",
        "max_abs_delta": maximum,
        "compared": len(rows),
        "unmatched_relationships": missing,
        "pass_limit": tolerance,
        "alignment_limit": alignment_tolerance,
        "differences": rows[:20],
    }


def compare_structural(
    reference_boxes: List[Any],
    actual_boxes: List[Any],
    reference_nodes: Dict[str, Dict[str, Any]],
    actual_nodes: Dict[str, Dict[str, Any]],
    matches: Dict[str, Any],
) -> Dict[str, Any]:
    mismatches: List[Dict[str, Any]] = []
    actual_children = child_order_map(actual_boxes)
    reference_children = child_order_map(reference_boxes)
    actual_by_id = {str(box.id): box for box in actual_boxes if box.id is not None}
    reference_by_id = {str(box.id): box for box in reference_boxes if box.id is not None}
    compared = 0
    for actual_id, ref_id in matches.items():
        a = actual_by_id.get(str(actual_id))
        r = reference_by_id.get(str(ref_id))
        if a is None or r is None:
            continue
        compared += 1
        item: Dict[str, Any] = {"node": actual_id, "reference": ref_id}
        actual_parent = matches.get(str(a.parent), a.parent)
        if actual_parent != r.parent:
            item["actual_parent"] = actual_parent
            item["reference_parent"] = r.parent

        a_kind = node_kind(actual_nodes.get(str(actual_id), {}))
        r_kind = node_kind(reference_nodes.get(str(ref_id), {}))
        if a_kind and r_kind and a_kind != r_kind:
            item["actual_kind"] = a_kind
            item["reference_kind"] = r_kind

        mapped_children = [
            str(matches.get(child, child))
            for child in actual_children.get(str(actual_id), [])
        ]
        wanted_children = reference_children.get(str(ref_id), [])
        if mapped_children != wanted_children:
            item["actual_child_order"] = mapped_children
            item["reference_child_order"] = wanted_children

        if len(item) > 2:
            mismatches.append(item)
    return {
        "status": ("pass" if not mismatches else "fail") if compared else "not-computed",
        "compared": compared,
        "parent_kind_order_mismatches": len(mismatches),
        "differences": mismatches[:20],
    }


COUNT_KEYS = (
    "matched",
    "compared",
    "text_nodes_compared",
    "nodes_with_rendering_data",
    "nodes_with_responsive_data",
)


def guard_domain(domain: Dict[str, Any], coverage: Dict[str, Any]) -> Dict[str, Any]:
    """Prevent an empty comparison from becoming a pass."""
    counts = [domain.get(key) for key in COUNT_KEYS if isinstance(domain.get(key), int)]
    if not counts or max(counts) == 0:
        domain["status"] = "not-computed"
    if coverage.get("status") != "pass" and domain.get("status") != "not-computed":
        domain["status"] = "insufficient-data"
        domain["note"] = "match coverage below threshold; unmatched nodes are listed in coverage"
    domain["matchCoverage"] = coverage.get("status")
    return domain


def summarize(fidelity: Dict[str, Dict[str, Any]], coverage: Dict[str, Any]) -> Dict[str, Any]:
    internal = {name: domain for name, domain in fidelity.items() if name != "visual"}
    statuses = [domain.get("status") for domain in internal.values()]
    deferred = [
        name for name, domain in fidelity.items()
        if domain.get("status") == "not-computed" and name == "visual"
    ]
    not_computed = [
        name for name, domain in internal.items()
        if domain.get("status") == "not-computed"
    ]
    if coverage.get("status") != "pass" or "insufficient-data" in statuses:
        status = "insufficient-data"
    elif not_computed or deferred:
        status = "partial"
    elif "fail" in statuses:
        status = "fail"
    elif "review" in statuses:
        status = "review"
    else:
        status = "pass"
    return {
        "status": status,
        "computed": sorted(name for name in internal if name not in not_computed),
        "notComputed": sorted(not_computed),
        "deferred": deferred,
        "coverage": coverage.get("status"),
    }


def require_root(data: Any, root_id: Any, label: str) -> None:
    if root_id is None:
        return
    if str(root_id) not in nodes_from_tree(data):
        raise ValueError("%s root id not found: %s" % (label, root_id))


def build_report(args: argparse.Namespace) -> Dict[str, Any]:
    reference_data = load_json(args.reference)
    actual_data = load_json(args.actual)
    id_map = load_json(args.id_map) if getattr(args, "id_map", None) else None

    reference_root = getattr(args, "reference_root_id", None) or getattr(args, "root_id", None)
    actual_root = getattr(args, "actual_root_id", None) or getattr(args, "root_id", None)
    require_root(reference_data, reference_root, "reference")
    require_root(actual_data, actual_root, "actual")

    reference_boxes = boxes_from_tree(reference_data, reference_root, absolute=True)
    actual_boxes = boxes_from_tree(actual_data, actual_root, absolute=True)
    reference_nodes = nodes_from_tree(reference_data, reference_root)
    actual_nodes = nodes_from_tree(actual_data, actual_root)
    reference = {str(box.id): box for box in reference_boxes if box.id is not None}
    actual = {str(box.id): box for box in actual_boxes if box.id is not None}
    reference_names = {box.id: box.name for box in reference_boxes if box.id is not None}
    actual_names = {box.id: box.name for box in actual_boxes if box.id is not None}

    match_result = build_matches(
        list(reference),
        reference_names,
        list(actual),
        actual_names,
        reference_nodes,
        actual_nodes,
        reference_boxes,
        actual_boxes,
        id_map,
        getattr(args, "min_coverage", 0.8),
    )
    matches = match_result.map
    reference_graph = build_relationships(reference_boxes, args.alignment_tolerance)
    actual_graph = build_relationships(actual_boxes, args.alignment_tolerance)

    fidelity: Dict[str, Dict[str, Any]] = {
        "geometric": compare_geometric(reference, actual, matches, args.tolerance),
        "spatial": compare_spatial(
            reference_graph,
            actual_graph,
            matches,
            args.tolerance,
            args.alignment_tolerance,
        ),
        "structural": compare_structural(
            reference_boxes,
            actual_boxes,
            reference_nodes,
            actual_nodes,
            matches,
        ),
        "typography": compare_typography(
            reference_nodes,
            actual_nodes,
            matches,
            args.tolerance,
        ),
        "rendering": compare_rendering(
            reference_nodes,
            actual_nodes,
            matches,
        ),
        "responsive": compare_responsive(
            reference_nodes,
            actual_nodes,
            matches,
            args.tolerance,
        ),
        "visual": {
            "status": "not-computed",
            "note": "run figcraft_compare_design for pixel similarity",
        },
    }
    for name, domain in fidelity.items():
        if name != "visual":
            guard_domain(domain, match_result.coverage)

    return {
        "tool": "figma-to-figcraft-port spatial fidelity",
        "reference": str(args.reference),
        "actual": str(args.actual),
        "referenceRoot": reference_root,
        "actualRoot": actual_root,
        "matchedNodes": len(matches),
        "coverage": match_result.as_dict(),
        "summary": summarize(fidelity, match_result.coverage),
        "fidelity": fidelity,
    }


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reference", type=Path, required=True,
                        help="Figma context JSON or a normalized node tree")
    parser.add_argument("--actual", type=Path, required=True,
                        help="FigCraft inspect_document or design_context JSON")
    parser.add_argument("--id-map", type=Path,
                        help="JSON object mapping actual node ids to Figma node ids")
    parser.add_argument("--reference-root-id",
                        help="limit the Figma tree to this root id")
    parser.add_argument("--actual-root-id",
                        help="limit the FigCraft tree to this root id")
    parser.add_argument("--root-id",
                        help="deprecated: use the same root id for both trees")
    parser.add_argument("--tolerance", type=float, default=2.0,
                        help="pass limit for position, gap and padding deltas")
    parser.add_argument("--alignment-tolerance", type=float, default=1.0,
                        help="pass limit for alignment deltas")
    parser.add_argument("--min-coverage", type=float, default=0.8,
                        help="minimum matched ratio on both sides before pass is allowed")
    parser.add_argument("--out", type=Path, help="write JSON report to this path")
    args = parser.parse_args(argv)

    for path in (args.reference, args.actual):
        if not path.is_file():
            parser.error("not a file: %s" % path)
    if args.id_map and not args.id_map.is_file():
        parser.error("not a file: %s" % args.id_map)
    if not 0 < args.min_coverage <= 1:
        parser.error("--min-coverage must be greater than 0 and at most 1")

    try:
        report = build_report(args)
    except ValueError as error:
        parser.error(str(error))
    text = json.dumps(report, indent=2, ensure_ascii=False)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text + "\n", encoding="utf-8")
        print("wrote %s" % args.out)
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
