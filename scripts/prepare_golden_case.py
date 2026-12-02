#!/usr/bin/env python3
"""Validate a real-world golden case and emit full-depth gate specs.

The case file stores user-supplied evidence, never generated placeholders:
Figma context JSON, reference PNG, FigCraft context JSON, actual PNG, an id
map, a golden-fixture workdir and one or more viewport widths.
"""

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from PIL import Image

THRESHOLD_KEYS = (
    "threshold",
    "minCoverage",
    "maxChangedPercent",
    "reviewChangedPercent",
    "positionTolerance",
    "sizeTolerance",
    "maxPixelChangedPercent",
    "minSsim",
    "maxMae",
    "maxRmse",
)


def load_json(path: Path) -> Dict[str, Any]:
    with path.open(encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise ValueError(f"{path} must contain a JSON object")
    return data


def resolve(case_dir: Path, value: str) -> Path:
    path = Path(value)
    return path if path.is_absolute() else (case_dir / path).resolve()


def image_width(path: Path) -> int:
    with Image.open(path) as image:
        return int(image.width)


def validate(case: Dict[str, Any], case_dir: Path) -> Tuple[Dict[str, Any], List[str]]:
    errors: List[str] = []
    for key in ("name", "fileKey", "nodeId", "viewportWidth", "density",
                "figmaContext", "referenceImage", "figcraftContext",
                "actualImage", "referenceRootId", "actualRootId",
                "goldenWorkdir"):
        if key not in case or case[key] in ("", None):
            errors.append(f"missing required field: {key}")

    try:
        width = float(case["viewportWidth"])
        density = float(case["density"])
        if width <= 0 or density <= 0:
            raise ValueError
    except (KeyError, TypeError, ValueError):
        errors.append("viewportWidth and density must be positive numbers")
        width, density = 0.0, 0.0

    paths = {}
    for key in ("figmaContext", "referenceImage", "figcraftContext",
                "actualImage", "goldenWorkdir", "idMap"):
        value = case.get(key)
        if isinstance(value, str) and value:
            path = resolve(case_dir, value)
            paths[key] = path
            if not path.exists():
                errors.append(f"{key} not found: {path}")

    id_map = case.get("idMap")
    if isinstance(id_map, str) and id_map and paths.get("idMap"):
        if paths["idMap"].is_file():
            id_map = load_json(paths["idMap"])
        else:
            id_map = None
    if id_map is not None and not isinstance(id_map, dict):
        errors.append("idMap must be a JSON object or a path to one")
        id_map = None

    expected = round(width * density)
    for path_key in ("referenceImage", "actualImage"):
        path = paths.get(path_key)
        if path and path.is_file():
            actual = image_width(path)
            if abs(actual - expected) > 1:
                errors.append(
                    f"{path_key} width {actual} does not match "
                    f"viewportWidth * density {expected}"
                )

    viewports = case.get("viewports") or [{
        "name": f"{int(width)}w" if width.is_integer() else f"{width}w",
        "width": case.get("viewportWidth"),
        "density": case.get("density"),
        "reference": case.get("referenceImage"),
        "actual": case.get("actualImage"),
    }]
    if not isinstance(viewports, list) or not viewports:
        errors.append("viewports must be a non-empty list")
        viewports = []

    resolved_viewports = []
    for index, viewport in enumerate(viewports):
        if not isinstance(viewport, dict):
            errors.append(f"viewports[{index}] must be an object")
            continue
        item = dict(viewport)
        item.setdefault("density", case.get("density"))
        item.setdefault("reference", case.get("referenceImage"))
        item.setdefault("actual", case.get("actualImage"))
        if "name" not in item:
            item["name"] = f"viewport-{index + 1}"
        try:
            vp_width = float(item["width"])
            vp_density = float(item["density"])
        except (KeyError, TypeError, ValueError):
            errors.append(f"viewports[{index}] needs numeric width and density")
            continue
        for image_key in ("reference", "actual"):
            value = item.get(image_key)
            if not value:
                errors.append(f"viewports[{index}] missing {image_key}")
                continue
            path = resolve(case_dir, str(value))
            if not path.is_file():
                errors.append(f"viewports[{index}] {image_key} not found: {path}")
                continue
            actual = image_width(path)
            expected_pixels = round(vp_width * vp_density)
            if abs(actual - expected_pixels) > 1:
                errors.append(
                    f"viewports[{index}] {image_key} width {actual} does not "
                    f"match width * density {expected_pixels}"
                )
        resolved_viewports.append(item)

    thresholds = case.get("thresholds") or {}
    if not isinstance(thresholds, dict):
        errors.append("thresholds must be a JSON object")
        thresholds = {}
    for key in thresholds:
        if key not in THRESHOLD_KEYS:
            errors.append(f"unknown threshold: {key}")

    resolved = {
        "figmaContext": str(paths.get("figmaContext", "")),
        "referenceImage": str(paths.get("referenceImage", "")),
        "figcraftContext": str(paths.get("figcraftContext", "")),
        "actualImage": str(paths.get("actualImage", "")),
        "goldenWorkdir": str(paths.get("goldenWorkdir", "")),
        "idMap": str(paths.get("idMap", "")) if paths.get("idMap") else "",
    }
    return {
        "case": case,
        "caseDir": str(case_dir),
        "paths": resolved,
        "idMap": id_map,
        "viewports": resolved_viewports,
        "thresholds": thresholds,
        "errors": errors,
    }, errors


def build_specs(validated: Dict[str, Any], workdir: Path) -> Dict[str, Any]:
    case = validated["case"]
    paths = validated["paths"]
    density = float(case["density"])
    thresholds = validated["thresholds"]
    hierarchical = {
        "referenceContext": paths["figmaContext"],
        "actualContext": paths["figcraftContext"],
        "referenceImage": paths["referenceImage"],
        "actualImage": paths["actualImage"],
        "referenceRootId": str(case["referenceRootId"]),
        "actualRootId": str(case["actualRootId"]),
        "density": density,
        "referenceCoords": case.get("referenceCoords", "raw"),
        "actualCoords": case.get("actualCoords", "raw"),
        "idMap": validated["idMap"],
    }
    for key in ("threshold", "minCoverage", "maxChangedPercent",
                "reviewChangedPercent", "positionTolerance", "sizeTolerance"):
        if key in thresholds:
            hierarchical[key] = thresholds[key]

    viewports = []
    for item in validated["viewports"]:
        viewport = dict(item)
        for image_key in ("reference", "actual"):
            value = str(viewport.get(image_key, ""))
            if value:
                viewport[image_key] = str(resolve(
                    Path(validated["caseDir"]), value
                ))
        viewports.append(viewport)
    viewport = {"viewports": viewports}
    for key in ("threshold", "grid", "maxChangedPercent", "minSsim",
                "maxMae", "maxRmse", "maxChangedStep", "maxSsimDrop"):
        if key in thresholds:
            viewport[key] = thresholds[key]

    auto_diff_args = [
        "--level", "AUTO",
        "--workdir", str(workdir),
        "--reference-image", paths["referenceImage"],
        "--actual-image", paths["actualImage"],
        "--density", str(density),
        "--pixel-threshold", str(thresholds.get("pixelThreshold", 8.0)),
        "--gate-threshold", str(thresholds.get("maxPixelChangedPercent", 5.0)),
        "--run-id", "final",
    ]
    if validated["idMap"] is not None:
        auto_diff_args += ["--id-map", "ID_MAP"]

    return {
        "hierarchical": hierarchical,
        "viewport": viewport,
        "autoDiffArgs": auto_diff_args,
    }


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2, sort_keys=True)
        handle.write("\n")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", required=True, help="real-world case JSON")
    parser.add_argument("--out", required=True, help="generated spec directory")
    parser.add_argument("--workdir", help="auto_diff workdir; defaults to case dir")
    parser.add_argument("--out-report", help="defaults to <out>/prepared.json")
    args = parser.parse_args(argv)

    case_path = Path(args.case).resolve()
    if not case_path.is_file():
        print(json.dumps({"status": "fail", "errors": [
            f"case file not found: {case_path}"
        ]}, indent=2))
        return 1
    case_dir = case_path.parent
    try:
        case = load_json(case_path)
        validated, errors = validate(case, case_dir)
    except (OSError, ValueError, json.JSONDecodeError) as error:
        print(json.dumps({"status": "fail", "errors": [str(error)]}, indent=2))
        return 1
    if errors:
        print(json.dumps({"status": "fail", "errors": errors}, indent=2))
        return 1

    out = Path(args.out).resolve()
    workdir = Path(args.workdir).resolve() if args.workdir else case_dir
    specs = build_specs(validated, workdir)
    hierarchical_path = out / "hierarchical.json"
    viewport_path = out / "viewport.json"
    id_map_path = out / "id-map.json"
    write_json(hierarchical_path, specs["hierarchical"])
    write_json(viewport_path, specs["viewport"])
    if validated["idMap"] is not None:
        write_json(id_map_path, validated["idMap"])
    args_list = [
        str(viewport_path) if item == "VIEWPORT_SPEC" else
        str(hierarchical_path) if item == "HIERARCHICAL_SPEC" else
        str(id_map_path) if item == "ID_MAP" else item
        for item in specs["autoDiffArgs"]
    ]
    report = {
        "status": "ready",
        "name": case.get("name"),
        "fileKey": case.get("fileKey"),
        "nodeId": case.get("nodeId"),
        "caseDir": str(case_dir),
        "outputs": {
            "hierarchical": str(hierarchical_path),
            "viewport": str(viewport_path),
            "idMap": str(id_map_path) if validated["idMap"] is not None else "",
        },
        "autoDiffCommand": [sys.executable, str(Path(__file__).with_name(
            "auto_diff.py")), *args_list],
    }
    report_path = Path(args.out_report).resolve() if args.out_report else out / "prepared.json"
    write_json(report_path, report)
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
