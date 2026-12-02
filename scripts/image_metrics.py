#!/usr/bin/env python3
"""Numeric image-mask metrics for non-visual design alignment.

Reports count, bbox, centroid, and per-band horizontal means for a colour,
gradient, or dark-pixel mask in a reference and an actual render, plus
actual-minus-reference deltas in pixels and (optionally) design units.
Use --roi to inspect one icon or region without writing inline scripts.
"""

import argparse
import sys
from pathlib import Path

try:
    import numpy as np
    from PIL import Image
except ImportError as exc:  # pragma: no cover
    sys.exit("Missing dependency: %s. Install pillow and numpy." % exc.name)


def hex_rgb(value):
    text = value.lstrip("#")
    if len(text) != 6:
        raise argparse.ArgumentTypeError("expected #RRGGBB, got %r" % value)
    try:
        return np.array([int(text[i:i + 2], 16) for i in (0, 2, 4)], dtype=float)
    except ValueError:
        raise argparse.ArgumentTypeError("expected #RRGGBB, got %r" % value)


def mask_for(image, color, gradient, dark, dark_threshold, tolerance):
    pixels = image.astype(float)
    if dark:
        return np.max(pixels, axis=2) < dark_threshold
    if gradient is not None:
        a, b = gradient
        delta = b - a
        denom = float(np.dot(delta, delta))
        if denom == 0:
            raise ValueError("gradient endpoints must differ")
        shifted = pixels - a
        t = np.clip(
            (shifted[:, :, 0] * delta[0]
             + shifted[:, :, 1] * delta[1]
             + shifted[:, :, 2] * delta[2]) / denom,
            0.0, 1.0,
        )
        closest = a + t[:, :, None] * delta
        distance = np.linalg.norm(pixels - closest, axis=2)
    else:
        distance = np.linalg.norm(pixels - color, axis=2)
    return distance <= tolerance


def stats(mask, bands, offset=(0, 0)):
    ys, xs = np.where(mask)
    count = int(len(xs))
    if count == 0:
        return None
    ox, oy = offset
    height = mask.shape[0]
    band_rows = []
    for i in range(bands):
        y0 = i * height // bands
        y1 = (i + 1) * height // bands
        xx = xs[(ys >= y0) & (ys < y1)] + ox
        band_rows.append((float(xx.mean()) if len(xx) else None, len(xx)))
    return {
        "count": count,
        "bbox": (int(xs.min()) + ox, int(ys.min()) + oy,
                  int(xs.max()) + ox, int(ys.max()) + oy),
        "centroid": (float(xs.mean()) + ox, float(ys.mean()) + oy),
        "bands": band_rows,
    }


def show(label, path, result):
    print("\n[%s] %s" % (label, path))
    if result is None:
        print("  no pixels matched the mask")
        return
    x0, y0, x1, y1 = result["bbox"]
    cx, cy = result["centroid"]
    print("  count  : %d" % result["count"])
    print("  bbox   : (%d, %d) .. (%d, %d)" % (x0, y0, x1, y1))
    print("  centroid: (%.1f, %.1f)" % (cx, cy))
    for i, (mean, n) in enumerate(result["bands"]):
        value = "n/a" if mean is None else "%.1f" % mean
        print("  band %-2d: n=%-6d xmean=%s" % (i, n, value))


def roi(value):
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


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reference", type=Path)
    parser.add_argument("actual", type=Path)
    paint = parser.add_mutually_exclusive_group(required=True)
    paint.add_argument("--color", type=hex_rgb, help="target colour, #RRGGBB")
    paint.add_argument("--gradient", type=hex_rgb, nargs=2,
                       metavar=("FROM", "TO"), help="two gradient endpoint colours")
    paint.add_argument("--dark", action="store_true",
                       help="mask pixels whose channels are all below --dark-threshold")
    parser.add_argument("--dark-threshold", type=float, default=180.0,
                        help="per-channel cutoff for --dark (default: 180)")
    parser.add_argument("--roi", type=roi, metavar="X0,Y0,X1,Y1",
                        help="restrict measurement to a rectangle; coords stay absolute")
    parser.add_argument("--tolerance", type=float, default=40.0,
                        help="RGB distance threshold for --color/--gradient (default: 40)")
    parser.add_argument("--bands", type=int, default=9,
                        help="horizontal bands for x-mean report (default: 9)")
    parser.add_argument("--density", type=float, default=None,
                        help="reference px per design unit, e.g. 0.8333333333")
    args = parser.parse_args(argv)

    if args.bands < 1:
        parser.error("--bands must be at least 1")
    for path in (args.reference, args.actual):
        if not path.is_file():
            parser.error("not a file: %s" % path)

    ref_img = np.asarray(Image.open(args.reference).convert("RGB"))
    act_img = np.asarray(Image.open(args.actual).convert("RGB"))
    if ref_img.shape[:2] != act_img.shape[:2]:
        print("warning: image sizes differ: %s vs %s" %
              (ref_img.shape[:2], act_img.shape[:2]), file=sys.stderr)

    offset = (0, 0)
    if args.roi:
        x0, y0, x1, y1 = args.roi
        for image in (ref_img, act_img):
            if x1 > image.shape[1] or y1 > image.shape[0]:
                parser.error("--roi %s exceeds image size %s" % (args.roi, image.shape[1::-1]))
        offset = (x0, y0)
        ref_img = ref_img[y0:y1, x0:x1]
        act_img = act_img[y0:y1, x0:x1]

    def measure(image):
        return stats(mask_for(image, args.color, args.gradient, args.dark,
                              args.dark_threshold, args.tolerance),
                     args.bands, offset)

    ref = measure(ref_img)
    act = measure(act_img)
    show("reference", args.reference, ref)
    show("actual", args.actual, act)

    if ref is None or act is None:
        return 1

    def delta(value, unit=""):
        out = "%.1f" % value
        if args.density:
            out += " (%.1f design units)" % (value / args.density)
        return out + unit

    print("\n[actual - reference]")
    print("  count   : %+d" % (act["count"] - ref["count"]))
    print("  centroid dx: %s" % delta(act["centroid"][0] - ref["centroid"][0]))
    print("  centroid dy: %s" % delta(act["centroid"][1] - ref["centroid"][1]))
    rb, ab = ref["bbox"], act["bbox"]
    for name, i in (("left", 0), ("top", 1), ("right", 2), ("bottom", 3)):
        print("  %-7s  : %s" % (name, delta(ab[i] - rb[i])))
    for i, ((ref_mean, _), (act_mean, _)) in enumerate(zip(ref["bands"], act["bands"])):
        if ref_mean is None or act_mean is None:
            print("  band %-2d  : n/a" % i)
        else:
            print("  band %-2d  : %s" % (i, delta(act_mean - ref_mean)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
