#!/usr/bin/env python3
"""Normalize two renders, subtract pixels, and report diagnostic image metrics.

Reports MAE, RMSE, changed-pixel percent, SSIM, region error analysis, and an
optional difference heatmap. The numbers are evidence for diagnosis, not a
claim that the designs are structurally equal.
"""

import argparse
import json
import math
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

try:
    import numpy as np
    from PIL import Image
except ImportError as exc:  # pragma: no cover
    sys.exit("Missing dependency: %s. Install pillow and numpy." % exc.name)


def parse_roi(value: str) -> Tuple[int, int, int, int]:
    parts = value.split(",")
    if len(parts) != 4:
        raise argparse.ArgumentTypeError("expected X0,Y0,X1,Y1")
    try:
        x0, y0, x1, y1 = (int(part) for part in parts)
    except ValueError:
        raise argparse.ArgumentTypeError("expected integer X0,Y0,X1,Y1")
    if x1 <= x0 or y1 <= y0:
        raise argparse.ArgumentTypeError("X1/Y1 must be greater than X0/Y0")
    return x0, y0, x1, y1


def load_pair(reference: Path, actual: Path, normalize: str):
    with Image.open(reference) as ref_file:
        ref_img = ref_file.convert("RGB")
    with Image.open(actual) as act_file:
        act_img = act_file.convert("RGB")

    action = "none"
    if ref_img.size != act_img.size:
        if normalize == "error":
            raise ValueError(
                "image sizes differ: %s vs %s" % (ref_img.size, act_img.size)
            )
        if normalize == "crop":
            width = min(ref_img.width, act_img.width)
            height = min(ref_img.height, act_img.height)
            ref_img = ref_img.crop((0, 0, width, height))
            act_img = act_img.crop((0, 0, width, height))
            action = "crop"
        else:
            act_img = act_img.resize(ref_img.size, Image.Resampling.LANCZOS)
            action = "resize"
    return ref_img, act_img, action


def grayscale(image):
    return np.dot(image[..., :3], [0.299, 0.587, 0.114]).astype(np.float64)


def global_similarity(reference, actual) -> float:
    """Whole-image luma similarity; this is deliberately not called SSIM."""
    left = grayscale(reference)
    right = grayscale(actual)
    c1 = (0.01 * 255.0) ** 2
    c2 = (0.03 * 255.0) ** 2
    mean_left = float(left.mean())
    mean_right = float(right.mean())
    variance_left = float(left.var())
    variance_right = float(right.var())
    covariance = float(((left - mean_left) * (right - mean_right)).mean())
    numerator = (2 * mean_left * mean_right + c1) * (2 * covariance + c2)
    denominator = (
        (mean_left ** 2 + mean_right ** 2 + c1)
        * (variance_left + variance_right + c2)
    )
    return float(numerator / denominator) if denominator else 1.0


def window_sums(values, window: int):
    """Sum each window-sized neighbourhood using an integral image."""
    padding = window // 2
    padded = np.pad(values, padding, mode="reflect")
    integral = np.pad(
        padded, ((1, 0), (1, 0)), mode="constant"
    ).cumsum(axis=0).cumsum(axis=1)
    return (
        integral[window:, window:]
        - integral[:-window, window:]
        - integral[window:, :-window]
        + integral[:-window, :-window]
    )


