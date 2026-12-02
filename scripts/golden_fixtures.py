#!/usr/bin/env python3
"""Golden screenshot fixtures for the port quality gate.

The fixtures are deterministic Pillow renders of the failure modes that a
Figma-to-FigCraft port must survive. They are not real Figma exports; they
freeze the pixel-diff behaviour so regressions in the gate are detected
without needing the Figma MCP server or FigCraft desktop app.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pixel_diff

SCRIPTS = Path(__file__).resolve().parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from PIL import Image, ImageDraw, ImageFilter  # noqa: E402

CASES: List[Dict[str, Any]] = [
    {"id": "text-wrapping-font-fallback", "size": [320, 120],
     "expectations": {"maxChangedPercent": 0.0, "minSsim": 1.0}},
    {"id": "nested-frame-auto-layout", "size": [360, 160],
     "expectations": {"maxChangedPercent": 0.0, "minSsim": 1.0}},
    {"id": "svg-transform-stroke", "size": [280, 200],
     "expectations": {"maxChangedPercent": 0.0, "minSsim": 1.0}},
    {"id": "gradient-shadow-opacity", "size": [320, 200],
     "expectations": {"maxChangedPercent": 0.0, "minSsim": 1.0}},
    {"id": "overlap-paint-order", "size": [280, 180],
     "expectations": {"maxChangedPercent": 0.0, "minSsim": 1.0}},
    {"id": "viewport-800x600", "size": [800, 600],
     "expectations": {"maxChangedPercent": 0.0, "minSsim": 1.0}},
    {"id": "viewport-1280x800", "size": [1280, 800],
     "expectations": {"maxChangedPercent": 0.0, "minSsim": 1.0}},
]

FAMILY = "resource:figma-design-to-code"
BADGE = "badge:golden-pixel-diff-v2"


def _text_wrapping(size: Tuple[int, int]) -> Image.Image:
    image = Image.new("RGB", size, (255, 255, 255))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((12, 12, 308, 108), radius=12,
                           fill=(245, 245, 245), outline=(10, 10, 10), width=2)
    draw.text((24, 30), "Discard & Cancel", fill=(10, 10, 10))
    draw.text((24, 62), "Fallback Font", fill=(115, 115, 115))
    draw.rectangle((204, 30, 296, 46), fill=(240, 240, 240))
    draw.text((212, 34), "Auto width", fill=(10, 10, 10))
    return image


def _nested_frame(size: Tuple[int, int]) -> Image.Image:
    image = Image.new("RGB", size, (255, 255, 255))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((10, 10, 350, 150), radius=16,
                           fill=(250, 250, 250), outline=(200, 200, 200), width=2)
    for index in range(4):
        x = 24 + index * 80
        draw.rounded_rectangle((x, 32, x + 68, 128), radius=8,
                               fill=(240, 240, 240), outline=(160, 160, 160))
        draw.ellipse((x + 26, 52, x + 42, 68), fill=(93, 33, 182))
        draw.line((x + 10, 86, x + 58, 86), fill=(245, 245, 245), width=2)
        draw.text((x + 6, 98), f"Step {index + 1}", fill=(10, 10, 10))
    return image


def _svg_transform(size: Tuple[int, int]) -> Image.Image:
    image = Image.new("RGB", size, (255, 255, 255))
    draw = ImageDraw.Draw(image)
    points = [(60, 100), (90, 40), (140, 70), (180, 25), (220, 120)]
    draw.line(points, fill=(10, 10, 10), width=4, joint="curve")
    draw.ellipse((176, 21, 184, 29), fill=(240, 10, 10))
    draw.polygon([(40, 150), (80, 170), (120, 142), (90, 128)],
                 outline=(93, 33, 182))
    return image


def _gradient_shadow(size: Tuple[int, int]) -> Image.Image:
    image = Image.new("RGB", size, (255, 255, 255))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((40, 42, 280, 170), radius=16, fill=(0, 0, 0))
    shadow = image.filter(ImageFilter.GaussianBlur(3))
    image.paste(shadow, (0, 3))
    draw = ImageDraw.Draw(image)
    for y in range(40, 160):
        ratio = (y - 40) / 120
        colour = (int(93 + 100 * ratio), int(33 + 80 * ratio),
                  int(182 - 100 * ratio))
        draw.rectangle((40, y, 280, y), fill=colour)
    overlay = Image.new("RGBA", size, (0, 0, 0, 0))
    ImageDraw.Draw(overlay).rounded_rectangle((40, 40, 280, 160), radius=16,
                                              fill=(255, 255, 255, 128))
    return Image.alpha_composite(image.convert("RGBA"), overlay).convert("RGB")


def _overlap(size: Tuple[int, int]) -> Image.Image:
    image = Image.new("RGB", size, (255, 255, 255))
    draw = ImageDraw.Draw(image)
    draw.rectangle((30, 30, 150, 150), fill=(240, 240, 240))
    draw.rectangle((70, 70, 190, 190), fill=(162, 0, 29))
    draw.ellipse((120, 100, 160, 140), fill=(93, 33, 182))
    return image


def _viewport(size: Tuple[int, int]) -> Image.Image:
    image = Image.new("RGB", size, (255, 255, 255))
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 0, size[0] - 1, 48), fill=(245, 245, 245))
    draw.text((16, 16), "HR Information System", fill=(10, 10, 10))
    column = max(160, size[0] // 4)
    draw.rectangle((16, 72, column, size[1] - 16), outline=(220, 220, 220))
    draw.rectangle((column + 16, 72, size[0] - 16, 132), fill=(250, 250, 250),
                   outline=(220, 220, 220))
    for index in range(3):
        y = 152 + index * 64
        draw.rounded_rectangle((column + 16, y, size[0] - 16, y + 48), radius=8,
                               fill=(248, 248, 248), outline=(230, 230, 230))
        draw.text((column + 32, y + 14), f"Row {index + 1}", fill=(10, 10, 10))
    return image


RENDERERS = {
    "text-wrapping-font-fallback": _text_wrapping,
    "nested-frame-auto-layout": _nested_frame,
    "svg-transform-stroke": _svg_transform,
    "gradient-shadow-opacity": _gradient_shadow,
    "overlap-paint-order": _overlap,
    "viewport-800x600": _viewport,
    "viewport-1280x800": _viewport,
}


def case_by_id(case_id: str) -> Dict[str, Any]:
    for case in CASES:
        if case["id"] == case_id:
            return case
    raise ValueError(f"unknown golden fixture: {case_id}")


def paths_for(workdir: Path, case: Dict[str, Any]) -> Tuple[Path, Path]:
    slug = case["id"]
    return (workdir / f"golden-{slug}-reference.png",
            workdir / f"golden-{slug}-actual.png")


def render_case(workdir: Path, case: Dict[str, Any]) -> Dict[str, Any]:
    size = tuple(case["size"])
    image = RENDERERS[case["id"]](size)
    reference, actual = paths_for(workdir, case)
    image.save(reference)
    image.save(actual)
    return {"id": case["id"], "reference": reference.name,
            "actual": actual.name, "size": list(size),
            "expectations": case["expectations"]}


def generate(workdir: Path) -> Dict[str, Any]:
    workdir.mkdir(parents=True, exist_ok=True)
    cases = [render_case(workdir, case) for case in CASES]
    registry = {"version": 1, "badge": BADGE, "cases": cases}
    (workdir / "golden-manifest.json").write_text(
        json.dumps(registry, indent=2), encoding="utf-8")
    return registry


def load_manifest(workdir: Path, registry: Path | None = None) -> Dict[str, Any]:
    path = registry or workdir / "golden-manifest.json"
    if not path.exists():
        raise FileNotFoundError(str(path))
    return json.loads(path.read_text(encoding="utf-8"))


def check(workdir: Path, registry: Path | None = None) -> Dict[str, Any]:
    manifest = load_manifest(workdir, registry)
    expected = {case["id"]: case for case in manifest["cases"]}
    results: List[Dict[str, Any]] = []
    for case_id, expected_case in expected.items():
        reference, actual = paths_for(workdir, expected_case)
        failures: List[str] = []
        if not reference.exists():
            failures.append("reference missing")
        if not actual.exists():
            failures.append("actual missing")
        metrics: Dict[str, Any] = {}
        if not failures:
            try:
                result = pixel_diff.run(reference, actual)
            except ValueError as error:
                failures.append(f"sizeMismatch: {error}")
            else:
                metrics = result["metrics"]
                if result.get("status") != "pass":
                    failures.extend(result.get("failures", []))
                maximum = expected_case["expectations"]["maxChangedPercent"]
                minimum = expected_case["expectations"]["minSsim"]
                if metrics["changedPixelPercent"] > maximum:
                    failures.append("changedPixelPercent above gold")
                if metrics["ssim"] < minimum:
                    failures.append("ssim below gold")
        results.append({
            "id": case_id, "status": "fail" if failures else "pass",
            "failures": failures, "metrics": metrics,
        })
    status = "fail" if any(item["status"] == "fail" for item in results) else "pass"
    digest = hashlib.sha256(json.dumps(results, sort_keys=True).encode()).hexdigest()
    return {"status": status, "badge": manifest.get("badge", BADGE),
            "cases": results, "summary": {
                "total": len(results),
                "passed": sum(item["status"] == "pass" for item in results),
                "failed": sum(item["status"] == "fail" for item in results),
                "digest": digest,
            }}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--workdir", dest="workdir_global")
    subparsers = parser.add_subparsers(dest="command", required=True)
    for name in ("generate", "check"):
        subparser = subparsers.add_parser(name)
        subparser.add_argument("--workdir", dest="workdir_sub")
        if name == "check":
            subparser.add_argument("--registry")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    workdir_value = getattr(args, "workdir_sub", None) or args.workdir_global
    if not workdir_value:
        raise SystemExit("--workdir is required")
    workdir = Path(workdir_value).expanduser()
    if args.command == "generate":
        result = generate(workdir)
    else:
        result = check(workdir, Path(args.registry).expanduser()
                       if args.registry else None)
    print(json.dumps(result, indent=2))
    if args.command == "generate":
        return 0
    return 0 if result["status"] == "pass" else 1


if __name__ == "__main__":
    raise SystemExit(main())
