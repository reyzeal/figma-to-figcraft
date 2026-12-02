#!/usr/bin/env python3
"""Probe Figma reference and FigCraft export pixels using root coordinates.

This replaces the one-off PIL snippets written during render verification.
Root coordinates are the coordinates of build-spec geometry. The reference
image is scaled to the export with reference_width / target_width. The export
is assumed to be target_width unless --target-width says otherwise.
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path
from typing import Any


def load_images(ref_path: Path, built_path: Path) -> tuple[Any, Any]:
    try:
        from PIL import Image
    except ImportError as exc:
        raise SystemExit("Pillow is required for pixel_probe.py") from exc
    return Image.open(ref_path).convert("RGB"), Image.open(built_path).convert("RGB")


def parse_region(value: str) -> tuple[int, int, int, int]:
    parts = [int(part.strip()) for part in value.split(",")]
    if len(parts) != 4:
        raise SystemExit(f"region must be x0,y0,x1,y1, got {value!r}")
    return parts[0], parts[1], parts[2], parts[3]


def parse_points(value: str) -> list[tuple[int, int]]:
    points = []
    for token in value.split():
        parts = [int(part.strip()) for part in token.split(",")]
        if len(parts) != 2:
            raise SystemExit(f"point must be x,y, got {token!r}")
        points.append((parts[0], parts[1]))
    return points


def to_pixel(x: int, y: int, width: int, height: int, target_width: int) -> tuple[int, int]:
    scale = width / target_width
    px = max(0, min(width - 1, round(x * scale)))
    py = max(0, min(height - 1, round(y * scale)))
    return px, py


def get_pixel(image: Any, x: int, y: int, target_width: int) -> tuple[int, int, int]:
    return image.getpixel(to_pixel(x, y, image.width, image.height, target_width))


def matches(name: str, rgb: tuple[int, int, int], args: argparse.Namespace) -> bool:
    red, green, blue = rgb
    if name == "dark":
        return max(rgb) < args.threshold
    if name == "nonwhite":
        return min(rgb) < args.nonwhite
    if name == "gray":
        return max(rgb) - min(rgb) <= args.delta and args.gray_low <= red <= args.gray_high
    if name == "purple":
        return blue > red + args.delta and red > green + 10
    if name == "orange":
        return green > 120 and green > red * 1.3 and green > blue * 1.2
    if name == "colored":
        return max(rgb) - min(rgb) >= args.delta
    raise SystemExit(f"unknown predicate: {name}")


def image_cases(ref: Any, built: Any, args: argparse.Namespace) -> list[tuple[str, Any, float]]:
    ref_scale = args.scale_ref if args.scale_ref is not None else ref.width / args.target_width
    built_scale = built.width / args.target_width
    return [("reference", ref, ref_scale), ("built", built, built_scale)]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ref", required=True, help="Figma reference PNG")
    parser.add_argument("--built", required=True, help="FigCraft export PNG")
    parser.add_argument("--target-width", type=int, help="root frame width, defaults to built image width")
    parser.add_argument("--scale-ref", type=float, help="override reference image scale")
    parser.add_argument("--threshold", type=int, default=120, help="dark predicate cutoff")
    parser.add_argument("--nonwhite", type=int, default=253, help="nonwhite predicate cutoff")
    parser.add_argument("--delta", type=int, default=20, help="gray, purple and colored predicate delta")
    parser.add_argument("--gray-low", type=int, default=170)
    parser.add_argument("--gray-high", type=int, default=240)

    sub = parser.add_subparsers(dest="action", required=True)

    sample = sub.add_parser("sample", help="print pixel colors at root coordinates")
    sample.add_argument("--points", required=True, help="space separated x,y pairs, for example '10,20 30,40'")

    histogram = sub.add_parser("histogram", help="top colors in a root coordinate region")
    histogram.add_argument("--region", required=True)
    histogram.add_argument("--top", type=int, default=10)

    bbox = sub.add_parser("bbox", help="bounding box of matching root coordinates")
    bbox.add_argument("--region", required=True)
    bbox.add_argument("--predicate", default="dark")

    rows = sub.add_parser("rows", help="matching count for each root y row")
    rows.add_argument("--region", required=True)
    rows.add_argument("--predicate", default="dark")
    rows.add_argument("--min-count", type=int, default=1)

    grid = sub.add_parser("grid", help="coarse text grid of matches")
    grid.add_argument("--region", required=True)
    grid.add_argument("--predicate", default="dark")
    grid.add_argument("--step", type=int, default=4)

    args = parser.parse_args(argv)
    ref_path = Path(args.ref).resolve()
    built_path = Path(args.built).resolve()
    ref, built = load_images(ref_path, built_path)
    if args.target_width is None:
        args.target_width = built.width
    cases = image_cases(ref, built, args)
    result: dict[str, Any] = {
        "ref": str(ref_path),
        "built": str(built_path),
        "sizes": {"reference": ref.size, "built": built.size},
        "targetWidth": args.target_width,
    }

    if args.action == "sample":
        points = parse_points(args.points)
        result["points"] = [
            {
                "root": {"x": x, "y": y},
                "reference": get_pixel(ref, x, y, args.target_width),
                "built": get_pixel(built, x, y, args.target_width),
            }
            for x, y in points
        ]
    else:
        x0, y0, x1, y1 = parse_region(args.region)

        if args.action == "histogram":
            result["histograms"] = []
            for name, image, scale in cases:
                counter: Counter[tuple[int, int, int]] = Counter()
                for x in range(x0, x1):
                    for y in range(y0, y1):
                        counter[get_pixel(image, x, y, args.target_width)] += 1
                result["histograms"].append({
                    "image": name,
                    "top": [{"color": color, "count": count} for color, count in counter.most_common(args.top)],
                })

        elif args.action == "bbox":
            result["boxes"] = []
            for name, image, scale in cases:
                found = []
                for x in range(x0, x1):
                    for y in range(y0, y1):
                        if matches(args.predicate, get_pixel(image, x, y, args.target_width), args):
                            found.append((x, y))
                result["boxes"].append({
                    "image": name,
                    "count": len(found),
                    "bbox": [min(x for x, _ in found), min(y for _, y in found),
                             max(x for x, _ in found), max(y for _, y in found)] if found else None,
                })

        elif args.action == "rows":
            result["rows"] = []
            for name, image, scale in cases:
                rows_data = []
                for y in range(y0, y1):
                    count = sum(
                        1 for x in range(x0, x1)
                        if matches(args.predicate, get_pixel(image, x, y, args.target_width), args)
                    )
                    if count >= args.min_count:
                        rows_data.append({"y": y, "count": count})
                result["rows"].append({"image": name, "rows": rows_data})

        elif args.action == "grid":
            step = max(1, args.step)
            result["grids"] = []
            for name, image, scale in cases:
                lines = []
                for y in range(y0, y1, step):
                    line = "".join(
                        "#" if matches(args.predicate, get_pixel(image, x, y, args.target_width), args) else "."
                        for x in range(x0, x1, step)
                    )
                    lines.append(f"{y:5d} {line}")
                result["grids"].append({"image": name, "lines": lines})

    json.dump(result, sys.stdout, indent=2, ensure_ascii=False)
    print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
