#!/usr/bin/env python3
"""Precompute FigCraft placement arithmetic, then execute it by script.

This is wiring only: existing figma-to-figcraft helpers keep their behaviour.
The LLM reviews the generated JSON instead of hand-calculating x/y offsets.
The handlers take a parsed `argparse.Namespace`; `figcraft.py` owns the parser
and the command line, so this module stays importable without side effects.

Handlers:
    cmd_prepare   write the offset spec + layout-offset.json, dry-run the build
    cmd_build     apply the precomputed spec
    cmd_plan      turn the dry-run asset report into a ready-to-execute JSON plan
    cmd_assets    execute that plan through the FigCraft MCP client (no open_file)
    cmd_verify    check the generated JSON and optionally compare captures
    cmd_geometry  measure built sizes and report aspect-ratio distortions
    cmd_run       one-shot port from acquisition to measured verification
"""
from __future__ import annotations

import argparse
import copy
import json
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

SCRIPTS = Path(__file__).resolve().parent
# The command line lives in figcraft.py. This module is a library: it has no
# `__main__` block, so launching it as a script parses nothing and exits 0.
# `run` used to re-enter itself through `Path(__file__).resolve()`, which made
# every recorded sub-step a silent no-op that still reported `code: 0`.
CLI = SCRIPTS / "figcraft.py"
sys.path.insert(0, str(SCRIPTS))

import asset_batch_executor as abe  # noqa: E402
import asset_transaction as tx  # noqa: E402
from asset_placer import (  # noqa: E402
    asset_records,
    build_commands,
    canonical_ref,
    collect_ids,
    substitute,
)
from mcp_client import Client  # noqa: E402
from pipeline_async import (  # noqa: E402
    STAGING_MAP,
    clear_sources,
    merge_asset_maps,
    pending_asset_map,
    wait_for_sources,
)
import text_layout  # noqa: E402

TEXT_CHECK = SCRIPTS / "text_literal_check.py"
BUILD_DIRECT = SCRIPTS / "build_direct.py"
ACQUIRE = SCRIPTS / "acquire.py"
DOWNLOAD_ASSETS = SCRIPTS / "download_assets.py"
DFS_SCAN = SCRIPTS / "dfs_scan.py"
DFS_TO_PLAN = SCRIPTS / "dfs_to_plan.py"
PLAN_TO_DICT = SCRIPTS / "plan_to_dict.py"
GEOMETRY_ANALYZER = SCRIPTS / "geometry_analyzer.py"
ASPECT_RATIO_VALIDATOR = SCRIPTS / "aspect_ratio_validator.py"
ASPECT_RATIO_REPAIR = SCRIPTS / "aspect_ratio_repair.py"
LAYOUT_VALIDATOR = SCRIPTS / "layout_validator.py"
DEFAULT_SOURCE_SPEC = "build-spec-original.json"


