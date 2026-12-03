#!/usr/bin/env python3
"""Place downloaded Figma assets into FigCraft without inline scripting.

Usage:
    python3 scripts/asset_placer.py --workdir DIR [options]

PNG assets are placed as image paints on the placeholder frames created by
build_from_spec.py (``run_command image.place`` with ``target``). SVG assets are
imported with ``file.import`` at page coordinates, reparented into the intended
parent with ``node.reparent``, and their placeholder frame is deleted. There is
no ``svg-place`` tool, and ``file.import`` rejects a ``parent`` parameter. In
dry-run mode no MCP call is made: the exact commands are written to the report
so they can be reviewed or replayed.
"""

import argparse
import json
import os
import re
import sys
from pathlib import Path

from mcp_client import Client

PLACE_TOOL = "run_command"


def load_json(path):
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def collect_ids(result):
    """Map figmaRef -> FigCraft layer id from a build_from_spec result."""
    ids = {}
    if not isinstance(result, dict):
        return ids

    def visit(node):
        if not isinstance(node, dict):
            return
        ref = node.get("figmaRef")
        layer_id = node.get("id")
        if ref and isinstance(layer_id, int):
            ids[str(ref)] = layer_id
        for child in node.get("children", []) or []:
            visit(child)

    visit(result.get("node"))
    for child in result.get("children", []) or []:
        visit(child)
    for ref, value in result.get("ids", {}).items() if isinstance(result.get("ids"), dict) else []:
        if isinstance(value, int):
            ids.setdefault(str(ref), value)
    return ids


def asset_records(asset_map):
    assets = asset_map.get("assets", {}) if isinstance(asset_map, dict) else {}
    return assets if isinstance(assets, dict) else {}


def canonical_ref(ref):
    return str(ref)[1:] if str(ref).startswith("I") else str(ref)


def svg_ink(path):
    """The colour an SVG actually paints with, and whether it paints a stroke.

    A stroke-only icon (`<svg fill="none">` with `stroke="#3B0764"` on its
    paths) has no fill to read from the root. FigCraft's importer still fills
    the imported vector, with near-black, so a stroke icon arrives as a solid
    black shape. The stroke is the ink there, and its colour is the one the file
    states.
    """
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return None
    fills = [value.strip() for value in re.findall(r'\bfill="([^"]+)"', text)]
    strokes = [value.strip() for value in re.findall(r'\bstroke="([^"]+)"', text)]
    filled = [value for value in fills if value.lower() not in ("none", "transparent", "")]
    stroked = [value for value in strokes if value.lower() not in ("none", "transparent", "")]
    # A `fill` on a shape wins: half the icons in a design system mix both.
    if filled:
        return {"color": filled[0], "paint": "fill", "source": "shape-fill"}
    if stroked:
        width = re.search(r'\bstroke-width="([^"]+)"', text)
        return {"color": stroked[0], "paint": "stroke",
                "strokeWeight": float(width.group(1)) if width else 1.0,
                "source": "shape-stroke"}
    return None


PATH_COMMAND = re.compile(r"([MmLlHhVvCcSsQqTtAaZz])([^MmLlHhVvCcSsQqTtAaZz]*)")
PATH_NUMBER = re.compile(r"-?\d*\.?\d+(?:[eE][-+]?\d+)?")
# How many numbers each command eats per repetition, and which pairs are
# endpoints rather than control points. Reading the raw number stream as
# alternating x/y is what made a bell report a 12.8-wide ink box for an 18px
# glyph: the control points of one `C` curve were paired against the endpoint
# of the previous one.
PATH_ARITY = {"M": 2, "L": 2, "T": 2, "C": 6, "S": 4, "Q": 4, "H": 1, "V": 1, "A": 7, "Z": 0}
PATH_ENDPOINT = {"M": (0, 1), "L": (0, 1), "T": (0, 1), "C": (4, 5), "S": (2, 3),
                "Q": (2, 3), "A": (5, 6)}