def ssim(reference, actual, window: int = 7, data_range: float = 255.0) -> float:
    """Local SSIM with skimage-compatible uniform-window defaults.

    The comparison runs on Rec. 601 luma with an unbiased covariance,
    matching ``structural_similarity(..., win_size=7, data_range=255)``.
    """
    left = grayscale(reference)
    right = grayscale(actual)
    if window < 3 or window % 2 == 0:
        raise ValueError("SSIM window must be an odd integer >= 3")
    # Small ROIs (component subregions and grid cells) cannot hold a 7x7
    # window. Shrink to the largest odd window that fits, and fall back to
    # whole-region similarity when even 3x3 is too large.
    largest = min(left.shape[0], left.shape[1], window)
    if largest < 3:
        return global_similarity(reference, actual)
    while largest % 2 == 0:
        largest -= 1
    window = largest
    count = float(window * window)
    sum_left = window_sums(left, window)
    sum_right = window_sums(right, window)
    sum_left_sq = window_sums(left * left, window)
    sum_right_sq = window_sums(right * right, window)
    sum_cross = window_sums(left * right, window)

    mean_left = sum_left / count
    mean_right = sum_right / count
    variance_left = np.maximum(0.0, (sum_left_sq - sum_left ** 2 / count) / count)
    variance_right = np.maximum(0.0, (sum_right_sq - sum_right ** 2 / count) / count)
    covariance = ((sum_cross - sum_left * sum_right / count) / count)
    covariance *= count / (count - 1.0)

    c1 = (0.01 * data_range) ** 2
    c2 = (0.03 * data_range) ** 2
    numerator = (2.0 * mean_left * mean_right + c1) * (2.0 * covariance + c2)
    denominator = (
        (mean_left ** 2 + mean_right ** 2 + c1)
        * (variance_left + variance_right + c2)
    )
    score = np.divide(numerator, denominator, out=np.ones_like(numerator),
                      where=denominator != 0)
    return float(score.mean())


def pixel_stats(reference, actual, threshold: float) -> Dict[str, float]:
    if reference.size == 0 or actual.size == 0:
        return {
            "mae": 0.0,
            "rmse": 0.0,
            "changedPixelPercent": 0.0,
            "changedPixelCount": 0,
            "ssim": 1.0,
            "globalSimilarity": 1.0,
        }
    delta = np.abs(
        reference.astype(np.int16) - actual.astype(np.int16)
    )
    difference = np.abs(
        reference.astype(np.float64) - actual.astype(np.float64)
    )
    peak = delta.max(axis=2)
    changed = peak > threshold
    values = {
        "mae": float(delta.mean()),
        "rmse": float(math.sqrt(float((difference ** 2).mean()))),
        "changedPixelPercent": float(changed.mean() * 100.0),
        "changedPixelCount": int(changed.sum()),
        "ssim": ssim(reference, actual),
        "globalSimilarity": global_similarity(reference, actual),
    }
    return values


def region_stats(reference, actual, threshold: float, grid: int,
                 offset: Tuple[int, int]) -> List[Dict[str, Any]]:
    height, width = reference.shape[:2]
    ox, oy = offset
    regions: List[Dict[str, Any]] = []
    for row in range(grid):
        y0 = row * height // grid
        y1 = (row + 1) * height // grid
        for column in range(grid):
            x0 = column * width // grid
            x1 = (column + 1) * width // grid
            if y1 <= y0 or x1 <= x0:
                continue
            stats = pixel_stats(
                reference[y0:y1, x0:x1],
                actual[y0:y1, x0:x1],
                threshold,
            )
            stats.update({
                "row": row,
                "column": column,
                "bbox": [x0 + ox, y0 + oy, x1 + ox, y1 + oy],
            })
            regions.append(stats)
    return regions


def write_heatmap(reference, actual, threshold: float, path: Path) -> None:
    delta = np.abs(
        reference.astype(np.int16) - actual.astype(np.int16)
    )
    peak = delta.max(axis=2)
    changed = peak > threshold
    base = (reference.astype(np.float64) * 0.25).astype(np.uint8)
    intensity = np.clip(peak * 3.0, 0, 255).astype(np.uint8)
    heat = np.zeros_like(reference)
    heat[..., 0] = intensity
    heat[..., 1] = np.clip(peak * 0.35, 0, 90).astype(np.uint8)
    overlay = np.where(changed[..., None], heat, base).astype(np.uint8)
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.fromarray(overlay, "RGB").save(path)


