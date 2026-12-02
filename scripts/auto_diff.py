#!/usr/bin/env python3
"""Run hierarchical pixel gates from L1 down to the deepest needed level."""

import argparse
import json
from pathlib import Path
from types import SimpleNamespace

from build_hierarchy import build as build_hierarchy
from geometry_preflight import run as run_preflight
from hierarchical_pixel_gates import level_labels, parse_depth_cap, parse_level, run_gates


def load_figma_map(workdir: Path) -> dict:
    path = workdir / "figma-map.json"
    if not path.is_file():
        return {}
    with path.open(encoding="utf-8") as handle:
        return json.load(handle)


def needs_tree(args: argparse.Namespace) -> bool:
    requested, depth = parse_level(args.level)
    cap = parse_depth_cap(getattr(args, "max_depth", None))
    if requested == "AUTO" and cap == 1:
        return False
    return requested == "AUTO" or (depth or 1) > 1 or (cap or 1) > 1


def resolve_inputs(args: argparse.Namespace, workdir: Path, mapping: dict) -> dict:
    source = mapping.get("source") or {}
    reference_default = mapping.get("files", {}).get("reference") or "reference.png"
    reference = Path(args.reference_image).resolve() if args.reference_image else (workdir / reference_default).resolve()
    actual = Path(args.actual_image).resolve() if args.actual_image else (workdir / "figcraft.png").resolve()
    if not actual.is_file() and (workdir / "figcraft-1024.png").is_file():
        actual = (workdir / "figcraft-1024.png").resolve()

    density = args.density if args.density is not None else float(mapping.get("density") or 1.0)
    root_id = args.root_id or source.get("nodeId") or ""
    missing = []
    if not reference.is_file():
        missing.append(str(reference))
    if not actual.is_file():
        missing.append(str(actual))

    explicit_tree = None
    if needs_tree(args):
        tree_paths = [args.reference_tree, args.actual_tree, args.id_map]
        if all(tree_paths):
            explicit_tree = {
                "referenceTree": str(Path(args.reference_tree).resolve()),
                "actualTree": str(Path(args.actual_tree).resolve()),
                "idMap": str(Path(args.id_map).resolve()),
            }
            for path in tree_paths:
                if not Path(path).is_file():
                    missing.append(str(Path(path).resolve()))
        else:
            for name in ("figma-map.json", "figcraft-context.json", "build-result.json"):
                if not (workdir / name).is_file():
                    missing.append(str(workdir / name))
            if not root_id:
                missing.append("--root-id or figma-map.json:source.nodeId")

    return {
        "reference": reference,
        "actual": actual,
        "density": density,
        "rootId": root_id,
        "missing": missing,
        "explicitTree": explicit_tree,
    }


