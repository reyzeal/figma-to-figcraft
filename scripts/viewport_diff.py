#!/usr/bin/env python3
"""Compare reference/actual screenshots across multiple viewport widths.

A single-width pixel diff cannot find a responsive regression. This tool runs
the same pixel-diff metrics at every declared width, validates the declared
density against the raster width, and flags drift between adjacent widths.

Spec format:

    {
      "viewports": [
        {
          "name": "800w",
          "width": 800,
          "density": 0.8,
          "reference": "work/figma-800.png",
          "actual": "work/figcraft-800.png"
        },
        {
          "name": "1280w",
          "width": 1280,
          "density": 0.8,
          "reference": "work/figma-1280.png",
          "actual": "work/figcraft-1280.png",
          "maxChangedPercent": 5,
          "minSsim": 0.9
        }
      ]
    }

Relative paths are resolved against the spec file. Optional per-viewport
`roi`, `threshold`, `grid`, `maxChangedPercent`, `minSsim`, `maxMae` and
`maxRmse` override the CLI defaults.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
from pixel_diff import run as pixel_run  # noqa: E402

KEYS = ("roi", "threshold", "grid", "maxChangedPercent", "minSsim",
        "maxMae", "maxRmse")


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def parse_roi(value: Any) -> Optional[tuple]:
    if value is None:
        return None
    if isinstance(value, list) and len(value) == 4:
        return tuple(int(part) for part in value)
    if isinstance(value, str):
        return tuple(int(part) for part in value.split(","))
    raise ValueError("roi must be X0,Y0,X1,Y1")


def viewport_option(entry: Dict[str, Any], name: str, default: Any) -> Any:
    value = entry.get(name, default)
    if name == "roi":
        return parse_roi(value)
    return value


def check_width(entry: Dict[str, Any], reference: Path, actual: Path,
                density: float, tolerance: float) -> List[str]:
    failures: List[str] = []
    width = float(entry["width"])
    expected = width * density
    for label, path in (("reference", reference), ("actual", actual)):
        try:
            from PIL import Image
            with Image.open(path) as image:
                raster_width = image.width
        except Exception as exc:  # unreadable or missing image
            failures.append(f"{label} image unreadable: {exc}")
            continue
        if abs(raster_width - expected) > tolerance:
            failures.append(
                f"{label} width {raster_width} != {width:g} * {density:g}"
                f" = {expected:g}"
            )
    return failures


def compare_spec(spec: Dict[str, Any], spec_dir: Path,
                 args: argparse.Namespace) -> Dict[str, Any]:
    entries = spec.get("viewports")
    if not isinstance(entries, list) or not entries:
        raise ValueError("spec must contain a non-empty 'viewports' array")
    results: List[Dict[str, Any]] = []
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise ValueError(f"viewports[{index}] must be an object")
        for key in ("name", "width", "reference", "actual"):
            if key not in entry:
                raise ValueError(f"viewports[{index}] missing {key}")
        width = float(entry["width"])
        if width <= 0:
            raise ValueError(f"viewports[{index}].width must be positive")
        density = float(entry.get("density", args.density))
        if density <= 0:
            raise ValueError(f"viewports[{index}].density must be positive")
        reference = Path(entry["reference"])
        actual = Path(entry["actual"])
        if not reference.is_absolute():
            reference = spec_dir / reference
        if not actual.is_absolute():
            actual = spec_dir / actual
        failures = check_width(entry, reference, actual, density,
                               args.width_tolerance)
        report = None
        if not failures:
            try:
                report = pixel_run(
                    reference.resolve(), actual.resolve(),
                    roi=viewport_option(entry, "roi", None),
                    threshold=float(viewport_option(entry, "threshold",
                                                    args.threshold)),
                    grid=int(viewport_option(entry, "grid", args.grid)),
                    normalize="error",
                    heatmap=(spec_dir / f"{entry['name']}-heatmap.png").resolve()
                    if args.heatmaps else None,
                    max_changed_percent=viewport_option(
                        entry, "maxChangedPercent", args.max_changed_percent),
                    min_ssim=viewport_option(entry, "minSsim", args.min_ssim),
                    max_mae=viewport_option(entry, "maxMae", args.max_mae),
                    max_rmse=viewport_option(entry, "maxRmse", args.max_rmse),
                )
                failures.extend(report["failures"])
            except Exception as exc:
                failures.append(f"pixel diff failed: {type(exc).__name__}: {exc}")
        metrics = report["metrics"] if report else {}
        results.append({
            "name": str(entry["name"]),
            "width": width,
            "density": density,
            "reference": str(reference.resolve()),
            "actual": str(actual.resolve()),
            "status": "fail" if failures else "pass",
            "failures": failures,
            "metrics": metrics,
            "topRegions": report["topRegions"] if report else [],
            "heatmap": report["heatmap"] if report else None,
        })

    ordered = sorted(results, key=lambda item: item["width"])
    drifts: List[Dict[str, Any]] = []
    for previous, current in zip(ordered, ordered[1:]):
        if not previous["metrics"] or not current["metrics"]:
            continue
        changed_step = (current["metrics"]["changedPixelPercent"]
                        - previous["metrics"]["changedPixelPercent"])
        ssim_step = previous["metrics"]["ssim"] - current["metrics"]["ssim"]
        reasons = []
        if changed_step > args.max_changed_step:
            reasons.append(
                f"changedPixelPercent rose {changed_step:.3f} from"
                f" {previous['name']} to {current['name']}"
            )
        if ssim_step > args.max_ssim_drop:
            reasons.append(
                f"ssim fell {ssim_step:.4f} from"
                f" {previous['name']} to {current['name']}"
            )
        if reasons:
            drifts.append({"from": previous["name"], "to": current["name"],
                           "reasons": reasons})
    if drifts:
        for drift in drifts:
            for result in results:
                if result["name"] == drift["to"]:
                    result["status"] = "fail"
                    result["failures"].extend(drift["reasons"])

    failures = [f"{item['name']}: {reason}" for item in results
                for reason in item["failures"]]
    return {
        "status": "fail" if failures else "pass",
        "failures": failures,
        "viewports": results,
        "drifts": drifts,
        "worst": max(results, key=lambda item: item["metrics"].get(
            "changedPixelPercent", -1))["name"] if results else None,
        "checkedAt": now(),
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--spec", required=True, type=Path,
                        help="JSON viewport specification")
    parser.add_argument("--out", type=Path, help="write the JSON report here")
    parser.add_argument("--density", type=float, default=1.0,
                        help="default reference pixels per design unit")
    parser.add_argument("--width-tolerance", type=float, default=1.0)
    parser.add_argument("--threshold", type=float, default=8.0)
    parser.add_argument("--grid", type=int, default=3)
    parser.add_argument("--max-changed-percent", type=float)
    parser.add_argument("--min-ssim", type=float)
    parser.add_argument("--max-mae", type=float)
    parser.add_argument("--max-rmse", type=float)
    parser.add_argument("--max-changed-step", type=float, default=3.0,
                        help="allowed changedPixelPercent rise between widths")
    parser.add_argument("--max-ssim-drop", type=float, default=0.05,
                        help="allowed SSIM fall between widths")
    parser.add_argument("--heatmaps", action="store_true",
                        help="write a heatmap per viewport next to the spec")
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        spec = json.loads(args.spec.read_text(encoding="utf-8"))
        report = compare_spec(spec, args.spec.resolve().parent, args)
    except Exception as exc:
        print(json.dumps({"status": "error",
                          "error": f"{type(exc).__name__}: {exc}"}, indent=2))
        return 1
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=2))
    return 0 if report["status"] == "pass" else 1


if __name__ == "__main__":
    sys.exit(main())
