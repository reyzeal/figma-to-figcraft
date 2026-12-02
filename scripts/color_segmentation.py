#!/usr/bin/env python3
"""Measure dominant colour segments and their shift between two images.

Reports quantised colour regions, matched shifts, and an optional segmentation
heatmap. The result is diagnostic evidence for pixel-diff failures, not a
structural equivalence claim.
"""

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

try:
    import numpy as np
    from PIL import Image
except ImportError as exc:  # pragma: no cover
    sys.exit("Missing dependency: %s. Install pillow and numpy." % exc.name)

from pixel_diff import load_pair, parse_roi


def rounded(value: float, digits: int = 4) -> float:
    return round(float(value), digits)


def quantize(image, bins: int) -> Tuple[np.ndarray, np.ndarray, np.ndarray, List[Dict[str, Any]]]:
    arr = np.asarray(image.convert("RGB"), dtype=np.uint16)
    step = max(1, 256 // max(1, bins))
    q = np.clip((arr // step) * step + step // 2, 0, 255).astype(np.uint8)
    flat = q.reshape(-1, 3)
    keys, inverse, counts = np.unique(
        flat, axis=0, return_inverse=True, return_counts=True
    )
    inverse = inverse.reshape(arr.shape[:2])
    order = sorted(
        range(len(keys)),
        key=lambda i: (-int(counts[i]), int(keys[i][0]), int(keys[i][1]), int(keys[i][2])),
    )
    rank = np.empty(len(keys), dtype=np.int32)
    rank[order] = np.arange(len(keys), dtype=np.int32)
    inverse_sorted = rank[inverse]
    centers = np.asarray([keys[i] for i in order], dtype=np.float64)
    counts_sorted = counts[order].astype(np.float64)
    total = arr.shape[0] * arr.shape[1]
    segments: List[Dict[str, Any]] = []

    for segment_id, old_index in enumerate(order):
        ys, xs = np.nonzero(inverse == old_index)
        color = [int(value) for value in keys[old_index]]
        segments.append(
            {
                "id": segment_id,
                "rgb": color,
                "hex": "#%02X%02X%02X" % tuple(color),
                "pixels": int(counts[old_index]),
                "percent": rounded(100.0 * counts[old_index] / total),
                "bbox": [int(xs.min()), int(ys.min()), int(xs.max() + 1), int(ys.max() + 1)],
                "centroid": [rounded(xs.mean(), 2), rounded(ys.mean(), 2)],
            }
        )

    return centers, counts_sorted, inverse_sorted, segments


def nearest(centers: np.ndarray, color: np.ndarray) -> Tuple[int, float]:
    distances = np.linalg.norm(centers - color, axis=1)
    index = int(np.argmin(distances))
    return index, float(distances[index])


def segmentation_report(
    reference,
    actual,
    bins: int,
    color_delta: float,
    top: int,
    heatmap_path: Optional[Path],
) -> Dict[str, Any]:
    ref_centers, ref_counts, ref_inverse, ref_segments = quantize(reference, bins)
    act_centers, act_counts, act_inverse, act_segments = quantize(actual, bins)
    total = reference.width * reference.height

    ref_to_act = [nearest(act_centers, color) for color in ref_centers]
    act_to_ref = [nearest(ref_centers, color) for color in act_centers]
    ref_matched = [distance <= color_delta for _, distance in ref_to_act]
    act_matched = [distance <= color_delta for _, distance in act_to_ref]

    ref_unmatched_percent = sum(
        100.0 * ref_counts[i] / total for i, matched in enumerate(ref_matched) if not matched
    )
    act_unmatched_percent = sum(
        100.0 * act_counts[i] / total for i, matched in enumerate(act_matched) if not matched
    )
    matched_shift = 0.0
    shifts: List[Dict[str, Any]] = []

    for i, (index, distance) in enumerate(ref_to_act):
        if not ref_matched[i]:
            continue
        ref_percent = 100.0 * ref_counts[i] / total
        act_percent = 100.0 * act_counts[index] / total
        delta = abs(ref_percent - act_percent)
        matched_shift += delta
        shifts.append(
            {
                "color": ref_segments[i]["hex"],
                "side": "reference",
                "referencePercent": rounded(ref_percent),
                "actualPercent": rounded(act_percent),
                "shiftPercent": rounded(delta),
                "colorDistance": rounded(distance, 2),
            }
        )

    for i, (index, distance) in enumerate(act_to_ref):
        if not act_matched[i]:
            continue
        act_percent = 100.0 * act_counts[i] / total
        ref_percent = 100.0 * ref_counts[index] / total
        delta = abs(act_percent - ref_percent)
        if any(
            item["color"] == act_segments[i]["hex"]
            and item["side"] == "reference"
            for item in shifts
        ):
            continue
        shifts.append(
            {
                "color": act_segments[i]["hex"],
                "side": "actual",
                "referencePercent": rounded(ref_percent),
                "actualPercent": rounded(act_percent),
                "shiftPercent": rounded(delta),
                "colorDistance": rounded(distance, 2),
            }
        )

    for i, matched in enumerate(ref_matched):
        if matched:
            continue
        shifts.append(
            {
                "color": ref_segments[i]["hex"],
                "side": "reference-only",
                "referencePercent": rounded(100.0 * ref_counts[i] / total),
                "actualPercent": 0.0,
                "shiftPercent": rounded(100.0 * ref_counts[i] / total),
                "colorDistance": rounded(ref_to_act[i][1], 2),
            }
        )

    for i, matched in enumerate(act_matched):
        if matched:
            continue
        shifts.append(
            {
                "color": act_segments[i]["hex"],
                "side": "actual-only",
                "referencePercent": 0.0,
                "actualPercent": rounded(100.0 * act_counts[i] / total),
                "shiftPercent": rounded(100.0 * act_counts[i] / total),
                "colorDistance": rounded(act_to_ref[i][1], 2),
            }
        )

    shifts.sort(key=lambda item: item["shiftPercent"], reverse=True)
    changed = 0.5 * (ref_unmatched_percent + act_unmatched_percent + matched_shift)

    if heatmap_path is not None:
        ref_bad = np.asarray([not matched for matched in ref_matched], dtype=bool)
        act_bad = np.asarray([not matched for matched in act_matched], dtype=bool)
        ref_mask = ref_bad[ref_inverse]
        act_mask = act_bad[act_inverse]
        out = np.zeros((*ref_mask.shape, 3), dtype=np.uint8)
        out[ref_mask & ~act_mask] = [255, 0, 0]
        out[act_mask & ~ref_mask] = [0, 180, 0]
        out[ref_mask & act_mask] = [255, 180, 0]
        out[~ref_mask & ~act_mask] = [40, 40, 40]
        heatmap_path.parent.mkdir(parents=True, exist_ok=True)
        Image.fromarray(out, "RGB").save(heatmap_path)

    return {
        "segmentationChangedPercent": rounded(changed),
        "referenceOnlyPercent": rounded(ref_unmatched_percent),
        "actualOnlyPercent": rounded(act_unmatched_percent),
        "matchedShiftPercent": rounded(matched_shift),
        "referenceSegments": ref_segments[:top],
        "actualSegments": act_segments[:top],
        "largestShifts": shifts[:top],
        "heatmap": str(heatmap_path) if heatmap_path is not None else None,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reference", required=True, type=Path)
    parser.add_argument("--actual", required=True, type=Path)
    parser.add_argument("--bins", type=int, default=8)
    parser.add_argument("--color-delta", type=float, default=24.0)
    parser.add_argument("--roi")
    parser.add_argument("--normalize", choices=("error", "crop", "resize"), default="error")
    parser.add_argument("--top", type=int, default=12)
    parser.add_argument("--max-shift", type=float)
    parser.add_argument("--heatmap", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if args.bins < 1 or args.bins > 256:
        raise SystemExit("--bins must be between 1 and 256")
    if args.top < 1:
        raise SystemExit("--top must be at least 1")

    reference, actual, normalization = load_pair(
        args.reference, args.actual, args.normalize
    )
    analyzed_size = reference.size
    if args.roi:
        roi = parse_roi(args.roi, reference.size)
        if roi[2] > reference.width or roi[3] > reference.height:
            raise SystemExit("roi is outside the reference image")
        reference = reference.crop(roi)
        actual = actual.crop(roi)

    details = segmentation_report(
        reference,
        actual,
        args.bins,
        args.color_delta,
        args.top,
        args.heatmap,
    )
    status = "info"
    if args.max_shift is not None:
        status = "pass" if details["segmentationChangedPercent"] <= args.max_shift else "fail"

    report = {
        "schemaVersion": 1,
        "status": status,
        "reference": str(args.reference),
        "actual": str(args.actual),
        "analyzedSize": list(analyzed_size),
        "roi": args.roi,
        "normalize": normalization,
        "bins": args.bins,
        "colorDelta": args.color_delta,
        "thresholds": {"maxShift": args.max_shift},
        **details,
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    print(
        json.dumps(
            {
                "status": report["status"],
                "segmentationChangedPercent": report["segmentationChangedPercent"],
                "referenceOnlyPercent": report["referenceOnlyPercent"],
                "actualOnlyPercent": report["actualOnlyPercent"],
                "matchedShiftPercent": report["matchedShiftPercent"],
                "report": str(args.out),
            },
            indent=2,
            sort_keys=True,
        )
    )
    return 0 if status != "fail" else 1


if __name__ == "__main__":
    sys.exit(main())