def path_points(data):
    """Every point a path draws through, in its own coordinates.

    Control points count: a curve never leaves the convex hull of its
    controls, so including them bounds the ink without curve maths. Horizontal
    and vertical runs take only one axis from their argument and keep the other
    from the current point, which is why they cannot be read as x/y pairs.
    """
    points: list[tuple[float, float]] = []
    x = y = 0.0
    start = (0.0, 0.0)
    for match in PATH_COMMAND.finditer(data):
        command = match.group(1)
        upper = command.upper()
        relative = command != upper
        numbers = [float(value) for value in PATH_NUMBER.findall(match.group(2))]
        arity = PATH_ARITY.get(upper, 0)
        if not arity:
            if upper == "Z":
                x, y = start
            continue
        for start_index in range(0, len(numbers) - arity + 1, arity):
            chunk = numbers[start_index:start_index + arity]
            if upper == "H":
                x = x + chunk[0] if relative else chunk[0]
            elif upper == "V":
                y = y + chunk[0] if relative else chunk[0]
            else:
                for pair in range(0, arity - 1, 2):
                    px, py = chunk[pair], chunk[pair + 1]
                    if relative:
                        px, py = x + px, y + py
                    points.append((px, py))
                ex, ey = PATH_ENDPOINT[upper]
                x = x + chunk[ex] if relative else chunk[ex]
                y = y + chunk[ey] if relative else chunk[ey]
            points.append((x, y))
            if upper == "M" and start_index == 0:
                start = (x, y)
    return points


