#!/usr/bin/env python3
"""Match FigCraft vector boxes to the real bounds of source SVG paths.

FigCraft scales an SVG path's own bounding box to the `width/height` passed to
`node.set` and offsets `x/y` by the unscaled path minimum. Passing the SVG
viewBox size (often 16x16) therefore enlarges and shifts small icons such as
chevrons. This script measures each source path and corrects all four values.

Example:

    python3 fix_icon_boxes.py \\
      --assets-dir /work/assets \\
      --mapping '{"37":"gallery-vertical-end.svg","41":"chevrons-up-down.svg"}' \\
      --dry-run

    python3 fix_icon_boxes.py \\
      --assets-dir /work/assets \\
      --mapping /work/icon-map.json \\
      --export-id 32 --export-path /work/figcraft.png --export-size 1024w \\
      --compare-image /work/reference.png --density 0.8 --tolerance 24

Mapping values may be a filename relative to --assets-dir, an absolute path,
or an object: {"asset": "chevron-down.svg", "size": 16}.
"""

import argparse
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from mcp_client import Client  # noqa: E402
from svg_geometry import analyze_svg  # noqa: E402


ARITY = {"M": 2, "L": 2, "H": 1, "V": 1, "C": 6, "S": 4,
         "Q": 4, "T": 2, "A": 7, "Z": 0}
NUM_RE = re.compile(r"-?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?")
CHUNK_RE = re.compile(
    r"([MmLlHhVvCcSsQqTtAaZz])([^MmLlHhVvCcSsQqTtAaZz]*)")


# Legacy control-point approximation. Kept for imports only; the correction
# loop uses svg_geometry.analyze_svg for tight curve and stroke bounds.
def parse_svg(path):
    text = Path(path).read_text(encoding="utf-8")
    svg = re.search(r"<svg\b([^>]*)>", text)
    if not svg:
        raise ValueError(f"{path}: no <svg> element")
    attrs = svg.group(1)

    def attr(name):
        m = re.search(rf'\b{name}="([^"]*)"', attrs)
        return m.group(1) if m else None

    viewbox = attr("viewBox")
    if viewbox:
        values = [float(v) for v in NUM_RE.findall(viewbox)]
        if len(values) != 4:
            raise ValueError(f"{path}: bad viewBox {viewbox!r}")
        vw, vh = values[2], values[3]
    else:
        vw = float(attr("width") or 0)
        vh = float(attr("height") or 0)
    if vw <= 0 or vh <= 0:
        raise ValueError(f"{path}: cannot determine viewBox size")

    path_match = re.search(r"<path\b[^>]*\sd=\"([^\"]+)\"", text)
    if not path_match:
        raise ValueError(f"{path}: no <path d=\"...\">; use a frame instead")
    return vw, vh, path_bbox(path_match.group(1))


def path_bbox(d):
    """Approximate path bounds from its absolute/relative command points.

    Control points are included, so a curve may measure slightly wider than
    its painted area. Figma's icon paths are designed inside their viewBox,
    which keeps the error small for stroke-style chevrons and UI icons.
    """
    # Do not seed with the SVG origin: an unanchored origin would widen the
    # measured box and recreate the oversized-icon bug this script fixes.
    points = []
    cur = (0.0, 0.0)
    start = (0.0, 0.0)

    for cmd, body in CHUNK_RE.findall(d):
        upper = cmd.upper()
        relative = cmd.islower()
        nums = [float(n) for n in NUM_RE.findall(body)]
        step = ARITY[upper]

        if upper == "Z":
            cur = start
            points.append(cur)
            continue
        if not nums:
            continue

        if upper == "M":
            for i in range(0, len(nums) - 1, 2):
                x, y = nums[i], nums[i + 1]
                if relative:
                    x += cur[0]
                    y += cur[1]
                cur = (x, y)
                points.append(cur)
                if i == 0:
                    start = cur
            continue

        if upper in ("H", "V"):
            for value in nums:
                if upper == "H":
                    x = value + (cur[0] if relative else 0)
                    cur = (x, cur[1])
                else:
                    y = value + (cur[1] if relative else 0)
                    cur = (cur[0], y)
                points.append(cur)
            continue

        for i in range(0, len(nums), step):
            vals = nums[i:i + step]
            if len(vals) < step:
                break
            ax = cur[0] if relative else 0.0
            ay = cur[1] if relative else 0.0
            for j in range(0, len(vals) - 1, 2):
                points.append((vals[j] + ax, vals[j + 1] + ay))
            if upper == "A":
                x, y = vals[-2] + ax, vals[-1] + ay
            else:
                x, y = vals[-2] + ax, vals[-1] + ay
            cur = (x, y)
            points.append(cur)

    if not points:
        return 0.0, 0.0, 0.0, 0.0
    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    return min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys)


