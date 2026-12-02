#!/usr/bin/env python3
"""JSON-backed state and repeatable commands for a FigCraft port.

The state file is the single place for root/page ids, node aliases, imported
icon boxes, reference/export paths, compare settings, offsets and save path.
Use its subcommands instead of writing inline Python for ids, offsets or
one-off icon fixes.

    port_state.py init --state work/port-state.json --workdir work \
      --file-key KEY --node-id 2966:2712 --page-id 598 --root-id 599 \
      --reference work/reference.png --export work/figcraft.png \
      --density 0.8 --tolerance 24 --export-width 1024

    port_state.py node add --key title --id 662 --kind text --parent 661
    port_state.py node import --file work/nodes.json
    port_state.py icon add --key reservations --frame 776 --group 777 \
      --asset book-minus.svg --bbox 18,340,12,16
    port_state.py icons check
    port_state.py icons fix --dry-run
    port_state.py compare
    port_state.py offsets check
    port_state.py offsets apply-all
    port_state.py metrics --mode dark --roi 6,266,29,291
    port_state.py save --path "work/Design.figcraft"
    port_state.py report
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))

from mcp_client import Client  # noqa: E402
from text_fit import check as text_fit_check  # noqa: E402

STATE_VERSION = 1


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def state_path_arg(args: argparse.Namespace) -> Path:
    """Resolve --state without ever defaulting to the home directory."""
    value = getattr(args, "state", None)
    if value:
        path = Path(value).expanduser().resolve()
    else:
        workdir = getattr(args, "workdir", None) or os.environ.get("FIGPORT_WORKDIR")
        if not workdir:
            raise SystemExit(
                "pass --state <workdir>/port-state.json or set FIGPORT_WORKDIR; "
                "there is no home-directory default"
            )
        path = (Path(workdir).expanduser().resolve() / "port-state.json")
    if path.parent == Path.home().resolve():
        raise SystemExit(
            f"refuse to keep port state directly in the home directory: {path}. "
            "Use a project workdir instead."
        )
    return path


def load_state(path: Path) -> dict:
    if not path.is_file():
        raise SystemExit(f"state file not found: {path}. Run `port_state.py init` first.")
    with path.open(encoding="utf-8") as handle:
        state = json.load(handle)
    if state.get("version") != STATE_VERSION:
        raise SystemExit(f"unsupported state version: {state.get('version')}")
    return state


def write_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as handle:
        json.dump(state, handle, indent=2, ensure_ascii=False, sort_keys=True)
        handle.write("\n")
    tmp.replace(path)


def absolute(path: str | Path, state_path: Path) -> str:
    value = Path(path).expanduser()
    if not value.is_absolute():
        value = (state_path.parent / value).resolve()
    return str(value)


def node_id(state: dict, value) -> int:
    """Accept a numeric id or a node alias from state['nodes']."""
    if isinstance(value, int):
        return value
    text = str(value)
    if text in state.get("nodes", {}):
        return int(state["nodes"][text]["id"])
    return int(text)


def key_for_id(state: dict, wanted: int) -> str | None:
    for key, entry in state.get("nodes", {}).items():
        if entry.get("id") == wanted:
            return key
    return None


def bbox(value: str) -> list[float]:
    parts = [float(part) for part in value.split(",")]
    if len(parts) != 4:
        raise argparse.ArgumentTypeError("--bbox expects X,Y,W,H")
    if parts[2] <= 0 or parts[3] <= 0:
        raise argparse.ArgumentTypeError("bbox width and height must be positive")
    return parts


def roi(value: str) -> list[int]:
    parts = [int(part) for part in value.split(",")]
    if len(parts) != 4:
        raise argparse.ArgumentTypeError("--roi expects X0,Y0,X1,Y1")
    return parts


def cmd_init(args: argparse.Namespace) -> int:
    state_path = state_path_arg(args)
    if state_path.exists() and not args.force:
        raise SystemExit(f"state file already exists: {state_path}. Use --force to replace it.")
    workdir = Path(args.workdir).expanduser().resolve()
    figma_map_path = workdir / "figma-map.json"
    plan_path = workdir / "figcraft-plan.json"
    if figma_map_path.is_file() and plan_path.is_file():
        with figma_map_path.open(encoding="utf-8") as handle:
            figma_map = json.load(handle)
        with plan_path.open(encoding="utf-8") as handle:
            figcraft_plan = json.load(handle)
        text_fit_report = text_fit_check(
            figma_map, figcraft_plan, workdir=workdir,
            min_slack=args.min_text_slack,
        )
    else:
        text_fit_report = {
            "status": "not-computed",
            "checked": 0,
            "skipped": [],
            "risks": [{
                "key": "mapping",
                "status": "not-computed",
                "reasons": ["figma-map.json or figcraft-plan.json is missing"],
            }],
        }
    state = {
        "version": STATE_VERSION,
        "createdAt": now(),
        "workdir": str(workdir),
        "fileKey": args.file_key,
        "nodeId": args.node_id,
        "pageId": args.page_id,
        "rootId": args.root_id,
        "reference": absolute(args.reference, state_path),
        "export": absolute(args.export, state_path),
        "density": args.density,
        "tolerance": args.tolerance,
        "exportWidth": args.export_width,
        "savePath": absolute(args.save_path, state_path) if args.save_path else None,
        "nodes": {},
        "icons": {},
        "offsetHistory": [],
        "lastCompare": None,
        "checks": {"textFit": text_fit_report},
        "events": [{
            "at": now(), "event": "init",
            "textFit": text_fit_report["status"],
        }],
    }
    write_state(state_path, state)
    print(json.dumps({
        "state": str(state_path),
        "rootId": args.root_id,
        "textFit": {
            "status": text_fit_report["status"],
            "checked": text_fit_report["checked"],
            "risks": text_fit_report["risks"],
        },
    }))
    if text_fit_report["status"] == "fail" and not args.allow_text_fit_risk:
        return 1
    return 0


def cmd_node(args: argparse.Namespace) -> int:
    state_path = state_path_arg(args)
    state = load_state(state_path)

    if args.node_action == "add":
        if not args.key or args.id is None:
            raise SystemExit("node add requires --key and --id")
        entry = {"id": int(args.id)}
        for field in ("kind", "parent", "source", "note"):
            value = getattr(args, field)
            if value is not None:
                entry[field] = value
        if args.parent is not None:
            entry["parent"] = node_id(state, args.parent)
        if args.extra:
            entry.update(json.loads(args.extra))
        state.setdefault("nodes", {})[args.key] = entry
        state.setdefault("events", []).append(
            {"at": now(), "event": "node.add", "key": args.key, "id": entry["id"]}
        )
    elif args.node_action == "import":
        source = Path(args.file).expanduser().resolve()
        with source.open(encoding="utf-8") as handle:
            incoming = json.load(handle)
        if isinstance(incoming, list):
            incoming = {str(item["key"]): item for item in incoming}
        for key, entry in incoming.items():
            record = dict(entry)
            if "parent" in record:
                record["parent"] = node_id(state, record["parent"])
            state.setdefault("nodes", {})[str(key)] = record
        state.setdefault("events", []).append(
            {"at": now(), "event": "node.import", "file": str(source), "count": len(incoming)}
        )
    elif args.node_action == "list":
        print(json.dumps(state.get("nodes", {}), indent=2, sort_keys=True))
        return 0
    else:
        raise SystemExit(f"unknown node action: {args.node_action}")

    write_state(state_path, state)
    print(json.dumps({"nodes": len(state.get("nodes", {})), "state": str(state_path)}))
    return 0


def cmd_icon(args: argparse.Namespace) -> int:
    state_path = state_path_arg(args)
    state = load_state(state_path)

    if args.icon_action == "add":
        if not args.key or args.frame is None:
            raise SystemExit("icon add requires --key and --frame")
        entry = {
            "frame": int(args.frame),
            "group": int(args.group) if args.group is not None else None,
            "asset": args.asset,
            "bbox": args.bbox,
            "parent": node_id(state, args.parent) if args.parent else None,
        }
        state.setdefault("icons", {})[args.key] = entry
        state.setdefault("events", []).append(
            {"at": now(), "event": "icon.add", "key": args.key, "frame": entry["frame"]}
        )
    elif args.icon_action == "import":
        source = Path(args.file).expanduser().resolve()
        with source.open(encoding="utf-8") as handle:
            incoming = json.load(handle)
        if isinstance(incoming, list):
            incoming = {str(item["key"]): item for item in incoming}
        for key, entry in incoming.items():
            record = dict(entry)
            for field in ("frame", "group", "parent"):
                if record.get(field) is not None:
                    record[field] = node_id(state, record[field])
            state.setdefault("icons", {})[str(key)] = record
        state.setdefault("events", []).append(
            {"at": now(), "event": "icons.import", "file": str(source), "count": len(incoming)}
        )
    else:
        raise SystemExit(f"unknown icon action: {args.icon_action}")

    write_state(state_path, state)
    print(json.dumps({"icons": len(state["icons"]), "state": str(state_path)}))
    return 0

    selected = state.get("icons", {})
    if args.key:
        if args.key not in selected:
            raise SystemExit(f"unknown icon key: {args.key}")
        selected = {args.key: selected[args.key]}

    if args.icon_action == "list":
        print(json.dumps(selected, indent=2, sort_keys=True))
        return 0

    if args.icon_action == "check":
        report = {}
        with Client(port=args.port) as client:
            for key, entry in selected.items():
                frame = client.tool("get_node", {"id": entry["frame"]})
                bounds = frame.get("absoluteBounds") or {}
                children = frame.get("children") or []
                child = children[0] if children else None
                child_bounds = (child or {}).get("absoluteBounds") or {}
                exceeds = False
                if child_bounds and bounds:
                    exceeds = (
                        child_bounds.get("x", 0) < bounds.get("x", 0) - 0.01
                        or child_bounds.get("y", 0) < bounds.get("y", 0) - 0.01
                        or child_bounds.get("x", 0) + child_bounds.get("width", 0)
                        > bounds.get("x", 0) + bounds.get("width", 0) + 0.01
                        or child_bounds.get("y", 0) + child_bounds.get("height", 0)
                        > bounds.get("y", 0) + bounds.get("height", 0) + 0.01
                    )
                clip = frame.get("clip", True)
                report[key] = {
                    "frame": entry["frame"],
                    "group": entry.get("group") or (child or {}).get("id"),
                    "clip": clip,
                    "exceedsFrame": exceeds,
                    "needsFix": bool(exceeds and clip),
                    "frameBounds": bounds,
                    "childBounds": child_bounds,
                    "targetBbox": entry.get("bbox"),
                }
        print(json.dumps(report, indent=2, sort_keys=True))
        return 0

    if args.icon_action == "fix":
        results = []
        for key, entry in selected.items():
            if not entry.get("bbox"):
                results.append({"key": key, "skipped": "no bbox"})
                continue
            command = [
                sys.executable,
                str(SCRIPTS / "fix_imported_icon_frames.py"),
                "--frame", str(entry["frame"]),
                "--bbox", ",".join(str(part) for part in entry["bbox"]),
            ]
            if entry.get("group") is not None:
                command += ["--group", str(entry["group"])]
            if args.port is not None:
                command += ["--port", str(args.port)]
            if args.dry_run:
                command.append("--dry-run")
            if args.export:
                command += [
                    "--export-id", str(state["rootId"]),
                    "--export-path", absolute(state["export"], state_path),
                    "--export-size", f"{state.get('exportWidth') or '1024'}w",
                ]
            completed = subprocess.run(command, check=True, text=True, capture_output=True)
            results.append({
                "key": key,
                "frame": entry["frame"],
                "output": completed.stdout.strip(),
            })
            if not args.dry_run:
                state.setdefault("events", []).append(
                    {"at": now(), "event": "icon.fix", "key": key, "frame": entry["frame"]}
                )
        if not args.dry_run:
            write_state(state_path, state)
        print(json.dumps(results, indent=2))
        return 0

    raise SystemExit(f"unknown icon action: {args.icon_action}")


def export_width(state: dict) -> int:
    if state.get("exportWidth"):
        return int(state["exportWidth"])
    from PIL import Image

    with Image.open(state["reference"]) as image:
        return image.width


def cmd_compare(args: argparse.Namespace) -> int:
    state_path = state_path_arg(args)
    state = load_state(state_path)
    reference = absolute(state["reference"], state_path)
    export = absolute(state["export"], state_path)
    root = int(state["rootId"])
    width = export_width(state)

    with Client(port=args.port) as client:
        exported = client.tool("export", {
            "ids": [root], "path": export, "format": "png", "size": f"{width}w",
        })
        result = client.tool("compare_design", {
            "image": reference, "id": root,
            "density": state["density"], "tolerance": state["tolerance"],
        })

    differences = result.get("differences") or []
    summary = {
        "at": now(),
        "changedPercent": result.get("changedPercent"),
        "capture": result.get("capture"),
        "export": exported,
        "differences": differences,
        "positionDiffs": [
            diff for diff in differences if diff.get("kind") == "position"
        ],
        "offsetsAppliedAt": None,
    }
    state["lastCompare"] = summary
    state.setdefault("events", []).append(
        {"at": summary["at"], "event": "compare", "changedPercent": summary["changedPercent"]}
    )
    write_state(state_path, state)

    print(json.dumps({
        "changedPercent": summary["changedPercent"],
        "positionDiffs": [
            {
                "id": diff.get("id"),
                "key": key_for_id(state, diff.get("id")),
                "name": diff.get("name"),
                "offset": diff.get("offset"),
            }
            for diff in summary["positionDiffs"]
        ],
        "differenceCount": len(differences),
    }, indent=2))
    return 0


def cmd_offsets(args: argparse.Namespace) -> int:
    state_path = state_path_arg(args)
    state = load_state(state_path)

    if args.offsets_action == "check":
        last = state.get("lastCompare") or {}
        diffs = last.get("positionDiffs") or []
        print(json.dumps([{
            "id": diff.get("id"),
            "key": key_for_id(state, diff.get("id")),
            "name": diff.get("name"),
            "offset": diff.get("offset"),
            "appliedAt": last.get("offsetsAppliedAt"),
        } for diff in diffs], indent=2))
        return 0

    if args.offsets_action == "add":
        if args.id is None:
            raise SystemExit("offsets add requires --id")
        entry = {
            "id": node_id(state, args.id),
            "key": args.key,
            "dx": args.dx,
            "dy": args.dy,
            "reason": args.reason,
            "at": now(),
        }
        state.setdefault("offsetHistory", []).append(entry)
        with Client(port=args.port) as client:
            node = client.tool("get_node", {"id": entry["id"]})
            client.tool("run_command", {"command": "node.set", "params": {
                "ids": [entry["id"]],
                "x": node["x"] + args.dx,
                "y": node["y"] + args.dy,
                "width": node["width"],
                "height": node["height"],
            }})
        write_state(state_path, state)
        print(json.dumps(entry, indent=2))
        return 0

    if args.offsets_action == "apply-once":
        if not args.idempotent:
            raise SystemExit(
                "apply-once requires --idempotent; use apply-all for legacy behavior"
            )
        last = state.get("lastCompare") or {}
        diffs = last.get("positionDiffs") or []
        if not diffs:
            raise SystemExit("no position diffs in the last compare")
        baselines = state.setdefault("offsetBaselines", {})
        applied: List[dict] = []
        skipped: List[dict] = []
        with Client(port=args.port) as client:
            for diff in diffs:
                ident = diff.get("id")
                if ident is None:
                    continue
                offset = diff.get("offset") or {}
                dx, dy = float(offset.get("x", 0)), float(offset.get("y", 0))
                if not dx and not dy:
                    continue
                node = client.tool("get_node", {"id": ident})
                baseline = baselines.get(str(ident))
                if baseline is None:
                    baseline = {"x": float(node["x"]), "y": float(node["y"]), "at": now()}
                    baselines[str(ident)] = baseline
                target_x, target_y = baseline["x"] + dx, baseline["y"] + dy
                if abs(float(node["x"]) - target_x) < 0.01 and \
                        abs(float(node["y"]) - target_y) < 0.01:
                    skipped.append({"id": ident, "key": key_for_id(state, ident),
                                    "reason": "already applied"})
                    continue
                client.tool("run_command", {"command": "node.set", "params": {
                    "ids": [ident],
                    "x": target_x,
                    "y": target_y,
                    "width": node["width"],
                    "height": node["height"],
                }})
                applied.append({
                    "id": ident, "key": key_for_id(state, ident),
                    "name": diff.get("name"), "dx": dx, "dy": dy,
                    "baseline": {"x": baseline["x"], "y": baseline["y"]},
                    "at": now(),
                })
        state["offsetHistory"] = state.get("offsetHistory", []) + applied
        state["lastCompare"]["offsetsAppliedAt"] = now()
        state.setdefault("events", []).append({
            "at": state["lastCompare"]["offsetsAppliedAt"],
            "event": "offsets.apply-once",
            "applied": len(applied), "skipped": len(skipped),
        })
        write_state(state_path, state)
        print(json.dumps({"applied": applied, "skipped": skipped}, indent=2))
        return 0

    if args.offsets_action == "apply-all":
        last = state.get("lastCompare") or {}
        diffs = last.get("positionDiffs") or []
        if not diffs:
            raise SystemExit("no position diffs in the last compare")
        if last.get("offsetsAppliedAt") and not args.force:
            raise SystemExit(
                f"offsets already applied at {last['offsetsAppliedAt']}. "
                "Run compare again or use --force."
            )
        applied = []
        with Client(port=args.port) as client:
            for diff in diffs:
                ident = diff.get("id")
                offset = diff.get("offset") or {}
                dx, dy = float(offset.get("x", 0)), float(offset.get("y", 0))
                if not dx and not dy:
                    continue
                node = client.tool("get_node", {"id": ident})
                client.tool("run_command", {"command": "node.set", "params": {
                    "ids": [ident],
                    "x": node["x"] + dx,
                    "y": node["y"] + dy,
                    "width": node["width"],
                    "height": node["height"],
                }})
                applied.append({
                    "id": ident, "key": key_for_id(state, ident),
                    "name": diff.get("name"), "dx": dx, "dy": dy, "at": now(),
                })
        state["offsetHistory"] = state.get("offsetHistory", []) + applied
        state["lastCompare"]["offsetsAppliedAt"] = now()
        write_state(state_path, state)
        print(json.dumps(applied, indent=2))
        return 0

    raise SystemExit(f"unknown offsets action: {args.offsets_action}")


def cmd_metrics(args: argparse.Namespace) -> int:
    state_path = state_path_arg(args)
    state = load_state(state_path)
    command = [
        sys.executable, str(SCRIPTS / "image_metrics.py"),
        absolute(state["reference"], state_path),
        absolute(state["export"], state_path),
    ]
    if args.mode == "dark":
        command += ["--dark", "--dark-threshold", str(args.dark_threshold)]
    elif args.mode == "color":
        command += ["--color", args.color]
    elif args.mode == "gradient":
        command += ["--gradient", args.gradient_from, args.gradient_to]
    if args.roi:
        command += ["--roi", ",".join(str(part) for part in args.roi)]
    if args.tolerance is not None:
        command += ["--tolerance", str(args.tolerance)]
    if args.density is not None:
        command += ["--density", str(args.density)]
    if args.bands:
        command += ["--bands", str(args.bands)]
    return subprocess.run(command, check=True).returncode


def cmd_save(args: argparse.Namespace) -> int:
    state_path = state_path_arg(args)
    state = load_state(state_path)
    path = absolute(args.path or state.get("savePath") or
                    f"{state['workdir']}/saved.figcraft", state_path)
    with Client(port=args.port) as client:
        result = client.tool("save_file", {"path": path})
    state["savePath"] = path
    state.setdefault("events", []).append(
        {"at": now(), "event": "save", "path": path}
    )
    write_state(state_path, state)
    print(json.dumps(result, indent=2))
    return 0


def cmd_report(args: argparse.Namespace) -> int:
    state_path = state_path_arg(args)
    state = load_state(state_path)
    last = state.get("lastCompare") or {}
    print(json.dumps({
        "state": str(state_path),
        "fileKey": state.get("fileKey"),
        "nodeId": state.get("nodeId"),
        "pageId": state.get("pageId"),
        "rootId": state.get("rootId"),
        "reference": state.get("reference"),
        "export": state.get("export"),
        "density": state.get("density"),
        "tolerance": state.get("tolerance"),
        "savePath": state.get("savePath"),
        "nodeCount": len(state.get("nodes", {})),
        "iconCount": len(state.get("icons", {})),
        "appliedOffsets": len(state.get("offsetHistory", [])),
        "changedPercent": last.get("changedPercent"),
        "positionDiffs": len(last.get("positionDiffs") or []),
        "lastComparedAt": last.get("at"),
    }, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--state", default=None,
        help="state JSON path; defaults to <workdir>/port-state.json or FIGPORT_WORKDIR",
    )
    parser.add_argument("--port", type=int, default=None, help="FigCraft control port")
    sub = parser.add_subparsers(dest="command", required=True)

    init = sub.add_parser("init")
    init.add_argument("--workdir", required=True)
    init.add_argument("--file-key", required=True)
    init.add_argument("--node-id", required=True)
    init.add_argument("--page-id", type=int, required=True)
    init.add_argument("--root-id", type=int, required=True)
    init.add_argument("--reference", required=True)
    init.add_argument("--export", required=True)
    init.add_argument("--density", type=float, required=True)
    init.add_argument("--tolerance", type=float, default=24)
    init.add_argument("--export-width", type=int)
    init.add_argument("--save-path")
    init.add_argument("--min-text-slack", type=float, default=2.0)
    init.add_argument("--allow-text-fit-risk", action="store_true")
    init.add_argument("--force", action="store_true")
    init.set_defaults(func=cmd_init)

    node = sub.add_parser("node")
    node_sub = node.add_subparsers(dest="node_action", required=True)
    add = node_sub.add_parser("add")
    add.add_argument("--key", required=True)
    add.add_argument("--id", type=int, required=True)
    add.add_argument("--kind")
    add.add_argument("--parent")
    add.add_argument("--source")
    add.add_argument("--note")
    add.add_argument("--extra")
    node_sub.add_parser("import").add_argument("--file", required=True)
    node_sub.add_parser("list")
    node.set_defaults(func=cmd_node)

    icon = sub.add_parser("icons", aliases=["icon"])
    icon_sub = icon.add_subparsers(dest="icon_action", required=True)
    add = icon_sub.add_parser("add")
    add.add_argument("--key", required=True)
    add.add_argument("--frame", type=int, required=True)
    add.add_argument("--group", type=int)
    add.add_argument("--asset")
    add.add_argument("--bbox", type=bbox)
    add.add_argument("--parent")
    icon_sub.add_parser("import").add_argument("--file", required=True)
    for action in ("list", "check", "fix"):
        item = icon_sub.add_parser(action)
        item.add_argument("--key")
        if action == "fix":
            item.add_argument("--dry-run", action="store_true")
            item.add_argument("--export", action="store_true")
    icon.set_defaults(func=cmd_icon)

    sub.add_parser("compare").set_defaults(func=cmd_compare)

    offsets = sub.add_parser("offsets")
    offsets_sub = offsets.add_subparsers(dest="offsets_action", required=True)
    offsets_sub.add_parser("check")
    apply_once = offsets_sub.add_parser(
        "apply-once", help="apply compare offsets without accumulating on reruns",
    )
    apply_once.add_argument(
        "--idempotent", action="store_true",
        help="store a geometry baseline and skip offsets already applied",
    )
    apply_all = offsets_sub.add_parser("apply-all")
    apply_all.add_argument("--force", action="store_true")
    add = offsets_sub.add_parser("add")
    add.add_argument("--id", required=True)
    add.add_argument("--key")
    add.add_argument("--dx", type=float, default=0)
    add.add_argument("--dy", type=float, default=0)
    add.add_argument("--reason")
    offsets.set_defaults(func=cmd_offsets)

    metrics = sub.add_parser("metrics")
    metrics.add_argument("--mode", choices=["dark", "color", "gradient"], default="dark")
    metrics.add_argument("--roi", type=roi)
    metrics.add_argument("--dark-threshold", type=float, default=180)
    metrics.add_argument("--color")
    metrics.add_argument("--gradient-from")
    metrics.add_argument("--gradient-to")
    metrics.add_argument("--tolerance", type=float)
    metrics.add_argument("--density", type=float)
    metrics.add_argument("--bands", type=int)
    metrics.set_defaults(func=cmd_metrics)

    sub.add_parser("save").add_argument("--path")
    sub.add_parser("report")
    for name, func in (("save", cmd_save), ("report", cmd_report)):
        sub.choices[name].set_defaults(func=func)

    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