def svg_metrics(path):
    """Return SVG viewport and an estimated ink bounds from path coordinates."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return None
    root = re.search(r"<svg\b[^>]*>", text)
    if not root:
        return None
    attrs = root.group(0)
    width = re.search(r'\bwidth="([^"]+)"', attrs)
    height = re.search(r'\bheight="([^"]+)"', attrs)
    viewbox = re.search(r'\bviewBox="([^"]+)"', attrs)
    numbers = []
    points: list[tuple[float, float]] = []
    for data in re.findall(r'\bd="([^"]+)"', text):
        numbers.extend(float(value) for value in PATH_NUMBER.findall(data))
        points.extend(path_points(data))
    bounds = None
    if points:
        xs = [point[0] for point in points]
        ys = [point[1] for point in points]
        bounds = {"x": min(xs), "y": min(ys),
                  "width": max(xs) - min(xs), "height": max(ys) - min(ys)}
    return {
        "width": float(width.group(1)) if width else None,
        "height": float(height.group(1)) if height else None,
        "viewBox": viewbox.group(1) if viewbox else None,
        "inkBoundsEstimate": bounds,
        "paints": bool(numbers) or bool(re.search(r"<(path|rect|circle|ellipse|line|polyline|polygon)\b", text)),
    }


def svg_viewbox_mismatch(metrics, width, height):
    """The scale a source SVG rescales by, when its viewBox is not its box.

    Figma exports an icon at the size of the node it came from, so a viewBox
    that disagrees with the node means the export was made from a different
    frame. Setting the node's width/height then stretches the art.
    """
    if not metrics:
        return None
    viewbox = metrics.get("viewBox")
    if not viewbox:
        return None
    numbers = [float(value) for value in re.findall(r"-?\d+(?:\.\d+)?", viewbox)]
    if len(numbers) != 4:
        return None
    vw, vh = numbers[2], numbers[3]
    if vw <= 0 or vh <= 0 or not width or not height:
        return None
    if abs(vw / vh - width / height) < 0.01:
        return None
    return {"viewBox": [vw, vh], "box": [width, height],
            "scale": [width / vw, height / vh]}


def is_placement_ref(plan, ref):
    """True for the layer an asset is painted into, not for a sized ancestor.

    `asset_placer.place` walks UP from the node it was given until it finds a
    layer id, and the scanner attaches raster assets to the JSX wrapper, so the
    layer that actually receives the image is often an ancestor. When that
    ancestor is centred by auto layout (an avatar wrapper with
    `justify-center`), painting at the wrapper's own node position centres the
    child twice and the photo lands off to the side. Only the node the asset was
    attached to is known to be at the position the scan measured.
    """
    current = canonical_ref(ref)
    seen = set()
    while current and current not in seen:
        seen.add(current)
        node = plan_node(plan, current)
        if not isinstance(node, dict):
            return False
        if current == canonical_ref(ref):
            geometry = node.get("geometry") or {}
            return bool(geometry)
        current = node.get("parentRef")
    return False


def plan_node(plan, ref):
    """One plan node, whether `nodes` came back keyed or as the raw list.

    `dfs_to_plan.py` writes a list and `plan_to_dict.py --key dfsRef` keys it.
    Placements run against both, and indexing a list as a dict is how a whole
    asset pass died with `'list' object has no attribute 'get'`.
    """
    nodes = plan.get("nodes") if isinstance(plan, dict) else None
    if isinstance(nodes, dict):
        return nodes.get(canonical_ref(ref)) or {}
    if isinstance(nodes, list):
        wanted = canonical_ref(ref)
        for item in nodes:
            if isinstance(item, dict) and canonical_ref(
                    item.get("dfsRef") or item.get("id") or "") == wanted:
                return item
    return {}


def plan_geometry(plan, ref, layout=None):
    ref = canonical_ref(ref)
    node = plan_node(plan, ref)
    geometry = node.get("geometry", {}) if isinstance(node, dict) else {}
    geometry = dict(geometry) if isinstance(geometry, dict) else {}
    if layout:
        inferred = layout.get("inferred", {}).get(ref, {}) if isinstance(layout, dict) else {}
        geometry.update(inferred)
    return geometry


def parent_id(plan, ids, ref):
    node = plan_node(plan, ref)
    parent_ref = node.get("parentRef") if isinstance(node, dict) else None
    return ids.get(parent_ref) if parent_ref else None


def absolute_position(plan, ref):
    """Absolute origin the scan already resolved for a node, if it has one.

    `source.scan` names the scan file; it may be a raw id or a workdir-relative
    path, so both are tried before giving up and summing the chain.
    """
    source = plan.get("source") or {}
    candidates = []
    for key in ("scanNodes", "scan"):
        value = source.get(key)
        if isinstance(value, dict):
            candidates.append(value)
        elif isinstance(value, str) and value:
            path = Path(value)
            if path.is_file():
                try:
                    loaded = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                nodes = loaded.get("nodes") if isinstance(loaded, dict) else None
                if isinstance(nodes, list):
                    candidates.append({str(item.get("id")): item for item in nodes
                                       if isinstance(item, dict)})
    for nodes in candidates:
        position = (nodes.get(canonical_ref(ref)) or {}).get("position") or {}
        abs_x, abs_y = position.get("absX"), position.get("absY")
        if isinstance(abs_x, dict) and isinstance(abs_y, dict):
            try:
                return float(abs_x["value"]), float(abs_y["value"])
            except (KeyError, TypeError, ValueError):
                continue
    return None


def page_position(plan, ref, layout=None):
    """Absolute document position of a node, not of the ancestors above it.

    The scanner already stores an absolute origin for every node it resolved,
    so summing the chain counts each ancestor twice unless the accumulation
    stops at the first node that carries an absolute one.
    """
    x = y = 0.0
    seen = set()
    # The scan stores the absolute origin next to the plan's geometry; using it
    # avoids re-deriving the chain, which carries the parent's own offset twice.
    absolute = absolute_position(plan, ref)
    if absolute is not None:
        return absolute
    while ref and ref not in seen:
        seen.add(ref)
        node = plan_node(plan, ref)
        geometry = dict(node.get("geometry", {}) or {})
        if layout:
            geometry.update(layout.get("inferred", {}).get(canonical_ref(ref), {}) or {})
        x += float(geometry.get("x", 0) or 0)
        y += float(geometry.get("y", 0) or 0)
        ref = node.get("parentRef")
    return x, y


def substitute(value, imported, imported_child=None, placed=None):
    if isinstance(value, str):
        if value == "$imported":
            return imported
        if value == "$importedChild":
            return imported_child
        if value == "$placed":
            return placed
        return value
    if isinstance(value, list):
        return [substitute(item, imported, imported_child, placed) for item in value]
    if isinstance(value, dict):
        return {key: substitute(item, imported, imported_child, placed) for key, item in value.items()}
    return value


def run_sequence(client, steps):
    responses = []
    imported = None
    imported_child = None
    for step in steps:
        params = substitute(step.get("params", {}), imported, imported_child)
        if "$importedChild" in step.get("params", {}).values() and imported_child is None:
            responses.append({"command": step["command"], "params": params,
                              "response": {"ok": False, "reason": "no imported child"}})
            continue
        response = client.tool("run_command", {"command": step["command"],
                                               "params": params})
        if step["command"] == "file.import":
            imported = response.get("id") if isinstance(response, dict) else response
            if not isinstance(imported, int):
                raise RuntimeError(f"file.import did not return a layer id: {response}")
            node = client.tool("get_node", {"id": imported, "depth": 1})
            children = node.get("children") if isinstance(node, dict) else None
            imported_child = children[0].get("id") if children else None
        responses.append({"command": step["command"], "params": params, "response": response})
    return responses


def asset_refs(asset):
    """Every Figma ref that uses this asset var, not just the first one."""
    refs = asset.get("nodeRefs")
    if isinstance(refs, list) and refs:
        return [ref for ref in refs if isinstance(ref, str) and ref]
    ref = asset.get("nodeRef")
    return [ref] if isinstance(ref, str) and ref else []


def plan_properties(plan, ref):
    """Properties of the plan node itself, else of its nearest ancestor.

    The scanner attaches an asset to the sized JSX wrapper, and that wrapper
    carries the wrapper's corners. The wrapper sits inside a frame that holds
    the icon's own box, so the inner layer has to keep the icon's radius while
    the outer frame takes the container's shape.
    """
    current = canonical_ref(ref)
    seen = set()
    while current and current not in seen:
        seen.add(current)
        node = plan_node(plan, current)
        properties = node.get("properties") or node.get("payload") or {}
        if properties:
            return properties
        current = node.get("parentRef")
    return {}


def plan_radius(plan, ref):
    """Corner radius for the layer an asset becomes, as a single number.

    The plan keeps `appearance.radius` in the scanner's `{"all": 8}` shape while
    hand-written specs use a bare number, so both have to land on one value
    before `node.set` sees them.
    """
    radius = plan_properties(plan, ref).get("cornerRadius")
    if radius is None:
        radius = (plan_properties(plan, ref).get("appearance") or {}).get("radius")
    if isinstance(radius, dict):
        radius = radius.get("all")
    if isinstance(radius, bool) or not isinstance(radius, (int, float)):
        return None
    return radius or None


def placeholder_radius(workdir, target):
    """Corner radius the build gave the placeholder this asset replaces.

    The raster is painted onto a new layer, so the shape has to come from the
    layer being replaced. `build-direct-result.json` records what was created.
    """
    if not workdir:
        return None
    for name in ("build-direct-result.json", "build-result.json"):
        path = os.path.join(str(workdir), name)
        if not os.path.isfile(path):
            continue
        try:
            data = json.load(open(path, encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for node in data.get("nodes") or []:
            if node.get("id") != target:
                continue
            for source in (node, node.get("properties") or {}, node.get("node") or {}):
                radius = source.get("cornerRadius")
                if isinstance(radius, (int, float)) and not isinstance(radius, bool):
                    return radius
            break
        # The build records the id it created, never the shape it gave it, so a
        # rounded placeholder reads as `cornerRadius: None` and the image lands
        # square. Ask the spec the build came from.
        return radius_from_spec(workdir, target)
    return radius_from_spec(workdir, target)


def radius_from_spec(workdir, target):
    """Radius the build spec gave the layer this placeholder became.

    The build records the created ids but not their properties, so the shape has
    to come from the spec. Without this a mapped document looks flat: every
    placeholder reports `cornerRadius: None` and the image lands square.
    """
    if not workdir:
        return None
    for name in ("build-spec.json", "build-spec-original.json"):
        spec_path = os.path.join(str(workdir), name)
        if not os.path.isfile(spec_path):
            continue
        try:
            spec = json.load(open(spec_path, encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for node in spec.get("nodes") or []:
            created = (node.get("ids") or {}).get("figcraft") if isinstance(
                node.get("ids"), dict) else node.get("figcraftId")
            if created is not None and str(created) != str(target):
                continue
            radius = (node.get("properties") or {}).get("cornerRadius")
            if isinstance(radius, (int, float)) and not isinstance(radius, bool):
                return radius
    return None


def ink_steps(path, metrics):
    """Repaint the imported vectors with the ink the SVG asked for.

    `file.import` fills every imported vector, so a stroke-only icon lands as a
    solid near-black shape and a hollow one becomes a black blob. The file says
    which colour is its ink; this puts it back, once per imported vector.
    """
    ink = svg_ink(path)
    if not ink:
        return []
    color = ink["color"]
    if ink["paint"] == "stroke":
        return [{"command": "node.set", "params": {"id": "$importedChild",
                                                   "fills": [],
                                                   "strokes": [{"type": "solid",
                                                                "color": color}],
                                                   "strokeWeight": ink["strokeWeight"]}}]
    return [{"command": "node.set", "params": {"id": "$importedChild",
                                               "fills": [{"type": "solid",
                                                          "color": color}]}}]


def ink_box(path, relative):
    """The box the imported art should keep inside its wrapper.

    `file.import` places the artwork at its own ink bounds: an icon drawn
    12x12 inside a 16 viewBox arrives as a 12x12 group at (2,2). Overwriting
    that with the node's 16x16 box stretches a centred glyph to the edges and
    its sub-paths land in the wrong quadrants, which reads as a broken icon
    rather than a misplaced one. Keep the imported box whenever it is smaller
    than the wrapper; only fall back to the wrapper for art that fills it.

    The bounds are in viewBox units, and Figma exports plenty of 24-unit icons
    into 16-pixel nodes. Handing those coordinates over unscaled puts an
    18-unit glyph inside a 16-unit frame, which overflows and reads as a
    stretched icon. The scale is the one the viewBox already implies.
    """
    metrics = svg_metrics(path) or {}
    bounds = metrics.get("inkBoundsEstimate") or {}
    ink_width, ink_height = bounds.get("width"), bounds.get("height")
    width, height = relative.get("width"), relative.get("height")
    if not isinstance(ink_width, (int, float)) or not isinstance(ink_height, (int, float)):
        return {"x": 0.0, "y": 0.0, "width": width, "height": height}
    if not ink_width or not ink_height:
        return {"x": 0.0, "y": 0.0, "width": width, "height": height}
    scale_x, scale_y = viewbox_scale(metrics, width, height)
    ink_x = (bounds.get("x") or 0.0) * scale_x
    ink_y = (bounds.get("y") or 0.0) * scale_y
    ink_width *= scale_x
    ink_height *= scale_y
    if isinstance(width, (int, float)) and width and ink_width > width + 0.5:
        return {"x": 0.0, "y": 0.0, "width": width, "height": height}
    if isinstance(height, (int, float)) and height and ink_height > height + 0.5:
        return {"x": 0.0, "y": 0.0, "width": width, "height": height}
    return {"x": ink_x, "y": ink_y, "width": ink_width, "height": ink_height}


def viewbox_scale(metrics, width, height):
    """The factor that turns viewBox units into the node's own pixels."""
    viewbox = re.findall(r"-?\d+(?:\.\d+)?", (metrics or {}).get("viewBox") or "")
    if len(viewbox) != 4:
        return 1.0, 1.0
    vw, vh = float(viewbox[2]), float(viewbox[3])
    scale_x = (width / vw) if vw and isinstance(width, (int, float)) and width else 1.0
    scale_y = (height / vh) if vh and isinstance(height, (int, float)) and height else 1.0
    return scale_x, scale_y


