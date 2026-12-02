#!/usr/bin/env python3
"""Unclip imported SVG icon frames and resize their inner group to a target box.

`file.import` wraps an SVG in a 16x16 frame with `clip:true`. The imported
group keeps its intrinsic size, so icons such as search or book-minus are
silently cut. This script disables the frame clip and sets the inner group's
box to a measured source bbox.

Target box sources:
  --bbox X,Y,W,H              design-unit box from Figma design context
  --reference PNG --roi ...   pixel bbox from a reference screenshot

Example:

    python3 fix_imported_icon_frames.py \
      --frame 444 --bbox 18,340,12,16 --dry-run

    python3 fix_imported_icon_frames.py \
      --frame 496 --reference reference.png \
      --roi 280,155,315,195 --density 1 \
      --export-id 126 --export-path figcraft.png --export-size 1280w

Follow with `image_metrics.py reference.png figcraft.png --dark --roi ...`.
"""

import argparse
import json
import sys
from pathlib import Path

import numpy as np
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent))
from image_metrics import hex_rgb, mask_for, stats, roi  # noqa: E402
from mcp_client import Client  # noqa: E402


def bbox(value):
    parts = value.split(",")
    if len(parts) != 4:
        raise argparse.ArgumentTypeError("expected X,Y,W,H in design units")
    try:
        x, y, w, h = (float(part) for part in parts)
    except ValueError:
        raise argparse.ArgumentTypeError("expected numeric X,Y,W,H")
    if w <= 0 or h <= 0:
        raise argparse.ArgumentTypeError("W and H must be greater than zero")
    return x, y, w, h


def relative_box(frame_abs, target):
    """Convert an absolute target box to the inner group's local box."""
    x, y, w, h = target
    return {
        "x": round(x - float(frame_abs["x"]), 3),
        "y": round(y - float(frame_abs["y"]), 3),
        "width": round(w, 3),
        "height": round(h, 3),
    }


def measured_bbox(args):
    image = np.asarray(Image.open(args.reference).convert("RGB"))
    offset = (0, 0)
    if args.roi:
        x0, y0, x1, y1 = args.roi
        if x1 > image.shape[1] or y1 > image.shape[0]:
            raise ValueError("--roi exceeds %s" % (image.shape[1::-1],))
        offset = (x0, y0)
        image = image[y0:y1, x0:x1]
    mask = mask_for(image, args.color, args.gradient,
                    args.color is None and args.gradient is None,
                    args.dark_threshold, args.tolerance)
    result = stats(mask, 1, offset)
    if result is None:
        raise ValueError("no pixels matched the mask in %s" % args.reference)
    x0, y0, x1, y1 = result["bbox"]
    density = args.density or 1.0
    return (
        x0 / density,
        y0 / density,
        (x1 - x0 + 1) / density,
        (y1 - y0 + 1) / density,
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--frame", type=int, required=True,
                        help="imported SVG frame id")
    parser.add_argument("--group", type=int, default=None,
                        help="inner group id; defaults to the first child")
    parser.add_argument("--port", type=int, default=None,
                        help="FigCraft control port; default FIGCRAFT_CONTROL_PORT or 7979")
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--bbox", type=bbox, metavar="X,Y,W,H",
                        help="absolute target box in design units")
    target.add_argument("--reference", type=Path,
                        help="reference PNG to measure with --roi")
    parser.add_argument("--roi", type=roi, metavar="X0,Y0,X1,Y1",
                        help="reference pixel region; coordinates stay absolute")
    parser.add_argument("--density", type=float, default=None,
                        help="reference pixels per design unit; default 1")
    paint = parser.add_mutually_exclusive_group()
    paint.add_argument("--color", type=hex_rgb, help="mask colour, #RRGGBB")
    paint.add_argument("--gradient", type=hex_rgb, nargs=2, metavar=("FROM", "TO"))
    parser.add_argument("--dark-threshold", type=float, default=180.0)
    parser.add_argument("--tolerance", type=float, default=40.0)
    parser.add_argument("--dry-run", action="store_true",
                        help="print the correction without changing FigCraft")
    parser.add_argument("--export-id", type=int)
    parser.add_argument("--export-path", type=Path)
    parser.add_argument("--export-size", default=None, help="e.g. 1280w")
    args = parser.parse_args(argv)

    if args.reference and not args.reference.is_file():
        parser.error("not a file: %s" % args.reference)

    target_box = args.bbox or measured_bbox(args)

    with Client(port=args.port) as client:
        frame = client.tool("get_node", {"id": args.frame})
        children = frame.get("children") or []
        if not children:
            raise RuntimeError("frame %s has no children" % args.frame)
        group_id = args.group if args.group is not None else children[0]["id"]
        box = relative_box(frame["absoluteBounds"], target_box)
        label = "frame %s group %s" % (args.frame, group_id)
        if args.dry_run:
            print("%s: clip=false %s" % (label, box))
            return 0

        client.tool("run_command", {"command": "node.set",
                                    "params": {"ids": [args.frame], "clip": False}})
        params = {"ids": [group_id]}
        params.update(box)
        client.tool("run_command", {"command": "node.set", "params": params})
        print("%s: clip=false %s" % (label, box))

        if args.export_id and args.export_path:
            export_args = {"ids": [args.export_id],
                           "path": str(args.export_path.resolve())}
            if args.export_size:
                export_args["size"] = args.export_size
            print("export:", client.tool("export", export_args))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
