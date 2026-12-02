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


def normalize_props(node: dict[str, Any], layout_prefixes: list[str] | None = None) -> dict[str, Any]:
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


def make_calls(spec: dict[str, Any], root_id: str | None, document: str | None,
               layout_prefixes: list[str] | None = None) -> list[dict[str, Any]]:
    nodes = {item["figmaRef"]: item for item in spec.get("nodes", [])}
    ordered = call_order(nodes)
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
        normalized = normalize_props(node, layout_prefixes)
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
    parser.add_argument("--result", default="build-direct-result.json")
    opts = parser.parse_args(argv)

    workdir = Path(opts.workdir).expanduser().resolve()
    spec_path = (workdir / opts.spec).resolve() if not Path(opts.spec).is_absolute() else Path(opts.spec)
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    layout_prefixes = None
    if opts.layout_filter:
        filter_path = Path(opts.layout_filter).expanduser().resolve()
        layout_prefixes = json.loads(filter_path.read_text(encoding="utf-8"))
        if not isinstance(layout_prefixes, list):
            raise SystemExit("build_direct: --layout-filter must contain a JSON list")
    calls = make_calls(spec, opts.root_id if opts.apply else None, opts.document, layout_prefixes)
    errors: list[str] = []
    ids: dict[str, Any] = {}
    if opts.apply:
        if not opts.root_id:
            raise SystemExit("build_direct: --root-id is required with --apply")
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
