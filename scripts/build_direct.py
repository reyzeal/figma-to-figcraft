#!/usr/bin/env python3
"""Create FigCraft layers using the exact primitive type from build-spec.json.

The older port builder collapses every non-text layer into frame/shape/asset.
This builder sends the direct `create_node` type instead: frame, section,
slice, rectangle, ellipse, polygon, star, line, text, component or vector.
Raster and SVG assets remain vectors; place them afterwards with the bundled
`asset_placer.py --id-map <this result>`.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))

try:
    from mcp_client import Client
except ImportError as exc:  # pragma: no cover - environment guard
    raise SystemExit(f"cannot import mcp_client from {SCRIPTS}: {exc}")

CREATE_TOOL = "create_node"
REQUEST_TOOL = "run_command"
NUMBER = re.compile(r"^-?\d+(?:\.\d+)?")
LAYOUT_KEYS = {
    "layout", "gap", "crossGap", "rowGap", "columnGap",
    "padding", "paddingTop", "paddingRight", "paddingBottom", "paddingLeft",
    "mainAlign", "crossAlign", "contentAlign", "wrap",
    "sizingH", "sizingV", "absolute",
}
TEXT_LAYOUT_KEYS = {
    "sizingH", "sizingV", "textAutoResize", "textAlign", "textAlignVertical",
}
SIZING_ALIASES = {"auto": "hug", "stretch": "fill", "none": "fixed"}
AUTORESIZE_ALIASES = {
    "autowidthandheight": "widthAndHeight",
    "autoheight": "height",
    "auto": "widthAndHeight",
}


def sizing_value(value: Any) -> str | None:
    if isinstance(value, bool):
        return None
    text = str(value or "").strip().lower()
    text = SIZING_ALIASES.get(text, text)
    return text if text in ("fixed", "hug", "fill") else None


def number(value: Any) -> Any:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value
    match = NUMBER.match(str(value or "").strip())
    if not match:
        return value
    text = match.group(0)
    return float(text) if "." in text else int(text)


def normalize_props(node: dict[str, Any], layout_prefixes: list[str] | None = None,
                    flow_parents: set[str] | None = None) -> dict[str, Any]:
    props = dict(node.get("properties") or {})
    ref = str(node.get("figmaRef") or "")
    parent_ref = str(node.get("parentRef") or "")
    is_text = node.get("type") == "text"
    text = None
    if is_text:
        text = props.pop("characters", node.get("text", ""))
        for key in ("sizingH", "sizingV"):
            if key in props:
                value = sizing_value(props[key])
                if value:
                    props[key] = value
                else:
                    props.pop(key, None)
        if "textAutoResize" in props:
            raw_resize = str(props["textAutoResize"]).lower()
            props["textAutoResize"] = AUTORESIZE_ALIASES.get(raw_resize, props["textAutoResize"])
        if props.get("textAutoResize") == "widthAndHeight":
            # Figma's width is the measured advance width of the run; a box that
            # may shrink re-wraps copy the source displays on one line.
            props["textAutoResize"] = "none"
    if layout_prefixes is not None:
        def allowed(value: str) -> bool:
            return any(value == prefix or value.startswith(prefix + ";")
                       or value.startswith(prefix + "/")
                       for prefix in layout_prefixes)
        keep_layout = allowed(ref)
        if flow_parents is not None:
            # The filter says which refs may keep a layout; the spec's own
            # decision says which parent actually ended up with one. A ref that
            # was filtered out of the plan, or placed outside its parent's flow,
            # is not a parent `fill` can measure against.
            keep_fill = parent_ref in flow_parents
        else:
            keep_fill = allowed(parent_ref)
        if not keep_layout:
            # Static ports strip auto layout from the parent, so sizingH/V
            # would need an auto layout parent that no longer exists.
            props = {key: value for key, value in props.items() if key not in LAYOUT_KEYS}
        elif not keep_fill:
            props = {key: value for key, value in props.items()
                     if key not in ("sizingH", "sizingV", "absolute")}
    if node.get("visible") is False:
        props["visible"] = False
    for key in ("fontSize", "letterSpacing", "rotation",
                "gap", "crossGap", "opacity", "strokeWeight", "cornerRadius"):
        if props.get(key) is not None:
            props[key] = number(props[key])
    padding = props.get("padding")
    if isinstance(padding, list):
        props["padding"] = [number(value) for value in padding]
    line_height = props.get("lineHeight")
    if line_height is not None and str(line_height) != "auto":
        if not (isinstance(line_height, str) and line_height.endswith("%" )):
            numeric = number(line_height)
            if isinstance(numeric, (int, float)) and not isinstance(numeric, bool):
                props["lineHeight"] = numeric
            else:
                props.pop("lineHeight", None)
    return {"props": {k: v for k, v in props.items() if v is not None}, "text": text}


def call_order(nodes: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """The spec in the only order that can be built: every parent first.

    `create_node` needs its parent's FigCraft id, so a node whose spec order
    puts it before its parent has no parent to be created into. The relative
    x/y is then computed against a box that does not exist yet, which is what
    puts a child somewhere other than where its parent is.
    """
    by_rank = sorted(nodes.values(), key=lambda item: (int(item.get("dfsIndex", 0)),
                                                       int(item.get("depth") or 0),
                                                       item["figmaRef"]))
    ordered: list[dict[str, Any]] = []
    placed: set[str] = set()
    pending = list(by_rank)
    while pending:
        ready = [node for node in pending
                 if node.get("parentRef") in (None, "")
                 or node.get("parentRef") in placed]
        if not ready:
            blocked = ", ".join(f"{node['figmaRef']}->{node.get('parentRef')}"
                                for node in pending[:5])
            raise ValueError(f"spec is not a tree: no creatable parent for {blocked}")
        for node in ready:
            ordered.append(node)
            placed.add(node["figmaRef"])
        pending = [node for node in pending if node not in ready]
    return ordered


def flow_parent_refs(spec: dict[str, Any],
                     layout_prefixes: list[str] | None) -> set[str] | None:
    """The refs the plan says own a layout, or None for a spec without one.

    Both of the plan's modes own a layout: a `flow` parent got one because a
    flow parent created it that way, a `flexible` parent owns the one it was
    built with. Reading `flexible` alone answers "is this parent laid out by
    someone else" rather than "can a child fill against this parent", so an
    all-absolute port — where nothing is in a flow — would drop every `fill`.
    """
    layout = spec.get("layout")
    if not isinstance(layout, dict):
        return None
    refs = [ref for key in ("flow", "flexible") for ref in (layout.get(key) or [])]
    if not refs and not any(isinstance(layout.get(key), list) for key in ("flow", "flexible")):
        return None
    return {str(ref) for ref in refs}


def make_calls(spec: dict[str, Any], root_id: str | None, document: str | None,
               layout_prefixes: list[str] | None = None) -> list[dict[str, Any]]:
    nodes = {item["figmaRef"]: item for item in spec.get("nodes", [])}
    ordered = call_order(nodes)
    # Which refs the plan let own a flow. A child may only ask to fill if its
    # parent is one of them, whatever the raw filter list says.
    flow_parents = flow_parent_refs(spec, layout_prefixes)
    calls: list[dict[str, Any]] = []
    placed_ids: dict[str, Any] = {}
    for node in ordered:
        # The parent has already been created with the id `apply_calls` will
        # reuse for it, so this id is the real one, not a guess.
        geometry = dict(node.get("geometry", {}))
        parent_geometry = placed_ids.get(node.get("parentRef"), {})
        for axis in ("x", "y"):
            value = geometry.get(axis)
            parent_value = parent_geometry.get(axis)
            if isinstance(value, (int, float)) and isinstance(parent_value, (int, float)):
                geometry[axis] = value - parent_value
        placed_ids[node["figmaRef"]] = dict(node.get("geometry", {}))
        normalized = normalize_props(node, layout_prefixes, flow_parents)
        call: dict[str, Any] = {
            "type": node["type"],
            "name": node.get("name") or node["figmaRef"],
            "x": geometry.get("x"),
            "y": geometry.get("y"),
            "width": geometry.get("width"),
            "height": geometry.get("height"),
            "props": normalized["props"],
            "index": node.get("index"),
            "select": False,
            "_figmaRef": node["figmaRef"],
            "_parentRef": node.get("parentRef"),
            "_visible": node.get("visible", True),
        }
        # Where this layer's own box sat in the frame, straight from the spec.
        # `geometry` above is already parent space; these two keys let the
        # writer tell the two apart instead of guessing.
        call["_parentGeometry"] = dict(parent_geometry)
        call["_rootRelative"] = False
        if normalized["text"] is not None:
            call["text"] = normalized["text"]
        if node.get("path"):
            call["path"] = node["path"]
        if document:
            call["document"] = document
        calls.append(call)
    if root_id:
        for call in calls:
            if call["_parentRef"] is None:
                call["parent"] = root_id
    return calls


def created_id(result: Any) -> Any:
    if not isinstance(result, dict):
        return None
    node = result.get("node")
    if isinstance(node, dict) and node.get("id") is not None:
        return node["id"]
    if result.get("id") is not None:
        return result["id"]
    return None


def needs_empty_fills(args: dict[str, Any]) -> bool:
    """True when the spec asked for no fill at all on a container.

    Only frame-like types get an implicit white fill from `create_node`; text
    and vectors are left alone because their fill is their ink.
    """
    if args.get("type") not in ("frame", "component", "section", "slice"):
        return False
    props = args.get("props") or {}
    # The spec may omit `fills` entirely rather than send an empty list; both
    # mean "Figma paints nothing here", and `create_node` would add white.
    return not props.get("fills")


def clean_call(call: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in call.items()
            if not key.startswith("_") and value is not None}





def degenerate_axis(args: dict[str, Any]) -> bool:
    """True for a line that is flat on exactly one axis and long on the other.

    A separator is drawn as a line: zero across, a few pixels long. Only that
    shape loses a dimension on `create_node`; a zero-size frame is a real
    placeholder and is left alone.
    """
    if args.get("type") != "line":
        return False
    width, height = args.get("width"), args.get("height")
    if not isinstance(width, (int, float)) or not isinstance(height, (int, float)):
        return False
    return (width == 0) != (height == 0)


def positioned(payload: dict[str, Any], call: dict[str, Any]) -> None:
    """Put one payload's x/y in its parent's space.

    `make_calls` subtracts `node["geometry"]` (root space) and writes the result
    into the call, so the call already talks parent space and must NOT be
    localized a second time — subtracting again lands the child outside its
    parent while every number stays legal. What can still be root space is a
    call whose offset came from the node's `_abs` entry, so that case is
    detected and converted here rather than assumed away.
    """
    if not call.get("_rootRelative"):
        return
    parent_geometry = call.get("_parentGeometry") or {}
    for axis in ("x", "y"):
        value = payload.get(axis)
        parent_value = parent_geometry.get(axis)
        if isinstance(value, (int, float)) and isinstance(parent_value, (int, float)):
            payload[axis] = value - parent_value


def roots_detached(calls: list[dict[str, Any]], ids: dict[str, Any],
                   opts: argparse.Namespace) -> list[str]:
    """Layers whose absolute position is not inside the root layer's box.

    `enforce_box` reads `x`/`y` back through `fields`, and a deeply nested child
    handed root-space numbers still returns those numbers, so read-back alone
    cannot tell a misplaced subtree from a placed one. Comparing every created
    layer's `absoluteBounds` against the root's box can: a layer is either in
    the frame or it is not. Returns the detections rather than a bool so the
    caller can report which parent chain is wrong.
    """
    root_id = ids.get(next((call["_figmaRef"] for call in calls
                            if call.get("_parentRef") is None), "")) or opts.root_id
    if root_id is None:
        return []
    detected: list[str] = []
    with Client(client_name="figma-to-figcraft-containment") as client:
        def bounds(layer: Any) -> dict[str, Any] | None:
            payload = client.tool(REQUEST_TOOL, {
                "command": "node.get",
                "params": {"id": layer, "fields": ["id", "absoluteBounds"]}})
            node = payload.get("node") if isinstance(payload, dict) else None
            node = node if isinstance(node, dict) else (payload if isinstance(payload, dict) else {})
            for key in ("absoluteBounds", "absBox"):
                box = node.get(key)
                if isinstance(box, dict):
                    return box
            return None

        frame = bounds(root_id)
        if not frame:
            return []
        for ref, layer in ids.items():
            box = bounds(layer)
            if not box:
                continue
            outside = []
            for axis, size in (("x", "width"), ("y", "height")):
                low, span = frame.get(axis), frame.get(size)
                value, extent = box.get(axis), box.get(size)
                if not all(isinstance(item, (int, float))
                           for item in (low, span, value, extent)):
                    continue
                # Sub-pixel slack: a rounded edge is not a misplaced layer.
                if value < low - 1 or value + extent > low + span + 1:
                    outside.append(axis)
            if outside:
                detected.append(f"{ref}: {','.join(outside)} outside the root box "
                                f"{ {key: box.get(key) for key in ('x', 'y')} } vs "
                                f"{ {key: frame.get(key) for key in ('x', 'y')} }")
    return detected


def tree_calls(calls: list[dict[str, Any]], ids: dict[str, Any],
               opts: argparse.Namespace) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """One call per top-level layer, each carrying its subtree as `children`.

    `create_node` accepts nested `children` and builds them in the same undo
    step, so a parent chain costs one round trip instead of one per node. The
    spec's flat order and its `parent` ids describe the same shape; nesting
    only needs the second one, and x/y is already relative to that parent.

    The call and its ref tree are returned together: the call is what FigCraft
    gets, the tree is what names each id in the mirrored result.
    """
    payloads: dict[str, dict[str, Any]] = {}
    refs: dict[str, dict[str, Any]] = {}
    for call in calls:
        payload = clean_call(call)
        for key in ("parent", "index", "select"):
            payload.pop(key, None)
        positioned(payload, call)
        payloads[call["_figmaRef"]] = payload
        refs[call["_figmaRef"]] = {"figmaRef": call["_figmaRef"], "children": []}
    roots: list[dict[str, Any]] = []
    root_refs: list[dict[str, Any]] = []
    for call in calls:
        ref = call["_figmaRef"]
        parent_ref = call.get("_parentRef")
        if parent_ref in payloads:
            payloads[parent_ref].setdefault("children", []).append(payloads[ref])
            refs[parent_ref]["children"].append(refs[ref])
        else:
            payloads[ref]["parent"] = ids.get(parent_ref) or opts.root_id
            roots.append(payloads[ref])
            root_refs.append(refs[ref])
    return list(zip(roots, root_refs))


def map_ids(ref: str, tree: dict[str, Any], result: dict[str, Any],
            ids: dict[str, Any], errors: list[str]) -> None:
    """Walk the mirrored result and record every new layer's id by figmaRef.

    `create_node` returns `{id, children: [{id, children?}, ...]}` in the order
    the children were asked for, so the ref tree names each new layer without a
    read-back per node.
    """
    created = result.get("node") if isinstance(result, dict) else None
    new_id = created.get("id") if isinstance(created, dict) else None
    if new_id is None:
        errors.append(f"{ref}: create_node returned no id")
        return
    ids[ref] = new_id
    made = list(result.get("children") or [])
    asked = list(tree.get("children") or [])
    if len(made) != len(asked):
        errors.append(f"{ref}: asked for {len(asked)} children, got {len(made)} back")
    for child, made_child in zip(asked, made):
        if not isinstance(made_child, dict) or made_child.get("id") is None:
            errors.append(f"{child['figmaRef']}: no id in the result")
            continue
        map_ids(child["figmaRef"], child,
                {"node": made_child, "children": made_child.get("children") or []},
                ids, errors)


def apply_tree(call: dict[str, Any], tree: dict[str, Any], client: Any,
               ids: dict[str, Any], errors: list[str]) -> None:
    args = dict(call)
    if not args.get("props"):
        args.pop("props", None)
    try:
        result = client.tool(CREATE_TOOL, args)
    except RuntimeError as exc:
        errors.append(f"{tree['figmaRef']}: create failed: {exc}")
        return
    map_ids(tree["figmaRef"], tree, result, ids, errors)


def apply_calls(calls: list[dict[str, Any]], ids: dict[str, Any], opts: argparse.Namespace) -> list[str]:
    errors: list[str] = []
    with Client(client_name="figma-to-figcraft") as client:
        for call in calls:
            parent = call.pop("parent", None)
            if parent is None:
                parent = ids.get(call["_parentRef"]) or opts.root_id
            if parent is None:
                errors.append(f"{call['_figmaRef']}: no parent id")
                continue
            args = clean_call(call)
            args["parent"] = parent
            if not args.get("props"):
                args.pop("props", None)
            result = client.tool(CREATE_TOOL, args)
            new_id = created_id(result)
            if new_id is None:
                errors.append(f"{call['_figmaRef']}: create_node returned no id")
                continue
            ids[call["_figmaRef"]] = new_id
            errors.extend(enforce_box(client, args, new_id, call["_figmaRef"]))
            if degenerate_axis(args):
                # `create_node` drops one dimension of a line whose other is
                # zero: a vertical 0x17 separator arrives 0x0 and paints nothing.
                # `node.set` keeps it, so the box is restored right after.
                try:
                    client.tool("run_command", {"command": "node.set", "params": {
                        "id": new_id, "width": args.get("width"),
                        "height": args.get("height")}})
                except RuntimeError as exc:
                    errors.append(f"{call['_figmaRef']}: restore size failed: {exc}")
            if needs_empty_fills(args):
                # `create_node` leaves a new frame with one white solid fill.
                # A node that Figma paints with nothing then exports as a white
                # card, which reads as a wrong background rather than a missing
                # one, so the fill has to be cleared explicitly.
                try:
                    client.tool("run_command", {"command": "node.set",
                                                "params": {"id": new_id, "fills": []}})
                except RuntimeError as exc:
                    errors.append(f"{call['_figmaRef']}: clear fills failed: {exc}")
    return errors


def post_fix(client: Any, call: dict[str, Any], new_id: Any) -> list[str]:
    """The repairs `create_node` cannot express, for one layer."""
    errors: list[str] = []
    args = clean_call(call)
    args.pop("parent", None)
    errors.extend(enforce_box(client, args, new_id, call["_figmaRef"]))
    if degenerate_axis(args):
        # `create_node` drops one dimension of a line whose other is zero: a
        # vertical 0x17 separator arrives 0x0 and paints nothing. `node.set`
        # keeps it, so the box is restored right after.
        try:
            client.tool("run_command", {"command": "node.set", "params": {
                "id": new_id, "width": args.get("width"),
                "height": args.get("height")}})
        except RuntimeError as exc:
            errors.append(f"{call['_figmaRef']}: restore size failed: {exc}")
    if needs_empty_fills(args):
        # `create_node` leaves a new frame with one white solid fill. A node
        # that Figma paints with nothing then exports as a white card, which
        # reads as a wrong background rather than a missing one.
        try:
            client.tool("run_command", {"command": "node.set",
                                        "params": {"id": new_id, "fills": []}})
        except RuntimeError as exc:
            errors.append(f"{call['_figmaRef']}: clear fills failed: {exc}")
    return errors


def apply_batched(calls: list[dict[str, Any]], ids: dict[str, Any],
                  opts: argparse.Namespace) -> list[str]:
    """Create one rooted subtree per round trip, then repair layer by layer."""
    errors: list[str] = []
    trees = tree_calls(calls, ids, opts)
    by_ref = {call["_figmaRef"]: call for call in calls}
    if not trees:
        return errors
    with Client(client_name="figma-to-figcraft") as client:
        for call, tree in trees:
            apply_tree(call, tree, client, ids, errors)
    # Repairs need a real layer, and a refused create leaves none to fix.
    pending = [(ref, call) for ref, call in by_ref.items() if ref in ids]
    if not pending:
        return errors
    with Client(client_name="figma-to-figcraft-fixes") as client:
        for ref, call in pending:
            errors.extend(post_fix(client, call, ids[ref]))
    return errors


BOX_KEYS = ("x", "y", "width", "height")
BOX_TOLERANCE = 0.01


def box_to_enforce(args: dict[str, Any]) -> dict[str, Any]:
    """The part of a call's box FigCraft is expected to keep as asked.

    A hug axis is the frame adopting the size of its auto layout content, so it
    is the one number that legitimately differs from the spec. Everything else
    is an explicit claim and has to survive creation.
    """
    props = args.get("props") or {}
    wanted = {key: args.get(key) for key in BOX_KEYS
              if isinstance(args.get(key), (int, float))
              and not isinstance(args.get(key), bool)}
    for axis, key in (("sizingH", "width"), ("sizingV", "height")):
        if props.get(axis) == "hug":
            wanted.pop(key, None)
    return wanted


def enforce_box(client: Any, args: dict[str, Any], new_id: Any, ref: str) -> list[str]:
    """Put the layer where the spec said, and prove it from the layer itself.

    A frame that carries auto layout lays its children out on its own; the
    child's x/y is then its flow position, not the one the spec asked for, so
    an absolute slot needs the `absolute` flag to keep its transform. Reading
    the boxes back is what turns a silent 32px offset into a reported one.
    """
    wanted = box_to_enforce(args)
    fields = ["id", *BOX_KEYS]
    drift: list[str] = []
    for _ in range(2):
        try:
            payload = client.tool(REQUEST_TOOL, {"command": "node.get",
                                                 "params": {"id": new_id, "fields": fields}})
        except RuntimeError as exc:
            return [f"{ref}: read back failed: {exc}"]
        node = payload.get("node") if isinstance(payload, dict) else None
        node = node if isinstance(node, dict) else (payload if isinstance(payload, dict) else {})
        drift = [key for key, value in wanted.items()
                 if isinstance(node.get(key), (int, float))
                 and abs(float(node[key]) - float(value)) > BOX_TOLERANCE]
        if not drift:
            return []
        params: dict[str, Any] = {"id": new_id}
        params.update({key: wanted[key] for key in drift})
        if "x" in drift or "y" in drift:
            # The parent lays its children out on its own, so the offset only
            # holds when the child is taken out of that flow.
            params["absolute"] = True
        try:
            client.tool("run_command", {"command": "node.set", "params": params})
        except RuntimeError as exc:
            return [f"{ref}: placing {drift} failed: {exc}"]
    return [f"{ref}: asked {wanted}, FigCraft kept "
            f"{ {key: node.get(key) for key in drift} } for {drift}"]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workdir", required=True)
    parser.add_argument("--spec", default="build-spec.json")
    parser.add_argument("--root-id", help="FigCraft parent id for top-level nodes")
    parser.add_argument("--document", help="open FigCraft document id or path")
    parser.add_argument("--layout-filter", help="JSON list of figmaRef prefixes allowed to keep auto-layout props")
    parser.add_argument("--apply", action="store_true", help="create layers in FigCraft")
    parser.add_argument("--batch", default="tree", choices=("tree", "single"),
                        help="tree: one call per root with nested children; single: one call per layer")
    parser.add_argument("--result", default="build-direct-result.json")
    opts = parser.parse_args(argv)

    workdir = Path(opts.workdir).expanduser().resolve()
    spec_path = (workdir / opts.spec).resolve() if not Path(opts.spec).is_absolute() else Path(opts.spec)
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    layout_prefixes = None
    if opts.layout_filter:
        # `--spec` is relative to the work directory, so the filter is too; a
        # path from the shell's cwd would silently read the wrong file.
        filter_path = Path(opts.layout_filter).expanduser()
        if not filter_path.is_absolute():
            filter_path = workdir / filter_path
        layout_prefixes = json.loads(filter_path.read_text(encoding="utf-8"))
        if not isinstance(layout_prefixes, list):
            raise SystemExit("build_direct: --layout-filter must contain a JSON list")
    calls = make_calls(spec, opts.root_id if opts.apply else None, opts.document, layout_prefixes)
    errors: list[str] = []
    ids: dict[str, Any] = {}
    if opts.apply:
        if not opts.root_id:
            raise SystemExit("build_direct: --root-id is required with --apply")
        if opts.batch == "tree":
            errors = apply_batched(calls, ids, opts)
            if not errors and ids:
                # The build reports pass on whatever it managed to create, so a
                # subtree that landed outside the frame would ship silently.
                # Every retry round is checked, including the last one.
                errors = roots_detached(calls, ids, opts)
        else:
            errors = apply_calls(calls, ids, opts)

    result = {
        "version": 1,
        "mode": "apply" if opts.apply else "dry-run",
        "sourceSpec": str(spec_path),
        "layoutFilter": layout_prefixes,
        "parent": opts.root_id,
        "callCount": len(calls),
        "calls": [clean_call(call) for call in calls],
        "ids": ids,
        "createdCount": len(ids),
        "errors": errors,
    }
    out = (workdir / opts.result).resolve() if not Path(opts.result).is_absolute() else Path(opts.result)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps({"status": "fail" if errors else "pass", "mode": result["mode"],
                      "callCount": result["callCount"], "createdCount": result["createdCount"],
                      "result": str(out), "errors": errors}, indent=2, ensure_ascii=False))
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