def wrapper_clip(path, radius, geometry):
    """Whether the icon's frame may clip the imported art.

    `file.import` builds a frame around the art whose own clip flag is on, and
    FigCraft's renderer applies it with the frame's own bounds — which are the
    SVG's populated bounds, not the node's box. Figma exports a stroke icon
    with a half-pixel of bleed on every side (a 18 px bell arrives with ink at
    -0.5), so a frame anchored at the node's corner chops the left and top of
    the glyph. Rounding the wrapper does not matter; the clip does.
    """
    ink = (svg_metrics(path) or {}).get("inkBoundsEstimate")
    bleeds = bool(ink) and (ink.get("x", 0) < 0 or ink.get("y", 0) < 0)
    if bleeds:
        return False
    return bool(isinstance(radius, (int, float)) and radius and geometry)


def build_commands(workdir, plan, ids, assets, mode, layout=None,
                   layout_prefixes=None):
    """Return placement commands and every asset that cannot be placed."""
    commands = []
    skipped = []
    for name, asset in sorted(assets.items()):
        status = asset.get("status")
        if asset.get("status") not in ("downloaded", "cached"):
            skipped.append({"asset": name, "reason": f"status {status}"})
            continue
        path = os.path.join(workdir, asset["path"])
        if not os.path.isfile(path):
            skipped.append({"asset": name, "reason": f"missing file {path}"})
            continue
        media = (asset.get("mediaType") or "").split(";")[0]
        if not media:
            suffix = Path(asset.get("filename") or asset.get("path") or path).suffix.lower()
            media = {".png": "image/png", ".svg": "image/svg+xml"}.get(suffix, "")
        refs = asset_refs(asset)
        if not refs:
            skipped.append({"asset": name, "reason": "no nodeRef"})
            continue
        for ref in refs:
            target = ids.get(ref) or ids.get(canonical_ref(ref))
            if not target:
                skipped.append({"asset": name, "reason": f"no FigCraft id for {ref}"})
                continue
            geometry = plan_geometry(plan, ref, layout)
            parent = parent_id(plan, ids, ref)
            if not parent:
                skipped.append({"asset": name, "reason": f"no parent id for {ref}"})
                continue
            radius = plan_radius(plan, ref)
            if radius is None:
                radius = placeholder_radius(workdir, target)
            geometry = geometry if is_placement_ref(plan, ref) else {}
            if media == "image/svg+xml" or path.lower().endswith(".svg"):
                page_x, page_y = page_position(plan, ref, layout)
                in_layout = bool(layout_prefixes and any(
                    ref == prefix or ref.startswith(prefix + ";")
                    or ref.startswith(prefix + "/")
                    for prefix in layout_prefixes
                ))
                relative = {"id": "$imported", "clip": False,
                            "absolute": not in_layout}
                for key in ("x", "y", "width", "height"):
                    if key in geometry:
                        relative[key] = geometry[key]
                metrics = svg_metrics(path)
                if metrics and metrics.get("paints") is False:
                    # A fully transparent source exports as an empty group.
                    # Importing it would create a frame with nothing in it.
                    skipped.append({"asset": name,
                                    "reason": "empty-source-svg: no geometry to place"})
                    continue
                mismatch = svg_viewbox_mismatch(metrics, relative.get("width"),
                                                relative.get("height"))
                if mismatch:
                    skipped.append({"asset": name,
                                    "reason": f"viewBox {mismatch['viewBox']} does not match "
                                              f"box {mismatch['box']}: the export and the "
                                              f"node disagree"})
                    continue
                reparent_params = {"ids": ["$imported"], "parent": parent}
                node_index = asset.get("nodeIndex")
                if node_index is None:
                    indices = asset.get("nodeIndices") or []
                    node_index = indices[0] if indices else None
                if isinstance(node_index, int):
                    reparent_params["index"] = node_index
                # The wrapper keeps the frame's shape, not the icon's: a
                # `rounded-full` avatar wrapper holding a glyph must stay round
                # while the glyph keeps its own corner radius. It has to run
                # before the placeholder is deleted, so it targets the
                # placeholder that is still there.
                wrapper_steps = []
                if isinstance(radius, (int, float)) and radius:
                    wrapper_steps.append({"command": "node.set", "params": {
                        "id": target, "cornerRadius": radius, "clip": False}})
                args = {
                    "placeholder": target,
                    "svgMetrics": metrics,
                    "steps": [
                        *wrapper_steps,
                        {"command": "file.import",
                         "params": {"path": os.path.abspath(path),
                                     "x": page_x, "y": page_y}},
                        {"command": "node.set", "params": {
                            "id": "$imported", "clip": False}},
                        {"command": "node.reparent",
                         "params": reparent_params},
                        {"command": "node.set", "params": {
                            "id": "$importedChild",
                            "clip": wrapper_clip(path, radius, geometry),
                            **ink_box(path, relative),
                        }},
                        {"command": "node.set", "params": relative},
                        *ink_steps(path, metrics),
                        {"command": "edit.delete",
                         "params": {"ids": [target]}},
                    ],
                }
                commands.append((f"{name}:{ref}", "sequence", args))
            elif media.startswith("image/"):
                # Do not paint the target: the placeholder is a vector with no
                # path, so an image fill on it paints nothing and the layer
                # exports blank. Place a real image layer the way the SVG flow
                # does, then drop the placeholder.
                page_x, page_y = page_position(plan, ref, layout)
                place = {"path": os.path.abspath(path), "parent": parent,
                         "x": page_x, "y": page_y, "name": name}
                for key in ("width", "height"):
                    if key in geometry:
                        place[key] = geometry[key]
                steps = [{"command": "image.place", "params": place}]
                # A circle avatar is a rounded vector placeholder; the placed
                # image layer has to carry the same radius or it paints a
                # square photo over the round hole.
                if isinstance(radius, (int, float)) and radius:
                    steps.append({"command": "node.set", "params": {
                        "id": "$placed", "cornerRadius": radius}})
                steps.append({"command": "edit.delete", "params": {"ids": [target]}})
                args = {
                    "placeholder": target,
                    "steps": steps,
                }
                commands.append((f"{name}:{ref}", "sequence", args))
            else:
                skipped.append({"asset": name, "reason": f"unsupported media {media or 'unknown'}"})
    return commands, skipped