def load(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def dump(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def run_script(script: Path, argv: list[object], check: bool = True) -> dict[str, Any]:
    command = [sys.executable, str(script), *[str(value) for value in argv]]
    started_at = datetime.now(timezone.utc).isoformat()
    completed = subprocess.run(command, text=True, stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT)
    finished_at = datetime.now(timezone.utc).isoformat()
    output = completed.stdout.strip()
    payload = None
    if output:
        try:
            payload = json.loads(output)
        except json.JSONDecodeError:
            # Several commands run a helper and then print their own summary, so
            # their stdout is two JSON documents in a row. That is still a real
            # report; only an empty one means argparse never ran.
            payload = None
    if check and completed.returncode:
        raise RuntimeError(f"{script.name} failed ({completed.returncode}): {output[-2000:]}")
    # Exit 0 with no output is what a module launched without a `__main__` block
    # looks like: argparse never ran, so the work never happened. Treating that
    # as success is how a whole run reported pass while writing nothing.
    if check and not output:
        raise RuntimeError(f"{script.name} {' '.join(str(v) for v in argv[:2])} "
                           f"exited 0 without reporting anything")
    return {"code": completed.returncode, "output": output, "json": payload,
            "startedAt": started_at, "finishedAt": finished_at}


def plan_asset_vars(plan: dict[str, Any]) -> set[str]:
    refs: set[str] = set()
    nodes = plan.get("nodes", {})
    values = nodes.values() if isinstance(nodes, dict) else nodes
    for node in values:
        if not isinstance(node, dict):
            continue
        payload = node.get("payload") or {}
        for asset in payload.get("assets", []) or []:
            if isinstance(asset, dict) and asset.get("var"):
                refs.add(str(asset["var"]))
        vector = payload.get("vector") or {}
        for ref in vector.get("assetRefs", []) or []:
            refs.add(str(ref))
    return refs


def classify_skips(skipped: list[dict[str, Any]],
                   plan: dict[str, Any]) -> tuple[list[dict[str, Any]],
                                                  list[dict[str, Any]]]:
    referenced = plan_asset_vars(plan)
    warnings: list[dict[str, Any]] = []
    fatal: list[dict[str, Any]] = []
    for item in skipped:
        name = str(item.get("asset", ""))
        reason = str(item.get("reason", ""))
        if reason.startswith("empty-source-svg"):
            # The node is there and referenced; its art is transparent on purpose
            # (or was never drawn). Nothing is missing from the port.
            warnings.append({**item, "classification": "empty-source"})
        elif name in referenced:
            fatal.append(item)
        else:
            warnings.append({**item, "classification": "unreferenced"})
    return warnings, fatal


def validate_spec_root(spec: dict[str, Any], node_id: str) -> dict[str, Any]:
    ref = canonical_ref(node_id.replace("-", ":"))
    for node in spec.get("nodes", []):
        if canonical_ref(node.get("figmaRef", "")) != ref:
            continue
        geometry = node.get("geometry") or {}
        missing = [key for key in ("x", "y", "width", "height")
                   if not isinstance(geometry.get(key), (int, float))
                   or isinstance(geometry.get(key), bool)]
        if missing:
            raise ValueError(f"root {ref} has no measured geometry for {missing}")
        return geometry
    raise ValueError(f"root {ref} is absent from the build spec")


def root_ref(spec: dict[str, Any]) -> str:
    roots = [n for n in spec.get("nodes", []) if not n.get("parentRef")]
    if not roots:
        raise ValueError("spec has no root node")
    return sorted(roots, key=lambda n: int(n.get("dfsIndex", 0)))[0]["figmaRef"]


def offset_spec(spec: dict[str, Any], dx: float, dy: float) -> dict[str, Any]:
    shifted = copy.deepcopy(spec)
    for node in shifted.get("nodes", []):
        geometry = node.setdefault("geometry", {})
        for axis, amount in (("x", dx), ("y", dy)):
            value = geometry.get(axis)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                geometry[axis] = value + amount
    return shifted


def reverse_ids(result: dict[str, Any]) -> dict[int, str]:
    return {layer_id: ref for ref, layer_id in collect_ids(result).items()}


def spec_coordinate_space(spec: dict[str, Any]) -> str:
    space = spec.get("coordinateSpace")
    return space if space in ("root-relative", "parent-relative") else "root-relative"


def root_relative_position(spec: dict[str, Any], ref: Any,
                           inferred: dict[str, Any] | None = None) -> tuple[float, float]:
    """Return one canonical root-relative position for a spec ref.

    Parent-relative specs sum the ancestor chain. Root-relative specs already
    carry the canonical value; the layout root offset is a global shift, so it
    must be added to every node instead of subtracted from children.

    A spec that carries absolute device coordinates (`geometry.absX`/`absY`,
    which `dfs_to_plan.py` copies from the scan) is normalised in the space the
    build actually uses: every position is measured from the root frame, never
    from a parent. Mixing the two is how an 18px bell icon was written at
    `relX -1237` inside a 36px badge: the parent was subtracted twice, once by
    the build and once by this sum.
    """
    inferred = inferred or {}
    nodes = {canonical_ref(node.get("figmaRef", "")): node
             for node in spec.get("nodes", []) if isinstance(node, dict)}
    shift = inferred.get(root_ref(spec), {}) or {}
    shift_x = float(shift.get("x", 0) or 0)
    shift_y = float(shift.get("y", 0) or 0)
    absolute = absolute_position(spec, ref)
    if absolute is not None:
        # Every number this module writes is a page cell measured from the root's
        # own corner: `canonicalGeometry`/`pageX` for the build, and
        # `relativeX = pageX - placeable_origin(parent)`, which reads this same
        # value for the parent. Mixing the two spaces puts an 18px bell icon at
        # `x 2637` inside a 36px badge. A placed node carries that cell in
        # `x`/`y` already; a `flow` node carries no `x` at all (its parent lays
        # it out), so its device corner is where the cell has to come from.
        root = root_origin(spec)
        node = nodes.get(canonical_ref(ref or "")) or {}
        if node.get("placement") == "flow" or root is None:
            return (absolute[0] + shift_x, absolute[1] + shift_y)
        return (absolute[0] - root[0] + shift_x,
                absolute[1] - root[1] + shift_y)
    parent_relative = spec_coordinate_space(spec) == "parent-relative"
    current = canonical_ref(ref or "")
    x = y = 0.0
    seen: set[str] = set()
    while current and current not in seen:
        seen.add(current)
        node = nodes.get(current, {})
        geometry = dict(node.get("geometry", {}) or {})
        own = inferred.get(current, {}) or {}
        if parent_relative:
            geometry.update(own)
            x += float(geometry.get("x", 0) or 0)
            y += float(geometry.get("y", 0) or 0)
            current = canonical_ref(node.get("parentRef") or "")
        else:
            if own:
                geometry.update(own)
                x += float(geometry.get("x", 0) or 0)
                y += float(geometry.get("y", 0) or 0)
            else:
                x += float(geometry.get("x", 0) or 0) + shift_x
                y += float(geometry.get("y", 0) or 0) + shift_y
            break
    return x, y


def absolute_position(spec: dict[str, Any], ref: Any) -> tuple[float, float] | None:
    """The device position a spec node records, if the plan kept one."""
    wanted = canonical_ref(ref or "")
    for node in spec.get("nodes", []):
        if not isinstance(node, dict):
            continue
        if canonical_ref(node.get("figmaRef", "")) != wanted:
            continue
        geometry = node.get("geometry") or {}
        x, y = geometry.get("absX"), geometry.get("absY")
        if isinstance(x, (int, float)) and isinstance(y, (int, float)):
            return float(x), float(y)
        return None
    return None


def root_origin(spec: dict[str, Any]) -> tuple[float, float] | None:
    """The absolute corner the build's root frame sits at."""
    root = canonical_ref(root_ref(spec))
    nodes = [node for node in spec.get("nodes", []) if isinstance(node, dict)]
    for node in nodes:
        if node.get("parentRef") in (None, "") and canonical_ref(
                node.get("figmaRef", "")) == root:
            geometry = node.get("geometry") or {}
            x, y = geometry.get("absX"), geometry.get("absY")
            if isinstance(x, (int, float)) and isinstance(y, (int, float)):
                return float(x), float(y)
            break
    for node in nodes:
        if node.get("parentRef") in (None, ""):
            geometry = node.get("geometry") or {}
            x, y = geometry.get("x"), geometry.get("y")
            if isinstance(x, (int, float)) and isinstance(y, (int, float)):
                return float(x), float(y)
    return None


def final_import_step(steps: list[dict[str, Any]]) -> dict[str, Any] | None:
    hits = [step for step in steps
            if step.get("command") == "node.set"
            and step.get("params", {}).get("id") == "$imported"
            and "x" in step.get("params", {})]
    return hits[-1] if hits else None


def make_raster_entry(name: str, steps: list[dict[str, Any]], source_spec: dict[str, Any],
                      ids_reverse: dict[int, str], inferred: dict[str, Any]) -> dict[str, Any]:
    """A raster places its own layer, so the page position and the placed id are resolved here.

    `image.place` takes page coordinates when given a parent, but the plan is
    written root-relative; convert once here rather than per call site. The
    layer it creates is the one the following `node.set` steps need by name.
    """
    place = next((s for s in steps if s.get("command") in ("image.place", "file.placeImage")), None)
    if place is None:
        raise ValueError(f"{name}: raster sequence has no image.place step")
    params = place.setdefault("params", {})
    ref = canonical_ref(name.split(":", 1)[-1])
    page_x, page_y = root_relative_position(source_spec, ref, inferred)
    parent_id = params.get("parent")
    parent_ref = ids_reverse.get(parent_id) if isinstance(parent_id, int) else None
    parent_x, parent_y = placeable_origin(source_spec, parent_ref, parent_id, inferred)
    params["x"] = page_x - parent_x
    params["y"] = page_y - parent_y
    for step in steps:
        if step.get("command") == "node.set" and step.get("params", {}).get("id") == "$placed":
            # `image.place` sets `$placed` itself; everything else keeps its name.
            step["params"]["id"] = "$placed"
    return {
        "asset": name,
        "tool": "sequence",
        "placeholder": next((s["params"]["ids"][0] for s in steps
                             if s.get("command") == "edit.delete"), None),
        "parent": parent_id,
        "importPath": params.get("path"),
        "coordinateSpace": "root-relative",
        "canonicalGeometry": {"coordinateSpace": "root-relative", "x": page_x, "y": page_y},
        "parentRoot": {"x": parent_x, "y": parent_y},
        "pageX": page_x,
        "pageY": page_y,
        "relativeCoordinateSpace": "parent-relative",
        "relativeX": params["x"],
        "relativeY": params["y"],
        "width": params.get("width"),
        "height": params.get("height"),
        "steps": steps,
    }


def placeable_origin(source_spec: dict[str, Any], parent_ref: Any, parent_id: Any,
                     inferred: dict[str, Any]) -> tuple[float, float]:
    """Where a parent layer really is, in root-relative coordinates.

    The spec can only answer for a node it knows. A node the build had to
    invent has no Figma box to subtract, so the position FigCraft gave it is
    the only truth, and that is the layer's own place, not the Figma origin.
    """
    if parent_ref:
        return root_relative_position(source_spec, parent_ref, inferred)
    if isinstance(parent_id, int):
        placed = node_position(parent_id)
        if placed is not None:
            root = lowest_node_position()
            if root is None:
                return placed
            return placed[0] - root[0], placed[1] - root[1]
    return 0.0, 0.0


def node_position(node_id: int) -> tuple[float, float] | None:
    with Client(client_name="figma-to-figcraft-wiring-origin") as client:
        try:
            node = client.tool("get_node", {"id": node_id, "depth": 0,
                                            "fields": ["id", "x", "y", "absolute"]})
        except RuntimeError:
            return None
    absolute = node.get("absolute") if isinstance(node, dict) else None
    if isinstance(absolute, dict) and "x" in absolute:
        return float(absolute["x"]), float(absolute["y"])
    if isinstance(node, dict) and "x" in node:
        return float(node["x"]), float(node["y"])
    return None


def lowest_node_position() -> tuple[float, float] | None:
    with Client(client_name="figma-to-figcraft-wiring-origin") as client:
        try:
            document = client.tool("inspect_document", {"depth": 1})
        except RuntimeError:
            return None
    for page in (document.get("pages") or []) if isinstance(document, dict) else []:
        for layer in (page.get("children") or []):
            if isinstance(layer, dict) and "x" in layer:
                return float(layer["x"]), float(layer["y"])
    return None


def make_execution_entry(name: str, tool: str, args: dict[str, Any],
                         source_spec: dict[str, Any], ids_reverse: dict[int, str],
                         dx: float, dy: float, inferred: dict[str, Any]) -> dict[str, Any]:
    if tool != "sequence":
        return {"asset": name, "tool": tool, "args": args}

    steps = copy.deepcopy(args.get("steps", []))
    import_step = next((s for s in steps if s.get("command") == "file.import"), None)
    if import_step is None:
        return make_raster_entry(name, steps, source_spec, ids_reverse, inferred)
    reparent = next((s for s in steps if s.get("command") == "node.reparent"), None)
    final = final_import_step(steps)
    if not (reparent and final):
        raise ValueError(f"{name}: incomplete SVG sequence")

    ref = canonical_ref(name.split(":", 1)[-1])
    page_x, page_y = root_relative_position(source_spec, ref, inferred)

    parent_id = reparent["params"].get("parent")
    parent_ref = ids_reverse.get(parent_id) if isinstance(parent_id, int) else None
    # A parent with no ref of its own is a layer the build invented, and a
    # context-only parent keeps the FigCraft coordinates it was created with.
    # Pointing the report at the Figma origin of a layer that does not exist
    # is how a raster landed at (0,0) inside a badge offset (100,23.5).
    parent_x, parent_y = placeable_origin(source_spec, parent_ref, parent_id, inferred)
    relative_x = page_x - parent_x
    relative_y = page_y - parent_y

    import_step["params"]["x"] = page_x
    import_step["params"]["y"] = page_y
    final["params"]["x"] = relative_x
    final["params"]["y"] = relative_y
    # FigCraft x/y are parent-relative after reparent; the dry-run absolute
    # flag must not be sent for this corrected node.set.
    final["params"].pop("absolute", None)

    return {
        "asset": name,
        "tool": "sequence",
        "placeholder": args.get("placeholder"),
        "parent": parent_id,
        "index": reparent["params"].get("index"),
        "importPath": import_step["params"].get("path"),
        "coordinateSpace": "root-relative",
        "canonicalGeometry": {"coordinateSpace": "root-relative", "x": page_x, "y": page_y},
        "parentRoot": {"x": parent_x, "y": parent_y},
        "pageX": page_x,
        "pageY": page_y,
        "relativeCoordinateSpace": "parent-relative",
        "relativeX": final["params"]["x"],
        "relativeY": final["params"]["y"],
        "width": final["params"].get("width"),
        "height": final["params"].get("height"),
        "steps": steps,
    }


def cmd_prepare(args: argparse.Namespace) -> int:
    workdir = Path(args.workdir).expanduser().resolve()
    source_path = (workdir / args.source_spec).resolve() if not Path(args.source_spec).is_absolute() else Path(args.source_spec).resolve()
    source = load(source_path)
    root = root_ref(source)
    inferred = {root: {"x": args.offset_x, "y": args.offset_y}}

    dump(workdir / "layout-offset.json", {"inferred": inferred})
    dump(workdir / args.spec_out, offset_spec(source, args.offset_x, args.offset_y))
    # prepare regenerates the spec from the original; a repaired spec is a
    # separate artifact and must survive, otherwise --repair is silently lost.
    if args.spec_out != "build-spec.json" and not (workdir / "build-spec.json").is_file():
        dump(workdir / "build-spec.json", offset_spec(source, args.offset_x, args.offset_y))

    dry = workdir / "build-direct-dryrun.json"
    subprocess.run([sys.executable, str(BUILD_DIRECT), "--workdir", str(workdir),
                    "--spec", args.spec_out, "--layout-filter", str(workdir / args.layout_filter),
                    "--result", dry.name], check=True)

    print(json.dumps({"status": "pass", "rootRef": root, "offsetX": args.offset_x,
                      "offsetY": args.offset_y, "layoutOffset": str(workdir / "layout-offset.json"),
                      "spec": str(workdir / args.spec_out), "dryRun": str(dry)}, indent=2))
    return 0


def cmd_build(args: argparse.Namespace) -> int:
    workdir = Path(args.workdir).expanduser().resolve()
    spec = args.spec_out
    if getattr(args, "use_repair", False):
        repaired = workdir / "build-spec-repaired.json"
        if not repaired.is_file():
            raise FileNotFoundError(
                f"--use-repair needs {repaired}; run geometry --repair first")
        spec = repaired.name
    subprocess.run([sys.executable, str(BUILD_DIRECT), "--workdir", str(workdir),
                    "--spec", spec, "--root-id", str(args.root_id),
                    "--layout-filter", str(workdir / args.layout_filter),
                    "--result", args.result, "--apply"], check=True)
    print(json.dumps({"status": "pass", "rootId": args.root_id, "spec": spec}, indent=2))
    return 0


def cmd_plan(args: argparse.Namespace) -> int:
    workdir = Path(args.workdir).expanduser().resolve()
    source = load((workdir / args.source_spec).resolve())
    plan = load((workdir / args.plan).resolve())
    build_result = load((workdir / args.build_result).resolve())
    assets = asset_records(load((workdir / args.asset_map).resolve()))
    layout = load((workdir / args.layout_offset).resolve())
    layout_prefixes = load((workdir / args.layout_filter).resolve())
    if not isinstance(layout_prefixes, list):
        raise ValueError("--layout-filter must contain a JSON list")

    mapped = collect_ids(build_result)
    ids_reverse = reverse_ids(build_result)
    commands, skipped = build_commands(str(workdir), plan, mapped, assets, args.mode,
                                       layout, layout_prefixes)
    inferred = layout.get("inferred", {}) if isinstance(layout, dict) else {}
    ready = []
    for name, tool, raw_args in commands:
        ready.append(make_execution_entry(name, tool, raw_args, source,
                                          ids_reverse, args.offset_x, args.offset_y, inferred))

    warnings: list[dict[str, Any]] = []
    fatal_skipped = skipped
    if skipped and getattr(args, "allow_unreferenced_skips", False):
        warnings, fatal_skipped = classify_skips(skipped, plan)

    report = {
        "status": "pass" if not fatal_skipped else "fail",
        "mode": "script-plan",
        "offsetX": args.offset_x,
        "offsetY": args.offset_y,
        "rootRef": root_ref(source),
        "placements": ready,
        "skipped": skipped,
        "unreferencedSkips": warnings,
    }
    dump(workdir / args.plan_out, report)
    dump(workdir / args.exec_out, {"status": report["status"], "placements": ready,
                                   "skipped": skipped,
                                   "unreferencedSkips": warnings})
    print(json.dumps({"status": report["status"], "placements": len(ready),
                      "skipped": len(skipped),
                      "unreferencedSkips": len(warnings),
                      "plan": str(workdir / args.plan_out),
                      "execution": str(workdir / args.exec_out)}, indent=2))
    return 0 if not fatal_skipped else 1


def _asset_client(client_factory=None):
    if client_factory is not None:
        return client_factory()
    return Client(client_name="figma-to-figcraft-wiring")


def _run_step(client: Any, command: str, params: dict[str, Any], entry: dict[str, Any],
              record: dict[str, Any], state: dict[str, Any], journal: dict[str, Any],
              journal_path: Path, request: dict[str, Any] | None = None) -> Any:
    snapshots = tx.capture_snapshots(client, command, params, state["createdIds"])
    try:
        response = client.tool("run_command", request or {"command": command, "params": params})
    except Exception as error:  # noqa: BLE001 - classified by the caller
        raise tx.AssetFailure(command, str(error)) from error
    if tx.response_failed(response):
        raise tx.AssetFailure(command, tx.response_message(response))

    operation = {"command": command, "params": params, "response": response,
                 "status": "success", "createdIds": [], "compensations": [],
                 "before": {str(key): value for key, value in snapshots.items()}}
    record["responses"].append({"command": command, "params": params, "response": response})

    if command == "file.import":
        imported = response.get("id") if isinstance(response, dict) else response
        if not isinstance(imported, int) or isinstance(imported, bool):
            raise tx.AssetFailure(command,
                                  f"{entry.get('asset')}: file.import returned no id: {response}")
        state["createdIds"].append(imported)
        state["imported"] = imported
        operation["createdIds"] = [imported]
        undo = tx.compensation_records(command, params, {}, state["createdIds"])[0]
        state["compensations"].append(undo)
        operation["compensations"].append(undo)
        state["operations"].append(operation)
        tx.save_journal(journal_path, journal)
        # Journaled and undoable *before* any later check: once file.import has
        # answered, the document already holds the layer, so a refusal further
        # down must be able to remove it.
        try:
            node = client.tool("get_node", {"id": imported, "depth": 1})
        except Exception as error:  # noqa: BLE001 - an orphan must be journaled first
            raise tx.AssetFailure(command, str(error)) from error
        children = node.get("children") if isinstance(node, dict) else None
        if not children:
            # An SVG with no geometry imports as an empty frame. That is a fact
            # about the source, not a failure to retry: say so and stop.
            raise tx.EmptySvgAsset(entry.get("asset"), imported)
        child = children[0].get("id")
        if not isinstance(child, int) or isinstance(child, bool):
            raise tx.AssetFailure(command,
                                  f"{entry.get('asset')}: imported SVG has no child")
        state["importedChild"] = child
        state["createdIds"].append(child)
        operation["createdIds"] = [imported, child]
        operation["importedChild"] = child
        tx.save_journal(journal_path, journal)
        return response

    undo = tx.compensation_records(command, params, snapshots, state["createdIds"])
    state["compensations"].extend(undo)
    operation["compensations"].extend(undo)
    state["operations"].append(operation)
    tx.save_journal(journal_path, journal)
    return response

def _execute_asset(client: Any, entry: dict[str, Any], args: argparse.Namespace,
                   record: dict[str, Any], state: dict[str, Any],
                   journal: dict[str, Any], journal_path: Path) -> None:
    state["status"] = "running"
    tx.save_journal(journal_path, journal)
    if entry.get("tool") != "sequence":
        request = entry.get("args", {}) or {}
        command = request.get("command", "unknown")
        if args.dry_run:
            record["responses"].append({"command": command, "params": request.get("params"),
                                        "response": {"id": "DRY_RUN"}})
        else:
            _run_step(client, command, request.get("params", {}) or {}, entry, record,
                      state, journal, journal_path, request=request)
        state["status"] = "committed"
        record["status"] = "committed"
        return

    imported = None
    imported_child = None
    deferred: list[dict[str, Any]] = []
    for step in entry.get("steps", []):
        command = step.get("command")
        if command == "edit.delete":
            deferred.append(step)
            continue
        if args.dry_run:
            # Record the resolved plan only; never mutate the document.
            record["responses"].append({
                "command": command,
                "params": substitute(step.get("params", {}), "$imported", "$importedChild"),
                "response": {"id": "DRY_RUN"},
            })
            continue
        # `$placed` is the id `image.place` returns; `substitute` resolves it in
        # one pass so a raster sequence does not depend on a second helper.
        params = substitute(step.get("params", {}), imported, imported_child,
                            state.get("placed"))
        response = _run_step(client, command, params, entry, record, state, journal, journal_path)
        if command == "file.import":
            imported = state["imported"]
            imported_child = state["importedChild"]
        elif command == "image.place" and isinstance(response, dict):
            placed = response.get("id")
            if isinstance(placed, int) and not isinstance(placed, bool):
                state["placed"] = placed

    if args.dry_run:
        for step in deferred:
            record["responses"].append({
                "command": step.get("command"),
                "params": substitute(step.get("params", {}), "$imported", "$importedChild"),
                "response": {"id": "DRY_RUN"},
            })
        state["status"] = "committed"
        record["status"] = "committed"
        return

    verification = tx.verify_replacement(
        client, entry, {"imported": imported, "importedChild": imported_child})
    record["verification"] = verification
    state["verification"] = verification
    tx.save_journal(journal_path, journal)
    if verification["status"] != "pass":
        raise tx.AssetFailure("verify", "replacement verification failed", stage="verify")

    for step in deferred:
        params = substitute(step.get("params", {}), imported, imported_child)
        _run_step(client, "edit.delete", params, entry, record, state, journal, journal_path)
    state["status"] = "committed"
    record["status"] = "committed"


def cmd_assets(args: argparse.Namespace, client_factory: Any = None) -> int:
    workdir = Path(args.workdir).expanduser().resolve()
    journal_path = workdir / getattr(args, "journal", "asset-execution-journal.json")
    result_path = workdir / args.result
    journal = tx.new_journal(args.exec_file, args.dry_run)
    results: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    try:
        if not args.dry_run:
            previous = tx.load_journal(journal_path)
            if previous and any(item.get("status") == "running"
                                for item in previous["assets"]):
                with _asset_client(client_factory) as client:
                    journal["recoveries"] = tx.recover_interrupted(
                        client, previous, journal_path)
        entries = load((workdir / args.exec_file).resolve()).get("placements", [])
        with _asset_client(client_factory) as client:
            if (getattr(args, "asset_batch", True)
                    and not args.dry_run and len(entries) > 1):
                records = []
                states = []
                for entry in entries:
                    states.append(tx.add_asset(journal, entry))
                    records.append({"asset": entry.get("asset"),
                                    "responses": [], "status": "running"})
                abe.execute(client, entries, records, states, journal, journal_path,
                            errors, skipped)
                results.extend(records)
                # The sequential loop below is the dry-run and single-entry path.
                entries = []
            for entry in entries:
                state = tx.add_asset(journal, entry)
                record = {"asset": entry.get("asset"), "responses": [], "status": "running"}
                try:
                    _execute_asset(client, entry, args, record, state, journal, journal_path)
                except tx.EmptySvgAsset as empty:
                    # Nothing to place and nothing wrong: the source has no art.
                    # Its import is still undone, but it is reported as skipped.
                    skipped.append({"asset": entry.get("asset"),
                                    "kind": "empty-source-svg",
                                    "message": str(empty)})
                    state["error"] = {"kind": "empty-source-svg", "command": "file.import",
                                      "stage": "execute", "message": str(empty)}
                    record["error"] = state["error"]
                    try:
                        tx.apply_compensations(client, state, journal, journal_path)
                    except Exception as rollback_error:  # noqa: BLE001
                        errors.append({"asset": entry.get("asset"),
                                       **tx.error_record(rollback_error, "rollback", "rollback")})
                    state["status"] = "skipped"
                    record["status"] = "skipped"
                except Exception as error:  # noqa: BLE001 - one asset never stops the report
                    classified = tx.error_record(error)
                    state["error"] = classified
                    record["error"] = classified
                    errors.append({"asset": entry.get("asset"), **classified})
                    try:
                        tx.apply_compensations(client, state, journal, journal_path)
                    except Exception as rollback_error:  # noqa: BLE001
                        errors.append({"asset": entry.get("asset"),
                                       **tx.error_record(rollback_error, "rollback", "rollback")})
                    record["status"] = state["status"]
                state["checkpoint"] = {
                    "status": state["status"],
                    "operations": len(state["operations"]),
                    "createdIds": list(state["createdIds"]),
                    "at": tx.utc_now(),
                }
                tx.save_journal(journal_path, journal)
                results.append(record)
    except Exception as error:  # noqa: BLE001 - always persist the final report
        errors.append(tx.error_record(error, "session", "session"))
    finally:
        journal["status"] = tx.final_status(journal, errors)
        tx.save_journal(journal_path, journal)
        counts = {
            status: sum(1 for item in journal["assets"] if item["status"] == status)
            for status in ("committed", "skipped", "rolled_back", "rollback_incomplete",
                           "rollback_failed", "failed")
        }
        report = {"status": journal["status"], "dryRun": args.dry_run,
                  "executed": len(results), "counts": counts,
                  "results": results, "errors": errors, "skipped": skipped,
                  "journal": str(journal_path)}
        tx.save_json(result_path, report)
        print(json.dumps({"status": journal["status"], "dryRun": args.dry_run,
                          "executed": len(results), "errors": len(errors),
                          "skipped": len(skipped),
                          "counts": counts, "journal": str(journal_path),
                          "result": str(result_path)}, indent=2))
    return {"pass": 0, "partial": 2, "fail": 1}[journal["status"]]


def cmd_verify(args: argparse.Namespace) -> int:
    workdir = Path(args.workdir).expanduser().resolve()
    warnings: list[str] = []
    source = load((workdir / args.source_spec).resolve())
    spec = load((workdir / args.spec_out).resolve())
    layout = load((workdir / args.layout_offset).resolve())
    plan = load((workdir / args.exec_file).resolve())
    root = root_ref(source)
    inferred = layout.get("inferred", {})
    if set(inferred) != {root}:
        warnings.append(f"layout-offset must contain only root {root}, got {sorted(inferred)}")

    source_nodes = {canonical_ref(n["figmaRef"]): n for n in source.get("nodes", [])}
    for node in spec.get("nodes", []):
        ref = canonical_ref(node["figmaRef"])
        before = source_nodes.get(ref, {}).get("geometry", {})
        after = node.get("geometry", {})
        for axis, expected in (("x", args.offset_x), ("y", args.offset_y)):
            if isinstance(before.get(axis), (int, float)):
                got = float(after.get(axis, 0)) - float(before[axis])
                if abs(got - expected) > 1e-6:
                    warnings.append(f"{ref}: {axis} offset {got}, expected {expected}")

    for entry in plan.get("placements", []):
        if entry.get("tool") != "sequence":
            continue
        asset_ref = canonical_ref(entry["asset"].split(":", 1)[-1])
        expected_page_x, expected_page_y = root_relative_position(source, asset_ref, inferred)
        if abs(float(entry["pageX"]) - expected_page_x) > 1e-6:
            warnings.append(f"{entry['asset']}: pageX {entry['pageX']} != {expected_page_x}")
        if abs(float(entry["pageY"]) - expected_page_y) > 1e-6:
            warnings.append(f"{entry['asset']}: pageY {entry['pageY']} != {expected_page_y}")
        canonical = entry.get("canonicalGeometry", {})
        if canonical and (canonical.get("coordinateSpace") != "root-relative"
                          or abs(float(canonical.get("x", entry["pageX"])) - expected_page_x) > 1e-6
                          or abs(float(canonical.get("y", entry["pageY"])) - expected_page_y) > 1e-6):
            warnings.append(f"{entry['asset']}: canonicalGeometry is not root-relative")
        # Parent id is resolved during plan generation. Compare canonical
        # root-relative positions, not raw parent-local metadata.
        if args.build_result:
            build_result = load((workdir / args.build_result).resolve())
            reverse = reverse_ids(build_result)
            parent_ref = canonical_ref(reverse.get(entry.get("parent"), "") or "")
            parent_page_x, parent_page_y = root_relative_position(source, parent_ref, inferred)
            expected_rel_x = expected_page_x - parent_page_x
            expected_rel_y = expected_page_y - parent_page_y
            if abs(float(entry["relativeX"]) - expected_rel_x) > 1e-6:
                warnings.append(f"{entry['asset']}: relativeX {entry['relativeX']} != {expected_rel_x}")
            if abs(float(entry["relativeY"]) - expected_rel_y) > 1e-6:
                warnings.append(f"{entry['asset']}: relativeY {entry['relativeY']} != {expected_rel_y}")

    text_check = subprocess.run([sys.executable, str(TEXT_CHECK), "--workdir", str(workdir),
                                 "--strict"], capture_output=True, text=True)
    if text_check.returncode != 0:
        warnings.append("text_literal_check --strict failed")

    comparisons = []
    if args.compare_image:
        with Client(client_name="figma-to-figcraft-wiring-verify") as client:
            for image in args.compare_image:
                image_path = Path(image).resolve()
                try:
                    comparisons.append({"image": str(image_path),
                                        "result": client.tool("compare_design", {
                                            "id": args.root_id, "image": str(image_path),
                                            "density": 1, "tolerance": args.tolerance})})
                except Exception as error:  # noqa: BLE001 - report, do not fail wiring
                    warnings.append(f"compare_design {image_path}: {error}")

    report = {"status": "pass" if not warnings else "fail", "warnings": warnings,
              "placements": len(plan.get("placements", [])), "comparisons": comparisons}
    dump(workdir / args.verify_out, report)
    print(json.dumps(report, indent=2))
    return 0 if not warnings else 1


def figcraft_geometry_tree(root_id: int | None, ids: list[Any] | None = None) -> dict[str, Any]:
    """Measured FigCraft geometry per layer, keyed by the Figma ref it was built from.

    Sizes come from the document, never from the build spec: the spec is input
    geometry, so comparing it with the metadata would only test the arithmetic.
    """
    fields = ["id", "name", "type", "width", "height", "x", "y", "absoluteBounds",
              "layout", "sizing", "constraints", "visible", "codeLinks"]
    nodes: list[dict[str, Any]] = []
    with Client(client_name="figma-to-figcraft-wiring-geometry") as client:
        targets = ids or ([root_id] if root_id is not None else [])
        if not targets:
            raise ValueError("geometry needs --root-id, --figma-ref, or --ids")
        for target in targets:
            payload = client.tool("get_node", {"id": target, "depth": 60, "fields": fields})
            node = payload.get("node") if isinstance(payload, dict) else None
            nodes.append(node if isinstance(node, dict) else payload)
    return {"nodes": nodes}


def geometry_tree_refs(tree: dict[str, Any]) -> dict[str, Any]:
    """Attach the Figma ref a layer was created from, from its codeLinks or name."""
    def ref_of(node: dict[str, Any]) -> str | None:
        for link in node.get("codeLinks") or []:
            ref = (link or {}).get("figmaRef") or (link or {}).get("ref")
            if ref:
                return canonical_ref(ref)
        return None

    def walk(node: dict[str, Any]) -> None:
        if not isinstance(node, dict):
            return
        ref = ref_of(node)
        if ref:
            node["figmaRef"] = ref
        for child in node.get("children") or []:
            walk(child)

    for node in tree.get("nodes") or []:
        walk(node)
    return tree


def flatten_context_refs(tree: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Layers keyed by the Figma ref they were built from. Empty means unmapped.

    Same rule as the validator's flatten_tree, kept here so the wiring can tell
    "nothing is comparable" apart from "everything compared fine".
    """
    flat: dict[str, dict[str, Any]] = {}

    def walk(node: Any) -> None:
        if not isinstance(node, dict):
            return
        ref = node.get("figmaRef") or (node.get("figma") or {}).get("ref") \
            or node.get("nodeRef")
        if ref is not None:
            flat.setdefault(str(ref).lstrip("I"), node)
        for child in node.get("children") or []:
            walk(child)

    for root in tree.get("nodes") or tree.get("children") or []:
        walk(root)
    return flat


def replacement_layers(workdir: Path) -> Dict[str, int]:
    """Placeholder id -> the id of the layer placed in its stead.

    `asset_placer` deletes the placeholder after importing an SVG or placing a
    raster, so the build's ids point at layers that no longer exist. The
    execution result records what each replacement became.
    """
    path = (workdir / "asset-execution-result.json").resolve()
    if not path.is_file():
        return {}
    try:
        data = load(path)
    except (OSError, ValueError):
        return {}
    mapping: Dict[str, int] = {}
    for entry in data.get("results") or []:
        placeholder = entry.get("placeholder")
        if placeholder is None:
            # The execution result names it in the verification checks instead.
            for check in ((entry.get("verification") or {}).get("checks") or []):
                if check.get("label") == "placeholder":
                    placeholder = check.get("id")
                    break
        if placeholder is None:
            continue
        for step in entry.get("responses") or []:
            response = step.get("response")
            if isinstance(response, list):
                # Batched execution records one response list for the whole
                # sequence; only imports and placements replace a placeholder.
                candidates = [item.get("result") if isinstance(item, dict) else None
                              for item in response
                              if isinstance(item, dict)
                              and item.get("command") in ("file.import", "image.place")]
            elif step.get("command") in ("file.import", "image.place", None):
                candidates = [response]
            else:
                continue
            for candidate in candidates:
                new_id = candidate.get("id") if isinstance(candidate, dict) else None
                if isinstance(new_id, int) and new_id != placeholder:
                    mapping[str(placeholder)] = new_id
                    break
            if str(placeholder) in mapping:
                break
    return mapping


def measure_layers(ids: list[int], chunk: int = 40,
                   with_axes: bool = False) -> Dict[int, Dict[str, Any]]:
    """Width/height of the named layers, read from the document in batches.

    `with_axes` also returns the layer's origin in the root's coordinate space,
    which is what a position comparison needs: `absoluteBounds` is a page
    coordinate and `x`/`y` are already relative to the parent, so neither one
    alone can be subtracted from a Figma absolute box.

    The origin is summed from the ancestor chain instead. `x`/`y` are exact and
    always present, while `absolute` is not a field `get_node` answers at all.
    """
    sizes: Dict[int, Dict[str, Any]] = {}
    fields = ["id", "name", "type", "width", "height", "x", "y", "absoluteBounds"]
    if with_axes:
        fields += ["absolute", "textAutoResize"]
    prose: set[int] = set()
    with Client(client_name="figma-to-figcraft-wiring-fixture") as client:
        for start in range(0, len(ids), chunk):
            batch = ids[start:start + chunk]
            for layer_id in batch:
                try:
                    payload = client.tool("get_node", {"id": layer_id, "depth": 0,
                                                       "fields": fields})
                except Exception:  # noqa: BLE001 - a deleted layer is simply unmeasured
                    continue
                node = payload.get("node") if isinstance(payload, dict) else None
                node = node if isinstance(node, dict) else (
                    payload if isinstance(payload, dict) else {})

                width, height = node.get("width"), node.get("height")
                bounds = node.get("absoluteBounds") if isinstance(
                    node.get("absoluteBounds"), dict) else {}
                sizes[int(layer_id)] = {
                    "width": width if width is not None else bounds.get("width"),
                    "height": height if height is not None else bounds.get("height"),
                    "x": node.get("x"), "y": node.get("y"),
                }
                if with_axes:
                    # `get_node` has no `absolute` field: it answers null even
                    # when asked for, so `absoluteBounds` was the only origin
                    # available and it moves with the page. Keep it as evidence
                    # and derive the root-space origin from `x`/`y` instead.
                    absolute = node.get("absolute") if isinstance(
                        node.get("absolute"), dict) else {}
                    sizes[int(layer_id)]["rootX"] = absolute.get("x", bounds.get("x"))
                    sizes[int(layer_id)]["rootY"] = absolute.get("y", bounds.get("y"))
                    # Only an auto axis is content-driven; a fixed one is a
                    # layout claim and must be compared like any box.
                    resize = str(node.get("textAutoResize") or "").upper()
                    sizes[int(layer_id)]["grows"] = (
                        "height" if resize in ("HEIGHT", "WIDTH_AND_HEIGHT") else
                        "width" if resize == "WIDTH" else None)
                    if resize:
                        prose.add(int(layer_id))
    # A text layer is the one box whose height is decided by its content, so a
    # height difference cannot be called a fault without reading the glyphs.
    # The content lives in `characters`, which is not a `get_node` field; the
    # reading is done below and stays separate from the box measurement.
    if prose:
        for layer_id, measured_text in read_text_layers(sorted(prose)).items():
            if layer_id in sizes:
                sizes[layer_id].update(measured_text)
    return sizes


def read_text_layers(ids: list[int], chunk: int = 20) -> Dict[int, Dict[str, Any]]:
    """Read the glyphs of the named text layers, then let go of them.

    Content is only needed long enough to count lines and characters, which is
    how a text box is told apart from a replaced one.
    """
    readings: Dict[int, Dict[str, Any]] = {}
    with Client(client_name="figma-to-figcraft-wiring-text") as client:
        for start in range(0, len(ids), chunk):
            for layer_id in ids[start:start + chunk]:
                try:
                    payload = client.tool("get_node", {
                        "id": layer_id, "depth": 0,
                        "fields": ["id", "characters", "fontSize", "lineHeight"]})
                except Exception:  # noqa: BLE001 - unreadable content is not a failure
                    continue
                node = payload.get("node") if isinstance(payload, dict) else None
                node = node if isinstance(node, dict) else (
                    payload if isinstance(payload, dict) else {})
                if node.get("characters") is None:
                    continue
                lines = str(node["characters"]).splitlines() or [""]
                readings[int(layer_id)] = {
                    "lines": len(lines),
                    "characters": str(node["characters"]),
                    "expectedHeight": len(lines) * number_or_none(node.get("lineHeight")),
                }
    return readings


def number_or_none(value: Any) -> Any:
    try:
        return float(str(value).strip().rstrip("px"))
    except (TypeError, ValueError):
        return None


def root_space_sizes(sizes: Dict[int, Dict[str, Any]]) -> Dict[int, Dict[str, Any]]:
    """Put each measured layer's origin in its root's space.

    `get_node` has no `absolute` field (it answers null whatever is asked for)
    and no `parent` field, so a layer's own `x`/`y` cannot be summed up a chain
    either. `absoluteBounds` is the only origin a measurement offers, and it is
    in page coordinates, so the page offset has to be removed once, from the
    same point for every layer.

    The outermost measured layer is that point: the root frame is the top of a
    top-down tree, so its `absoluteBounds` is the page offset itself. Taking
    the minimum over all layers instead would let a nested layer with a
    negative inset move the baseline, which reads as a phantom (-8, -12) shift
    on every child of a replaced asset.
    """
    points = [value for value in sizes.values()
              if value.get("rootX") is not None and value.get("rootY") is not None]
    if not points:
        return sizes
    origin = min(points, key=lambda value: (value.get("depth") or 0,
                                            value["rootX"], value["rootY"]))
    origin_x, origin_y = origin["rootX"], origin["rootY"]
    shifted: Dict[int, Dict[str, Any]] = {}
    for layer_id, value in sizes.items():
        entry = dict(value)
        if entry.get("rootX") is not None:
            entry["x"] = entry["rootX"] - origin_x
        if entry.get("rootY") is not None:
            entry["y"] = entry["rootY"] - origin_y
        shifted[layer_id] = entry
    return shifted


def layer_sizes(tree: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """Measured width/height per FigCraft layer id, at any depth."""
    sizes: Dict[str, Dict[str, Any]] = {}

    def walk(node: Any) -> None:
        if not isinstance(node, dict):
            return
        width, height = node.get("width"), node.get("height")
        bounds = node.get("absoluteBounds") if isinstance(node.get("absoluteBounds"), dict) else {}
        if width is None:
            width = bounds.get("width")
        if height is None:
            height = bounds.get("height")
        if node.get("id") is not None:
            sizes[str(node["id"])] = {"width": width, "height": height}
        for child in node.get("children") or []:
            walk(child)

    for root in tree.get("nodes") or []:
        walk(root)
    return sizes


def load_fixture(path: Optional[Path]) -> Dict[str, int]:
    """Read a Figma ref -> FigCraft layer id mapping.

    A document built before `codeLinks` existed carries no back-reference, so
    nothing in it points at the spec that made it. A fixture supplies that
    mapping once, and the geometry pass stays a real measurement instead of
    degrading to comparing the spec with itself.
    """
    if path is None:
        return {}
    resolved = path.resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f"--fixture {resolved} does not exist")
    data = load(resolved)
    # build-direct-result.json records the mapping FigCraft itself never keeps:
    # {"ids": {"<figmaRef>": <layerId>}}. A flat map works too.
    nodes = data.get("ids") if isinstance(data, dict) else None
    if not isinstance(nodes, dict):
        nodes = data.get("nodes") if isinstance(data, dict) else data
    if isinstance(nodes, list):
        # A measured tree lists layers (`{"id": 5, "figmaRef": "1:2", ...}`),
        # which is the output this command writes beside the report. Reading it
        # back is how a second run reuses a fixture instead of re-measuring.
        nodes = {str(item.get("figmaRef") or item.get("name")): item.get("id")
                 for item in nodes
                 if isinstance(item, dict) and item.get("id") is not None
                 and (item.get("figmaRef") or item.get("name"))}
    if not isinstance(nodes, dict):
        nodes = data
    mapping: Dict[str, int] = {}
    items = nodes.items() if isinstance(nodes, dict) else []
    for ref, value in items:
        if isinstance(value, dict):
            value = value.get("figcraftId") or value.get("id")
        try:
            mapping[str(ref).lstrip("I")] = int(value)
        except (TypeError, ValueError):
            raise ValueError(f"--fixture: {ref} does not map to a layer id") from None
    if not mapping:
        raise ValueError(f"--fixture {resolved} holds no ref -> id mapping")
    return mapping


def cmd_geometry(args: argparse.Namespace) -> int:
    """Geometry IR plus the aspect-ratio distortion report."""
    workdir = Path(args.workdir).expanduser().resolve()
    scan_path = (workdir / args.scan).resolve()
    if not scan_path.is_file():
        print(json.dumps({"status": "fail", "error": f"missing scan {scan_path}"}, indent=2))
        return 1
    scan = load(scan_path)
    metadata = run_script(GEOMETRY_ANALYZER, [
        "--scan", scan_path,
        "--figma-map", (workdir / args.figma_map).resolve(),
        "--assets", (workdir / args.assets).resolve(),
        "--out", (workdir / args.metadata_out).resolve(),
    ], check=False)
    if metadata["code"]:
        print(json.dumps({"status": "fail", "step": "geometry_analyzer",
                          "output": metadata["output"][-2000:]}, indent=2))
        return 1

    tree: dict[str, Any] = {}
    notes: list[str] = []
    # A fixture names the layers one by one, so the cached tree cannot answer
    # for them; read only those ids and graft them onto the stored tree.
    fixture_path = getattr(args, "fixture", None)
    if fixture_path is not None:
        # Every other path here is workdir-relative; a bare filename must not
        # silently resolve against wherever the command was typed.
        candidate = Path(fixture_path).expanduser()
        if not candidate.is_absolute() and (workdir / candidate).is_file():
            fixture_path = workdir / candidate
    fixture = load_fixture(fixture_path)
    if fixture:
        notes.append(f"fixture-mapping: {len(fixture)} refs supplied by --fixture")
        tree = {"nodes": [{"id": layer_id, "name": ref, "figmaRef": ref}
                          for ref, layer_id in fixture.items()]}
        # A mapping alone is not a measurement: read the sizes off the very
        # layers it names, or the comparison would have nothing to compare.
        # Measure each mapped layer by id. Its own box is the evidence; walking
        # its subtree would bury the layer we asked about under its children.
        # An asset placeholder is deleted once its real layer is in place, so
        # its id is gone by design. Follow the asset to the layer it became
        # instead of reporting the node unmeasured. Both sets are measured in
        # one call: the root-space baseline is the outermost of everything
        # measured, and a second, smaller call would take a *different* layer as
        # its baseline and shift its own results against the first.
        replaced = replacement_layers(workdir)
        extra = [new_id for new_id in replaced.values()
                 if new_id not in set(fixture.values())]
        wanted = sorted(set(fixture.values()) | set(extra))
        sizes = root_space_sizes(measure_layers(wanted, with_axes=True))
        for node in tree["nodes"]:
            hit = sizes.get(int(node["id"]))
            if not hit:
                new_id = replaced.get(str(node["id"]))
                if new_id is not None:
                    node["id"] = new_id
                    hit = sizes.get(int(new_id))
            if not hit:
                continue
            for key in ("width", "height", "x", "y"):
                if hit.get(key) is not None:
                    node[key] = hit[key]
            for key in ("grows", "lines", "characters", "expectedHeight"):
                # Carried so the layout pass can tell a content-driven text box
                # from a wrong one instead of flagging both.
                if hit.get(key) is not None:
                    node[key] = hit[key]

        notes.append(f"fixture-measured: {sum(1 for n in tree['nodes'] if n.get('width') is not None)}"
                     f" of {len(fixture)} layers read back from FigCraft")
    if not args.no_document and not fixture:
        stored = (workdir / args.figcraft_context).resolve()
        if args.refresh or not stored.is_file():
            try:
                tree = geometry_tree_refs(figcraft_geometry_tree(args.root_id, args.ids))
                dump(stored, tree)
            except Exception as error:  # noqa: BLE001 - fall back to the build spec
                notes.append(f"figcraft-context-failed: {error}")
        else:
            tree = load(stored)
    elif args.no_document and not fixture:
        notes.append("no-figcraft-context: --no-document asked for spec-only comparison")
    document_requested = bool(fixture) or (not args.no_document
                                           and bool(args.root_id or args.ids))

    # A document was asked for, so measuring it is the whole point. Sizes that
    # silently fall back to the build spec compare input with input and pass
    # for the wrong reason; refuse instead of reporting a meaningless pass.
    linked = len(flatten_context_refs(tree))
    # A stored fixture is a measurement, not a mapping: its `nodes` are layers,
    # so it identifies as well as the tree it came from. Reading only the
    # mapping short-circuited a valid fixture to "nothing mapped".
    if fixture:
        linked = max(linked, len(fixture))
    if document_requested and not linked:
        result = {
            "status": "fail",
            "error": "no-layer-mapped-to-a-figma-ref",
            "detail": ("the FigCraft document answered but no layer carried a "
                       "figmaRef, so nothing can be compared. Rebuild the mapping "
                       "with build_direct.py (writes build-direct-result.json) or "
                       "pass --no-document to ask for a spec-only comparison."),
            "notes": notes,
        }
        dump(workdir / args.geometry_out, result)
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 1

    spec_path = (workdir / args.build_spec).resolve()
    command = ["--metadata", str((workdir / args.metadata_out).resolve()),
               "--build-result", str((workdir / args.build_result).resolve()),
               "--out", str((workdir / args.report_out).resolve()),
               "--top", str(args.top)]
    if spec_path.is_file():
        command += ["--build-spec", str(spec_path)]
    if fixture:
        # The validator needs the measured tree, not the mapping it came from.
        # Write it next to the report so a run can be inspected afterwards.
        measured_path = workdir / "figcraft-context-fixture.json"
        dump(measured_path, tree)
        command += ["--figcraft-context", str(measured_path.resolve())]
    elif tree:
        command += ["--figcraft-context", str((workdir / args.figcraft_context).resolve())]
    if args.strict:
        command.append("--strict")
    validated = run_script(ASPECT_RATIO_VALIDATOR, command, check=False)
    report_path = (workdir / args.report_out).resolve()
    report = load(report_path) if report_path.is_file() else {}
    summary = report.get("summary") or {}

    # Position is the other half of geometry: a node can keep its shape and
    # still be in the wrong place. It runs on the same measured tree, so it
    # costs no extra document reads.
    layout_report: dict[str, Any] = {}
    layout_summary: dict[str, Any] = {}
    context_path = None
    if fixture:
        context_path = workdir / "figcraft-context-fixture.json"
    elif tree:
        context_path = workdir / args.figcraft_context
    if context_path is not None and context_path.is_file() \
            and not getattr(args, "no_layout", False):
        layout_out = workdir / args.layout_out
        laid_out = run_script(LAYOUT_VALIDATOR, [
            "--metadata", str((workdir / args.metadata_out).resolve()),
            "--figcraft-context", str(context_path.resolve()),
            "--out", str(layout_out.resolve()),
            "--top", str(args.top),
        ], check=False)
        if laid_out["code"]:
            notes.append("layout-validator-failed: " + laid_out["output"][-800:])
        elif layout_out.is_file():
            layout_report = load(layout_out)
            layout_summary = layout_report.get("summary") or {}
            notes.extend(layout_report.get("warnings") or [])

    repair = None
    if getattr(args, "repair", False) or getattr(args, "repair_dry_run", False):
        repair = plan_repair(args, workdir, report_path,
                            dry_run=bool(getattr(args, "repair_dry_run", False))
                            or not getattr(args, "repair", False))
    # A build is only valid if every element kept its shape *and* its place.
    verdicts = [summary.get("verdict", "fail")]
    if layout_summary:
        verdicts.append(layout_summary.get("verdict", "fail"))
    result = {
        "status": "pass" if all(item == "pass" for item in verdicts) else "fail",
        "metadata": str((workdir / args.metadata_out).resolve()),
        "report": str(report_path),
        "summary": summary,
        "layout": {
            "report": str((workdir / args.layout_out).resolve()) if layout_summary else None,
            "summary": layout_summary,
            "worst": (layout_report.get("summary") or {}).get("worst") or [],
        },
        "notes": notes + list(report.get("warnings") or []),
        "validatorExit": validated["code"],
        "evidence": {
            "requestedDocument": document_requested,
            "layersMappedToFigma": linked,
            "source": "figcraft-document" if linked else "build-spec",
        },
    }
    if repair is not None:
        result["repair"] = repair
    dump(workdir / args.geometry_out, result)
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0 if result["status"] == "pass" or not args.strict else 1


def plan_repair(args: argparse.Namespace, workdir: Path, report_path: Path,
                dry_run: bool) -> dict[str, Any]:
    """Correct the build spec from the distortion report. Never touches FigCraft."""
    spec_path = (workdir / args.build_spec).resolve()
    if not spec_path.is_file():
        return {"status": "fail", "error": f"missing spec {spec_path}"}
    # The repaired spec is a sibling of the spec it was derived from: writing
    # in place would be overwritten by the next `prepare`.
    spec_out = (workdir / args.repair_spec_out).resolve()
    command = ["--report", str(report_path), "--spec", str(spec_path),
               "--plan-out", str((workdir / args.repair_plan).resolve()),
               "--journal-out", str((workdir / args.repair_journal).resolve()),
               "--spec-out", str(spec_out),
               "--tolerance", str(args.repair_tolerance),
               "--headroom", str(args.repair_headroom)]
    if dry_run:
        command.append("--dry-run")
    result = run_script(ASPECT_RATIO_REPAIR, command, check=False)
    plan_path = (workdir / args.repair_plan).resolve()
    plan = load(plan_path) if plan_path.is_file() else {}
    return {"status": plan.get("status", "fail"),
            "summary": plan.get("summary") or {},
            "dryRun": dry_run,
            "applied": result["code"] == 0 and not dry_run,
            "plan": str(plan_path),
            "journal": str((workdir / args.repair_journal).resolve()),
            "spec": str(spec_path),
            "repairedSpec": str(spec_out) if not dry_run else None,
            "rerun": [f"build --spec {Path(args.repair_spec_out).name} --root-id <parentId>",
                      "geometry --refresh --strict"]}


def child_relative_spec(spec: dict[str, Any], root_id: int,
                        ids: dict[str, int]) -> dict[str, Any]:
    """Respell every child position inside the frame actually created.

    The build sends a spec node's `x`/`y` straight to `create_node`, and
    FigCraft reads them as relative to the parent frame. A root-relative spec
    therefore only lands children correctly while the root box sits at the
    spec's own origin. Moving the root afterwards (a reused frame, a file whose
    frames sit elsewhere on the page) keeps the box but breaks every child by
    the page delta, so the positions are recomputed from the ids that exist.

    A node whose parent id is unknown keeps its spec position rather than
    guessing; that layer is already reported as missing by the build.
    """
    if not isinstance(root_id, int) or not ids:
        return spec
    with Client(client_name="figma-to-figcraft-run-place") as client:
        tree = client.tool("get_node", {"id": root_id, "depth": 0})
    bounds = tree.get("absoluteBounds") if isinstance(tree, dict) else None
    if not isinstance(bounds, dict):
        raise RuntimeError(f"root {root_id} has no absoluteBounds")
    cell: dict[str, tuple[float, float]] = {}

    def walk(node: Any) -> None:
        if not isinstance(node, dict):
            return
        box = node.get("absoluteBounds") if isinstance(node.get("absoluteBounds"), dict) else {}
        ref = canonical_ref(node.get("figmaRef") or "")
        if node.get("id") in ids.values() and box.get("x") is not None:
            for spec_ref, layer_id in ids.items():
                if layer_id == node.get("id"):
                    cell[spec_ref] = (float(box["x"]), float(box["y"]))
                    break
        elif ref and box.get("x") is not None:
            cell[ref] = (float(box["x"]), float(box["y"]))
        for child in node.get("children") or []:
            walk(child)

    walk(tree)
    origin = (float(bounds["x"]), float(bounds["y"]))
    shifted = copy.deepcopy(spec)
    moved = 0
    for node in shifted.get("nodes", []):
        if not isinstance(node, dict):
            continue
        ref = canonical_ref(node.get("figmaRef") or "")
        parent_ref = canonical_ref(node.get("parentRef") or "")
        geometry = node.get("geometry") or {}
        if ref not in cell or not parent_ref:
            continue
        parent_box = cell.get(parent_ref)
        if parent_box is None:
            parent_id = ids.get(parent_ref)
            parent_box = origin if parent_id == root_id else None
        if parent_box is None:
            continue
        x = round(cell[ref][0] - parent_box[0], 3)
        y = round(cell[ref][1] - parent_box[1], 3)
        if (x, y) != (geometry.get("x"), geometry.get("y")):
            moved += 1
        geometry["x"], geometry["y"] = x, y
        node["geometry"] = geometry
    shifted["repositionedChildren"] = moved
    return shifted


def reusable_root(client, page_id: int) -> dict[str, Any] | None:
    """The frame a rerun should rebuild into instead of adding another one.

    Test runs used to leave their frame behind, so a document accumulated one
    stacked `Page` per run. Reusing the frame keeps the page as it was left:
    same place, same size, children replaced.
    """
    document = client.tool("inspect_document", {})
    for page in document.get("pages") or []:
        if page.get("id") != page_id:
            continue
        frames = [child for child in page.get("children") or []
                  if isinstance(child, dict) and child.get("type") == "FRAME"]
        if not frames:
            return None
        return max(frames, key=lambda frame: frame.get("id") or 0)
    return None


def cmd_run(args: argparse.Namespace) -> int:
    workdir = Path(args.workdir).expanduser().resolve()
    home = Path.home().resolve()
    if workdir == home or home in workdir.parents:
        raise ValueError(f"refusing to work inside $HOME: {workdir}")
    workdir.mkdir(parents=True, exist_ok=True)

    node_id = args.node_id.replace("-", ":")
    report: dict[str, Any] = {
        "status": "pass",
        "workdir": str(workdir),
        "fileKey": args.file_key,
        "nodeId": node_id,
        "offsetX": args.offset_x,
        "offsetY": args.offset_y,
        "steps": [],
        "warnings": [],
    }

    def record(name: str, result: dict[str, Any], fatal: bool = True,
               attempt: int | None = None) -> dict[str, Any]:
        entry: dict[str, Any] = {"step": name, "code": result["code"]}
        if result.get("startedAt") and result.get("finishedAt"):
            entry["startedAt"] = result["startedAt"]
            entry["finishedAt"] = result["finishedAt"]
        if attempt is not None:
            entry["attempt"] = attempt
        if result["json"] is not None:
            entry["result"] = result["json"]
        elif result["output"]:
            entry["output"] = result["output"][-2000:]
        report["steps"].append(entry)
        if result["code"] and fatal:
            raise RuntimeError(f"{name} failed ({result['code']}): {result['output'][-2000:]}")
        return result

    try:
        acquire_argv: list[object] = [
            "--workdir", workdir, "--file-key", args.file_key,
            "--node-id", args.node_id, "--description", args.description,
            "--density", args.density, "--target-width", args.target_width,
        ]
        if args.session_id:
            acquire_argv += ["--session-id", args.session_id]
        if args.page_id is not None:
            acquire_argv += ["--page-id", args.page_id]
        if getattr(args, "lookup_workers", None):
            acquire_argv += ["--lookup-workers", str(args.lookup_workers)]
        if getattr(args, "refresh_page_cache", False):
            acquire_argv += ["--refresh-page-cache"]

        # The filter is an input to the plan, not something derived from it, so
        # it is written before the scan-to-plan step that reads it.
        layout_refs = [value.strip() for value in args.layout_refs.split(",") if value.strip()]
        dump(workdir / "layout-filter.json", layout_refs)
        report["steps"].append({"step": "layout_filter", "result": {"refs": layout_refs}})

        clear_sources(workdir)
        staging_map = (workdir / STAGING_MAP).resolve()
        staging_map.unlink(missing_ok=True)

        def acquire_with_retry() -> dict[str, Any]:
            result = run_script(ACQUIRE, acquire_argv, check=False)
            record("acquire", result, fatal=False, attempt=1)
            if not result["code"]:
                report["acquireAttempts"] = 1
                return result
            # A stale Figma MCP session can return malformed SSE repeatedly.
            # Retry once with a fresh session before declaring the run broken.
            clear_sources(workdir)
            retry_argv: list[object] = []
            skip_value = False
            for value in acquire_argv:
                if skip_value:
                    skip_value = False
                    continue
                if value == "--session-id":
                    skip_value = True
                    continue
                retry_argv.append(value)
            result = run_script(ACQUIRE, retry_argv, check=False)
            record("acquire", result, attempt=2)
            report["acquireAttempts"] = 2
            return result

        with ThreadPoolExecutor(max_workers=3) as pool:
            acquire_future = pool.submit(acquire_with_retry)
            metadata_path = workdir / "raw/metadata.txt"
            context_path = workdir / "raw/design-context.txt"
            wait_for_sources([metadata_path, context_path],
                             done=lambda: acquire_future.done(), timeout=900.0)

            context_source = context_path.read_text(encoding="utf-8")
            asset_map_path = workdir / "asset-map.json"
            base_map = load(asset_map_path) if asset_map_path.is_file() else {}
            base_map["assets"] = pending_asset_map(context_source)
            dump(asset_map_path, base_map)
            dump(staging_map, {"assets": base_map["assets"]})

            # The download writes to a staging map so it cannot race the plan's
            # nodeRef annotations in the main map. Scan can use the pending
            # URLs immediately, without waiting for the screenshot fetch.
            download_future = pool.submit(run_script, DOWNLOAD_ASSETS, [
                "--workdir", workdir, "--map", staging_map, "--workers", 4,
            ], False)
            scan_future = pool.submit(run_script, DFS_SCAN, [
                "--workdir", workdir, "--node-id", args.node_id,
                "--out", workdir / "dfs-scan.json", "--strict",
            ])
            scan_result = scan_future.result()
            record("dfs_scan", scan_result)
            record("dfs_to_plan", run_script(DFS_TO_PLAN, [
                "--scan", workdir / "dfs-scan.json",
                "--out", workdir / "figcraft-plan.json",
                "--build-spec", workdir / "build-spec.json",
                "--asset-map", workdir / "asset-map.json",
                # The plan has to describe the tree the builder will create, and the
                # builder keeps auto layout only for the refs in this list.
                "--layout-filter", workdir / "layout-filter.json", "--strict"]))

            download = download_future.result()
            record("download_assets", download, fatal=False)
            if download["code"]:
                report["warnings"].append(
                    {"code": "asset-download-failures",
                     "message": "classifying failed assets against the emitted plan"})
            downloaded = load(staging_map) if staging_map.is_file() else None
            dump(asset_map_path, merge_asset_maps(load(asset_map_path), downloaded))
            report["steps"].append({"step": "merge_asset_map",
                                    "result": {"staging": str(staging_map)}})
            acquire_result = acquire_future.result()
            if acquire_result["code"]:
                raise RuntimeError(f"acquire failed ({acquire_result['code']}): "
                                   f"{acquire_result['output'][-2000:]}")

        plan = load(workdir / "figcraft-plan.json")
        report["steps"].append({"step": "text_fit",
                                 "result": plan.get("textFit") or {}})
        if plan.get("unresolved"):
            raise ValueError(f"plan has {len(plan['unresolved'])} unresolved nodes")
        spec = load(workdir / "build-spec.json")
        validate_spec_root(spec, node_id)
        shutil.copy2(workdir / "build-spec.json", workdir / "build-spec-original.json")
        report["steps"].append({"step": "freeze_spec",
                                 "result": {"out": str(workdir / "build-spec-original.json")}})

        asset_map = load(workdir / "asset-map.json")
        assets = asset_map.get("assets", {}) if isinstance(asset_map, dict) else {}
        referenced = plan_asset_vars(plan)
        failed = [name for name, entry in assets.items()
                  if isinstance(entry, dict) and entry.get("status") == "failed"]
        unreferenced = [name for name in failed if name not in referenced]
        referenced_failed = [name for name in failed if name in referenced]
        if referenced_failed:
            raise ValueError(f"referenced assets failed to download: {referenced_failed}")
        if unreferenced:
            report["warnings"].append(
                {"code": "unreferenced-assets-failed", "assets": unreferenced,
                 "message": "not attached to any emitted node; placement skipped"})

        record("plan_to_dict", run_script(PLAN_TO_DICT, [
            "--workdir", workdir, "--key", "dfsRef"]))

        with Client(client_name="figma-to-figcraft-run") as client:
            document = client.tool("inspect_document", {})
        page_id = args.figcraft_page_id if args.figcraft_page_id is not None else document.get("currentPage")
        if not isinstance(page_id, int):
            raise ValueError(f"no FigCraft page id: {page_id}")
        report["figcraftPageId"] = page_id

        common = ["--workdir", workdir, "--source-spec", "build-spec-original.json",
                  "--spec-out", "build-spec.json", "--layout-filter", "layout-filter.json"]
        record("prepare", run_script(CLI, [
            "prepare", *common, "--offset-x", args.offset_x, "--offset-y", args.offset_y]))

        # Reuse the frame a previous run built instead of appending another one
        # beside it: a rerun has to leave the page where it found it.
        reuse = not getattr(args, "fresh_frame", False)
        target = None
        if reuse:
            with Client(client_name="figma-to-figcraft-run-reuse") as client:
                target = reusable_root(client, page_id)
        if isinstance(target, dict) and isinstance(target.get("id"), int):
            root_id = target["id"]
            report["reusedRootId"] = root_id
            report["steps"].append({"step": "reuse_root",
                                    "result": {"id": root_id, "name": target.get("name")}})
            with Client(client_name="figma-to-figcraft-run-clear") as client:
                client.tool("run_command", {"command": "transform.moveTo",
                                            "params": {"ids": [root_id],
                                                       "x": args.offset_x,
                                                       "y": args.offset_y}})
                cleared = client.tool("run_command", {"command": "edit.delete",
                                                      "params": {"ids": [root_id]}})
            report["steps"].append({"step": "clear_root", "result": cleared})
            # The frame is gone, so its id can only be reused, not referenced:
            # top-level nodes go back to the page and take the frame's place.
            inside = page_id
        else:
            inside = page_id

        record("build", run_script(CLI, [
            "build", *common, "--root-id", inside]))

        build_result = load(workdir / "build-direct-result.json")
        created = collect_ids(build_result)
        root_id = created.get(root_ref(spec))
        if not isinstance(root_id, int):
            raise ValueError("build result has no id for the root frame")
        report["rootId"] = root_id

        # Inline spans are one Figma text layer with several painted runs. The
        # builder can only set the base fill, so apply each run to the range of
        # the layer that now exists instead of painting the whole box one color.
        style_commands = text_layout.style_commands(spec, created)
        if style_commands:
            with Client(client_name="figma-to-figcraft-run-text-runs") as style_client:
                style_result = text_layout.apply_styles(style_client, style_commands)
            report["steps"].append({"step": "text_run_styles",
                                     "result": style_result})
            if style_result.get("status") == "fail":
                raise RuntimeError(
                    f"text run styling failed: {style_result.get('failed')} command(s)")

        # Children are rebuilt inside whatever frame now exists at that id, so
        # their coordinates have to be the frame's, not the spec's. Writing them
        # back keeps plan, asset placement and verify reading the same numbers
        # the build used.
        spec = child_relative_spec(spec, root_id, created)
        dump(workdir / "build-spec.json", spec)
        report["steps"].append({"step": "reposition_children",
                                "result": {"moved": spec.get("repositionedChildren", 0)}})

        record("asset_plan", run_script(CLI, [
            "plan", *common, "--offset-x", args.offset_x, "--offset-y", args.offset_y,
            "--plan", "figcraft-plan.json", "--build-result", "build-direct-result.json",
            "--asset-map", "asset-map.json", "--layout-offset", "layout-offset.json",
            "--plan-out", "asset-placement-ready.json",
            "--exec-out", "asset-execution-plan.json", "--allow-unreferenced-skips"]))
        record("asset_dry_run", run_script(CLI, [
            "assets", "--workdir", workdir, "--dry-run"]))
        record("asset_apply", run_script(CLI, [
            "assets", "--workdir", workdir]))

        built = workdir / "figcraft-built.png"
        with Client(client_name="figma-to-figcraft-run-export") as client:
            response = client.tool("export", {"ids": [root_id], "format": "png",
                                              "path": str(built)})
        report["steps"].append({"step": "export", "result": response})
        if not built.is_file():
            raise RuntimeError(f"export did not write {built}")

        record("verify", run_script(CLI, [
            "verify", *common, "--offset-x", args.offset_x, "--offset-y", args.offset_y,
            "--exec-file", "asset-execution-plan.json",
            "--layout-offset", "layout-offset.json",
            "--build-result", "build-direct-result.json",
            "--root-id", root_id, "--tolerance", 24,
            "--compare-image", built, "--compare-image", workdir / "reference.png",
            "--verify-out", "verify-wiring.json"]))

        execution = load(workdir / "asset-execution-result.json")

        # Shape and place are the other two thirds of "did it build right".
        # They used to live only behind the `geometry` subcommand, so a run
        # reported pass without ever asking whether an element kept its aspect
        # ratio or its position. They run here, from the ids this build wrote,
        # because that is the only moment both the mapping and the layers exist.
        record("geometry", run_script(CLI, [
            "geometry", "--workdir", workdir, "--scan", "dfs-scan.json",
            "--build-spec", "build-spec.json",
            "--build-result", "build-direct-result.json",
            # The build result is the only ref -> id mapping that exists: FigCraft
            # does not persist `codeLinks`, so a document-only measurement finds
            # nothing to compare against and refuses for the wrong reason.
            "--fixture", "build-direct-result.json",
            "--root-id", str(root_id), "--refresh"]))

        verification = load(workdir / "verify-wiring.json")
        geometry_result = load(workdir / "geometry-validation.json")
        build_errors = [str(item) for item in (build_result.get("errors") or [])]
        if build_errors:
            # A layer the document put somewhere else, or refused, is a wrong
            # drawing even when every other step reported pass.
            raise RuntimeError(f"build placed {len(build_errors)} layer(s) wrong: "
                               f"{build_errors[:3]}")
        # Geometry is a verdict, not a report: `--strict` exits nonzero on a
        # distorted image or a misplaced layer, and a pass that ignores it is
        # the pass this step exists to prevent.
        if geometry_result.get("status") != "pass":
            raise RuntimeError(
                "geometry failed: shape "
                f"{(geometry_result.get('summary') or {}).get('verdict')}, "
                f"layout {(geometry_result.get('layout', {}).get('summary') or {}).get('verdict')}"
                f" — {geometry_result.get('error') or geometry_result.get('report')}")
        comparisons = []
        for item in verification.get("comparisons", []):
            result = item.get("result", {})
            comparisons.append({
                "image": Path(item.get("image", "")).name,
                "changedPercent": result.get("changedPercent"),
                "differences": result.get("total"),
            })
        summary = {
            "status": "pass",
            "workdir": str(workdir),
            "figmaNode": node_id,
            "figcraftPageId": page_id,
            "rootId": root_id,
            "assetsPlaced": len(execution.get("results", [])),
            "geometry": {
                "status": geometry_result.get("status"),
                "shape": (geometry_result.get("summary") or {}).get("verdict"),
                "layout": (geometry_result.get("layout", {}).get("summary") or {}).get("verdict"),
                "layoutSummary": {
                    key: value for key, value
                    in (geometry_result.get("layout", {}).get("summary") or {}).items()
                    if key != "worst"},
            },
            "warnings": report["warnings"],
            "comparisons": comparisons,
            "report": str(workdir / "port-run.json"),
        }
        dump(workdir / "port-run.json", report)
        print(json.dumps(summary, indent=2, ensure_ascii=False))
        return 0
    except Exception as error:  # noqa: BLE001 - one-shot reports every failure
        report["status"] = "fail"
        report["error"] = str(error)
        dump(workdir / "port-run.json", report)
        print(json.dumps({"status": "fail", "error": str(error),
                          "report": str(workdir / "port-run.json")}, indent=2,
                         ensure_ascii=False))
        return 1