def load_mapping(raw, assets_dir):
    value = raw
    if not raw.lstrip().startswith("{"):
        path = Path(raw)
        if not path.is_file():
            raise ValueError(f"mapping file not found: {path}")
        value = path.read_text(encoding="utf-8")
    obj = json.loads(value)
    if not isinstance(obj, dict):
        raise ValueError("mapping must be a JSON object")

    result = []
    for node_id, spec in obj.items():
        if isinstance(spec, dict):
            asset = spec.get("asset")
            size = spec.get("size", 16)
        else:
            asset, size = spec, 16
        if not asset:
            raise ValueError(f"mapping for {node_id} has no asset")
        asset_path = Path(asset)
        if not asset_path.is_absolute():
            asset_path = assets_dir / asset_path
        result.append((int(node_id), asset_path, float(size)))
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--assets-dir", type=Path, default=Path("assets"),
                        help="directory for relative mapping asset names")
    parser.add_argument("--mapping", required=True,
                        help="JSON object or path to a JSON mapping file")
    parser.add_argument("--display-width", type=float, default=None,
                        help="rendered width in design units (default: --size)")
    parser.add_argument("--display-height", type=float, default=None,
                        help="rendered height in design units (default: --size)")
    parser.add_argument("--size", type=float, default=16.0,
                        help="default rendered size, design units (default: 16)")
    parser.add_argument("--dry-run", action="store_true",
                        help="print corrections without changing FigCraft")
    parser.add_argument("--export-id", type=int)
    parser.add_argument("--export-path", type=Path)
    parser.add_argument("--export-size", default=None,
                        help="e.g. 1024w; defaults to the export tool's default")
    parser.add_argument("--compare-image", type=Path)
    parser.add_argument("--density", type=float, default=None,
                        help="reference pixels per design unit, e.g. 0.8")
    parser.add_argument("--tolerance", type=int, default=24)
    args = parser.parse_args(argv)

    assets_dir = args.assets_dir.resolve()
    mapping = load_mapping(args.mapping, assets_dir)
    dw = args.display_width if args.display_width is not None else args.size
    dh = args.display_height if args.display_height is not None else args.size

    with Client() as client:
        for node_id, asset, size in mapping:
            data = analyze_svg(asset, dw, dh)
            vw, vh = data["viewBox"][2], data["viewBox"][3]
            minx, miny, maxx, maxy = data["viewBoxPaintedBox"]
            bw, bh = maxx - minx, maxy - miny
            sx, sy = data["scale"]
            for warning in data["warnings"]:
                print(f"warning {asset.name}: {warning}", file=sys.stderr)
            node = client.tool("get_node", {"id": node_id})
            new_x = round(node["x"] - minx * (1 - sx), 3)
            new_y = round(node["y"] - miny * (1 - sy), 3)
            new_w = round(bw * sx, 3)
            new_h = round(bh * sy, 3)
            label = f"{node_id} {asset.name} viewBox={vw:g}x{vh:g}"
            values = (new_x, new_y, new_w, new_h)
            if args.dry_run:
                print(f"{label}: x={new_x} y={new_y} w={new_w} h={new_h}")
                continue
            client.tool("run_command", {"command": "node.set", "params": {
                "ids": [node_id], "x": new_x, "y": new_y,
                "width": new_w, "height": new_h,
            }})
            print(f"{label}: -> {values}")

        if args.export_id and args.export_path:
            export_args = {"ids": [args.export_id],
                           "path": str(args.export_path.resolve())}
            if args.export_size:
                export_args["size"] = args.export_size
            print("export:", client.tool("export", export_args))

        if args.compare_image and args.export_id:
            params = {"image": str(args.compare_image.resolve()),
                      "id": args.export_id, "tolerance": args.tolerance}
            if args.density is not None:
                params["density"] = args.density
            result = client.tool("compare_design", params)
            print("changedPercent:", result.get("changedPercent"))
            for diff in result.get("differences", []):
                name = str(diff.get("name", "")).lower()
                if "chevron" in name or "icon" in name:
                    print(" ", diff.get("kind"), diff.get("name"), diff.get("percent"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