def write_report(path: Path, report: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workdir", required=True, type=Path)
    parser.add_argument("--level", default="AUTO",
                        help="L1, L2, ... LN or AUTO (default, scan to leaves)")
    parser.add_argument("--max-depth", type=parse_depth_cap,
                        help="cap the deepest LN even when --level is AUTO")
    parser.add_argument("--reference-image", type=Path)
    parser.add_argument("--actual-image", type=Path)
    parser.add_argument("--reference-tree", type=Path,
                        help="flat Figma hierarchy JSON; generated when omitted below L1")
    parser.add_argument("--actual-tree", type=Path,
                        help="flat FigCraft hierarchy JSON; generated when omitted below L1")
    parser.add_argument("--id-map", type=Path,
                        help="Figma ref to FigCraft id map; generated when omitted below L1")
    parser.add_argument("--root-id")
    parser.add_argument("--density", type=float)
    parser.add_argument("--pixel-threshold", type=float, default=8.0)
    parser.add_argument("--gate-threshold", type=float, default=5.0)
    parser.add_argument("--geometry-tolerance", type=float, default=0.75)
    parser.add_argument("--skip-preflight", action="store_true",
                        help="skip metadata geometry/fill/asset preflight (diagnosis only)")
    parser.add_argument("--no-heatmaps", dest="heatmaps", action="store_false")
    parser.add_argument("--run-id")
    parser.add_argument("--out", type=Path)
    parser.set_defaults(heatmaps=True)
    args = parser.parse_args()

    workdir = args.workdir.resolve()
    mapping = load_figma_map(workdir)
    inputs = resolve_inputs(args, workdir, mapping)
    output_dir = (workdir / "auto-diff" / (args.run_id or args.level.lower())).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)

    requested_level, requested_depth = parse_level(args.level)
    cap = parse_depth_cap(args.max_depth)
    initial_depth = 1 if requested_level == "AUTO" else (requested_depth or 1)
    if cap is not None and requested_level != "AUTO":
        initial_depth = min(initial_depth, cap)
    report: dict = {
        "workdir": str(workdir),
        "level": args.level,
        "requestedLevel": requested_level,
        "maxDepth": cap if requested_level == "AUTO" and cap else initial_depth,
        "runId": args.run_id,
        "status": "fail",
        "gates": {level: "not-run" for level in level_labels(initial_depth)},
        "failures": [],
        "missingInputs": inputs["missing"],
        "thresholds": {
            "pixelThreshold": args.pixel_threshold,
            "gateChangedPercent": args.gate_threshold,
            "density": inputs["density"],
            "geometryTolerance": args.geometry_tolerance,
        },
        "preflight": {"status": "not-run"},
        "evidence": {},
    }

    if inputs["missing"]:
        report["failures"] = [f"missing input: {path}" for path in inputs["missing"]]
    else:
        if not args.skip_preflight:
            preflight = run_preflight(SimpleNamespace(
                figma_map=workdir / "figma-map.json",
                figcraft_context=workdir / "figcraft-context.json",
                build_result=workdir / "build-result.json",
                build_spec=workdir / "build-spec.json",
                plan=workdir / "figcraft-plan.json",
                asset_map=workdir / "asset-map.json",
                asset_placement=workdir / "asset-placement.json",
                out=output_dir / "geometry-preflight.json",
                tolerance=args.geometry_tolerance,
            ))
            report["preflight"] = {
                "status": preflight["status"],
                "failures": preflight["failures"],
                "checked": preflight["checked"],
                "report": str(output_dir / "geometry-preflight.json"),
            }
            if preflight["status"] == "fail":
                report["failures"].extend(
                    f"preflight: {failure}" for failure in preflight["failures"][:20])

        prepared = inputs["explicitTree"] or {}
        if report["failures"]:
            pass
        elif needs_tree(args) and not prepared:
            prep_args = SimpleNamespace(
                workdir=str(workdir),
                out_dir=str(output_dir),
                root_id=inputs["rootId"],
                build_result=None,
                reference_image=str(inputs["reference"]),
                actual_image=str(inputs["actual"]),
                density=inputs["density"],
            )
            try:
                prepared = build_hierarchy(prep_args)
            except (OSError, ValueError, KeyError) as exc:
                report["failures"] = [f"hierarchy preparation failed: {exc}"]

        if not report["failures"]:
            gate_args = SimpleNamespace(
                level=args.level,
                out_dir=str(output_dir),
                reference_image=str(inputs["reference"]),
                actual_image=str(prepared.get("actualImage") or inputs["actual"]),
                reference_tree=prepared.get("referenceTree"),
                actual_tree=prepared.get("actualTree"),
                id_map=prepared.get("idMap"),
                root_id=inputs["rootId"],
                actual_root_id=prepared.get("actualRootId"),
                max_depth=args.max_depth,
                density=inputs["density"],
                pixel_threshold=args.pixel_threshold,
                gate_threshold=args.gate_threshold,
                heatmaps=args.heatmaps,
            )
            try:
                details = run_gates(gate_args)
            except (OSError, ValueError, KeyError) as exc:
                report["failures"] = [f"pixel gates failed: {exc}"]
            else:
                report["status"] = details["status"]
                report["maxDepth"] = details["maxDepth"]
                report["gates"] = details["gates"]
                report["failures"] = details["failures"]
                report["deepestFailures"] = details["deepestFailures"]
                report["evidence"] = {
                    "detail": details["evidence"],
                    "heatmaps": str(output_dir / "heatmaps") if args.heatmaps else None,
                    "referenceImage": details["images"]["reference"],
                    "actualImage": details["images"]["actual"],
                    "referenceTree": details["trees"]["reference"],
                    "actualTree": details["trees"]["actual"],
                    "idMap": details["trees"]["idMap"],
                }

    report_path = args.out.resolve() if args.out else output_dir / "report.json"
    write_report(report_path, report)
    print(json.dumps({
        "status": report["status"],
        "level": args.level,
        "maxDepth": report["maxDepth"],
        "gates": report["gates"],
        "failures": report["failures"][:5],
        "report": str(report_path),
    }, indent=2))
    return 0 if report["status"] == "pass" else 1


if __name__ == "__main__":
    raise SystemExit(main())