def build(workdir, mode="fit", document=None, id_map=None, layout=None,
          apply=False, client=None, allow_unplaced=False,
          layout_prefixes=None):
    """Build and optionally run the asset placement commands."""
    result_path = os.path.join(workdir, "build-result.json")
    plan_path = os.path.join(workdir, "figcraft-plan.json")
    assets_path = os.path.join(workdir, "asset-map.json")
    for path in (result_path, plan_path, assets_path):
        if not os.path.isfile(path):
            raise FileNotFoundError(path)
    result = load_json(id_map or result_path)
    plan = load_json(plan_path)
    assets = asset_records(load_json(assets_path))
    if layout is None:
        layout_path = os.path.join(workdir, "layout-inferred.json")
        layout = load_json(layout_path) if os.path.isfile(layout_path) else None
    ids = collect_ids(result)
    commands, skipped = build_commands(workdir, plan, ids, assets, mode, layout,
                                       layout_prefixes)
    report = {
        "status": "pass",
        "mode": "apply" if apply else "dry-run",
        "document": document,
        "assetCount": len(assets),
        "mappedCount": len(ids),
        "placements": [{"asset": name, "tool": tool, "args": args}
                       for name, tool, args in commands],
        "skipped": skipped,
    }
    if skipped and not allow_unplaced:
        report["status"] = "fail"
        report["failures"] = [f"skipped asset {item['asset']}: {item['reason']}"
                              for item in skipped]
    if apply and not allow_unplaced and skipped:
        raise ValueError("; ".join(report["failures"]))
    if apply:
        if not document:
            raise ValueError("--document is required with --apply")
        if not commands:
            raise ValueError("no assets could be mapped to FigCraft ids; run build_from_spec --apply first")
        with client or Client() as active:
            active.tool("open_file", {"path": document})
            for placement in report["placements"]:
                if placement["tool"] == "sequence":
                    placement["responses"] = run_sequence(active, placement["args"]["steps"])
                else:
                    placement["response"] = active.tool(placement["tool"], placement["args"])
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workdir", required=True)
    parser.add_argument("--mode", choices=("fill", "fit", "crop", "tile"), default="fit")
    parser.add_argument("--document")
    parser.add_argument("--id-map", help="JSON file with figmaRef -> FigCraft id, e.g. an applied build result")
    parser.add_argument("--layout", help="layout-inferred.json to supply x/y before placement")
    parser.add_argument("--layout-filter", help="JSON list of figmaRef prefixes whose assets should flow in auto layout")
    parser.add_argument("--out", help="report path (default <workdir>/asset-placement.json)")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--allow-unplaced", action="store_true",
                        help="permit unresolved assets instead of failing closed")
    args = parser.parse_args(argv)
    try:
        layout = load_json(args.layout) if args.layout else None
        layout_prefixes = load_json(args.layout_filter) if args.layout_filter else None
        report = build(args.workdir, mode=args.mode, document=args.document,
                       id_map=args.id_map, layout=layout, apply=args.apply,
                       allow_unplaced=args.allow_unplaced,
                       layout_prefixes=layout_prefixes)
    except (FileNotFoundError, ValueError, OSError, RuntimeError) as error:
        print(json.dumps({"status": "fail", "error": str(error)}))
        return 1
    out = args.out or os.path.join(args.workdir, "asset-placement.json")
    with open(out, "w", encoding="utf-8") as handle:
        json.dump(report, handle, indent=2, sort_keys=True)
        handle.write("\n")
    print(json.dumps({"status": report["status"], "mode": report["mode"],
                      "placements": len(report["placements"]),
                      "skipped": len(report["skipped"]), "out": out}))
    return 0 if report["status"] == "pass" else 1


if __name__ == "__main__":
    sys.exit(main())