def run(reference: Path, actual: Path, roi: Optional[Tuple[int, int, int, int]] = None,
        threshold: float = 8.0, grid: int = 3, normalize: str = "error",
        heatmap: Optional[Path] = None, max_changed_percent: Optional[float] = None,
        min_ssim: Optional[float] = None, max_mae: Optional[float] = None,
        max_rmse: Optional[float] = None) -> Dict[str, Any]:
    if grid < 1:
        raise ValueError("grid must be at least 1")
    if threshold < 0:
        raise ValueError("threshold must be non-negative")

    ref_img, act_img, action = load_pair(reference, actual, normalize)
    ref_array = np.asarray(ref_img)
    act_array = np.asarray(act_img)
    offset = (0, 0)
    if roi is not None:
        x0, y0, x1, y1 = roi
        if x1 > ref_array.shape[1] or y1 > ref_array.shape[0]:
            raise ValueError(
                "ROI %s exceeds image size %s" % (roi, ref_img.size)
            )
        offset = (x0, y0)
        ref_array = ref_array[y0:y1, x0:x1]
        act_array = act_array[y0:y1, x0:x1]

    metrics = pixel_stats(ref_array, act_array, threshold)
    regions = region_stats(ref_array, act_array, threshold, grid, offset)
    ranked = sorted(regions, key=lambda item: item["changedPixelPercent"],
                    reverse=True)
    failures: List[str] = []
    if max_changed_percent is not None and metrics["changedPixelPercent"] > max_changed_percent:
        failures.append(
            "changedPixelPercent %.3f > %.3f"
            % (metrics["changedPixelPercent"], max_changed_percent)
        )
    if min_ssim is not None and metrics["ssim"] < min_ssim:
        failures.append(
            "ssim %.4f < %.4f" % (metrics["ssim"], min_ssim)
        )
    if max_mae is not None and metrics["mae"] > max_mae:
        failures.append("mae %.3f > %.3f" % (metrics["mae"], max_mae))
    if max_rmse is not None and metrics["rmse"] > max_rmse:
        failures.append("rmse %.3f > %.3f" % (metrics["rmse"], max_rmse))

    if heatmap is not None:
        write_heatmap(ref_array, act_array, threshold, heatmap)

    report: Dict[str, Any] = {
        "reference": str(reference),
        "actual": str(actual),
        "status": "fail" if failures else "pass",
        "failures": failures,
        "normalization": {
            "requested": normalize,
            "action": action,
            "size": [ref_img.width, ref_img.height],
        },
        "roi": list(offset) + [
            offset[0] + ref_array.shape[1], offset[1] + ref_array.shape[0]
        ] if roi is not None else None,
        "threshold": threshold,
        "metrics": metrics,
        "ssimMethod": "local-7x7-uniform-luma",
        "grid": grid,
        "topRegions": ranked[:3],
        "regions": regions,
        "heatmap": str(heatmap) if heatmap is not None else None,
        "notes": [
            "Changed pixels use max per-channel absolute difference > threshold.",
            "SSIM uses a local 7x7 uniform window on Rec. 601 luma, matching skimage defaults; globalSimilarity is the legacy whole-image score and is not SSIM.",
            "Region coordinates are image pixels after normalization.",
        ],
    }
    return report


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reference", type=Path)
    parser.add_argument("actual", type=Path)
    parser.add_argument("--roi", type=parse_roi, metavar="X0,Y0,X1,Y1")
    parser.add_argument("--threshold", type=float, default=8.0)
    parser.add_argument("--grid", type=int, default=3)
    parser.add_argument("--normalize", choices=("resize", "crop", "error"),
                        default="error")
    parser.add_argument("--heatmap", type=Path)
    parser.add_argument("--max-changed-percent", type=float)
    parser.add_argument("--min-ssim", type=float)
    parser.add_argument("--max-mae", type=float)
    parser.add_argument("--max-rmse", type=float)
    parser.add_argument("--out", type=Path)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    for path in (args.reference, args.actual):
        if not path.is_file():
            parser.error("not a file: %s" % path)
    try:
        report = run(
            args.reference, args.actual, args.roi, args.threshold, args.grid,
            args.normalize, args.heatmap, args.max_changed_percent,
            args.min_ssim, args.max_mae, args.max_rmse,
        )
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(
            json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
    print(json.dumps({
        "status": report["status"],
        "failures": report["failures"],
        "metrics": report["metrics"],
        "topRegions": report["topRegions"],
    }, indent=2))
    return 1 if report["failures"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
