#!/usr/bin/env python3
"""Precompute FigCraft placement arithmetic, then execute it by script.

This is wiring only: existing figma-to-figcraft helpers keep their behaviour.
The LLM reviews the generated JSON instead of hand-calculating x/y offsets.

Subcommands:
    prepare  write the offset spec + layout-offset.json, dry-run the build
    plan     turn the dry-run asset report into a ready-to-execute JSON plan
    assets   execute that plan through the FigCraft MCP client (no open_file)
    verify   check the generated JSON and optionally compare captures

Example:
    python3 figcraft_wiring.py prepare --workdir /tmp/port --offset-x 400
    python3 figcraft_wiring.py build --workdir /tmp/port --root-id 12463
    python3 figcraft_wiring.py plan --workdir /tmp/port --offset-x 400
    python3 figcraft_wiring.py assets --workdir /tmp/port
    python3 figcraft_wiring.py verify --workdir /tmp/port --root-id 12563 \
        --compare-image /tmp/port/figcraft-built.png
"""
from __future__ import annotations

import argparse
import copy
import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))

from asset_placer import (  # noqa: E402
    asset_records,
    build_commands,
    canonical_ref,
    collect_ids,
    substitute,
)
from mcp_client import Client  # noqa: E402

TEXT_CHECK = SCRIPTS / "text_literal_check.py"
BUILD_DIRECT = SCRIPTS / "build_direct.py"
ACQUIRE = SCRIPTS / "acquire.py"
DOWNLOAD_ASSETS = SCRIPTS / "download_assets.py"
DFS_SCAN = SCRIPTS / "dfs_scan.py"
DFS_TO_PLAN = SCRIPTS / "dfs_to_plan.py"
PLAN_TO_DICT = SCRIPTS / "plan_to_dict.py"
DEFAULT_SOURCE_SPEC = "build-spec-original.json"


def load(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def dump(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def run_script(script: Path, argv: list[object], check: bool = True) -> dict[str, Any]:
    command = [sys.executable, str(script), *[str(value) for value in argv]]
    completed = subprocess.run(command, text=True, stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT)
    output = completed.stdout.strip()
    payload = None
    if output:
        try:
            payload = json.loads(output)
        except json.JSONDecodeError:
            pass
    if check and completed.returncode:
        raise RuntimeError(f"{script.name} failed ({completed.returncode}): {output[-2000:]}")
    return {"code": completed.returncode, "output": output, "json": payload}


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
        if name in referenced:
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


def final_import_step(steps: list[dict[str, Any]]) -> dict[str, Any] | None:
    hits = [step for step in steps
            if step.get("command") == "node.set"
            and step.get("params", {}).get("id") == "$imported"
            and "x" in step.get("params", {})]
    return hits[-1] if hits else None


def make_execution_entry(name: str, tool: str, args: dict[str, Any],
                         source_spec: dict[str, Any], ids_reverse: dict[int, str],
                         dx: float, dy: float, inferred: dict[str, Any]) -> dict[str, Any]:
    if tool != "sequence":
        return {"asset": name, "tool": tool, "args": args}

    steps = copy.deepcopy(args.get("steps", []))
    import_step = next((s for s in steps if s.get("command") == "file.import"), None)
    reparent = next((s for s in steps if s.get("command") == "node.reparent"), None)
    final = final_import_step(steps)
    if not (import_step and reparent and final):
        raise ValueError(f"{name}: incomplete SVG sequence")

    target_x = float(final["params"]["x"])
    target_y = float(final["params"]["y"])
    ref = canonical_ref(name.split(":", 1)[-1])
    own_offset = inferred.get(ref, {})
    page_x = target_x + (0 if "x" in own_offset else dx)
    page_y = target_y + (0 if "y" in own_offset else dy)

    parent_id = reparent["params"].get("parent")
    parent_ref = ids_reverse.get(parent_id) if isinstance(parent_id, int) else None
    parent_node = next((n for n in source_spec.get("nodes", [])
                        if canonical_ref(n.get("figmaRef", "")) == canonical_ref(parent_ref or "")), None)
    parent_geometry = (parent_node or {}).get("geometry", {})
    parent_x = float(parent_geometry.get("x", 0) or 0)
    parent_y = float(parent_geometry.get("y", 0) or 0)

    import_step["params"]["x"] = page_x
    import_step["params"]["y"] = page_y
    final["params"]["x"] = target_x - parent_x
    final["params"]["y"] = target_y - parent_y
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
        "pageX": page_x,
        "pageY": page_y,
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
    if args.spec_out != "build-spec.json":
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
    subprocess.run([sys.executable, str(BUILD_DIRECT), "--workdir", str(workdir),
                    "--spec", args.spec_out, "--root-id", str(args.root_id),
                    "--layout-filter", str(workdir / args.layout_filter),
                    "--apply"], check=True)
    print(json.dumps({"status": "pass", "rootId": args.root_id}, indent=2))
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


def cmd_assets(args: argparse.Namespace) -> int:
    workdir = Path(args.workdir).expanduser().resolve()
    plan = load((workdir / args.exec_file).resolve())
    entries = plan.get("placements", [])
    results = []
    errors = []
    with Client(client_name="figma-to-figcraft-wiring") as client:
        for entry in entries:
            record = {"asset": entry.get("asset"), "responses": []}
            if entry.get("tool") == "sequence":
                imported = None
                imported_child = None
                for step in entry.get("steps", []):
                    command = step.get("command")
                    if args.dry_run:
                        # Record the resolved plan only; never mutate the document.
                        record["responses"].append({
                            "command": command,
                            "params": substitute(step.get("params", {}),
                                                 "$imported", "$importedChild"),
                            "response": {"id": "DRY_RUN"},
                        })
                        continue
                    params = substitute(step.get("params", {}), imported, imported_child)
                    response = client.tool("run_command", {"command": command, "params": params})
                    if command == "file.import":
                        imported = response.get("id") if isinstance(response, dict) else response
                        if not isinstance(imported, int):
                            raise RuntimeError(f"{entry['asset']}: file.import returned no id: {response}")
                        node = client.tool("get_node", {"id": imported, "depth": 1})
                        children = node.get("children") if isinstance(node, dict) else None
                        imported_child = children[0].get("id") if children else None
                        if not isinstance(imported_child, int):
                            raise RuntimeError(f"{entry['asset']}: imported SVG has no child")
                    record["responses"].append({"command": command, "params": params,
                                                "response": response})
            else:
                params = entry.get("args", {})
                response = None if args.dry_run else client.tool("run_command", params)
                record["responses"].append({"command": params.get("command"),
                                            "params": params.get("params"),
                                            "response": response or {"id": "DRY_RUN"}})
            results.append(record)
    dump(workdir / args.result, {"status": "pass" if not errors else "fail",
                                 "dryRun": args.dry_run, "results": results, "errors": errors})
    print(json.dumps({"status": "pass", "dryRun": args.dry_run,
                      "executed": len(results), "result": str(workdir / args.result)}, indent=2))
    return 0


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
        geometry = source_nodes.get(asset_ref, {}).get("geometry", {})
        target_x = float(geometry.get("x", 0) or 0)
        target_y = float(geometry.get("y", 0) or 0)
        expected_page_x = target_x + (0 if "x" in inferred.get(asset_ref, {}) else args.offset_x)
        expected_page_y = target_y + (0 if "y" in inferred.get(asset_ref, {}) else args.offset_y)
        if abs(float(entry["pageX"]) - expected_page_x) > 1e-6:
            warnings.append(f"{entry['asset']}: pageX {entry['pageX']} != {expected_page_x}")
        if abs(float(entry["pageY"]) - expected_page_y) > 1e-6:
            warnings.append(f"{entry['asset']}: pageY {entry['pageY']} != {expected_page_y}")
        # Parent id is resolved during plan generation. Verify relative
        # arithmetic against the parent's stored geometry when the id map is
        # available.
        if args.build_result:
            build_result = load((workdir / args.build_result).resolve())
            reverse = reverse_ids(build_result)
            parent_ref = canonical_ref(reverse.get(entry.get("parent"), "") or "")
            parent_geometry = source_nodes.get(parent_ref, {}).get("geometry", {})
            expected_rel_x = target_x - float(parent_geometry.get("x", 0) or 0)
            expected_rel_y = target_y - float(parent_geometry.get("y", 0) or 0)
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

        acquire_result = run_script(ACQUIRE, acquire_argv, check=False)
        record("acquire", acquire_result, fatal=False, attempt=1)
        if acquire_result["code"]:
            # A stale Figma MCP session can return malformed SSE repeatedly.
            # Retry once with a fresh session before declaring the run broken.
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
            acquire_result = run_script(ACQUIRE, retry_argv, check=False)
            record("acquire", acquire_result, attempt=2)
        else:
            report["acquireAttempts"] = 1
        if acquire_result["code"] == 0:
            report["acquireAttempts"] = 2 if len(
                [step for step in report["steps"] if step["step"] == "acquire"]) == 2 else 1

        download = run_script(DOWNLOAD_ASSETS, ["--workdir", workdir, "--workers", 4],
                              check=False)
        record("download_assets", download, fatal=False)
        if download["code"]:
            report["warnings"].append(
                {"code": "asset-download-failures",
                 "message": "classifying failed assets against the emitted plan"})

        record("dfs_scan", run_script(DFS_SCAN, [
            "--workdir", workdir, "--node-id", args.node_id,
            "--out", workdir / "dfs-scan.json", "--strict"]))
        record("dfs_to_plan", run_script(DFS_TO_PLAN, [
            "--scan", workdir / "dfs-scan.json",
            "--out", workdir / "figcraft-plan.json",
            "--build-spec", workdir / "build-spec.json",
            "--asset-map", workdir / "asset-map.json", "--strict"]))

        plan = load(workdir / "figcraft-plan.json")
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

        layout_refs = [value.strip() for value in args.layout_refs.split(",") if value.strip()]
        dump(workdir / "layout-filter.json", layout_refs)
        report["steps"].append({"step": "layout_filter", "result": {"refs": layout_refs}})

        with Client(client_name="figma-to-figcraft-run") as client:
            document = client.tool("inspect_document", {})
        page_id = args.figcraft_page_id if args.figcraft_page_id is not None else document.get("currentPage")
        if not isinstance(page_id, int):
            raise ValueError(f"no FigCraft page id: {page_id}")
        report["figcraftPageId"] = page_id

        common = ["--workdir", workdir, "--source-spec", "build-spec-original.json",
                  "--spec-out", "build-spec.json", "--layout-filter", "layout-filter.json"]
        record("prepare", run_script(Path(__file__).resolve(), [
            "prepare", *common, "--offset-x", args.offset_x, "--offset-y", args.offset_y]))
        record("build", run_script(Path(__file__).resolve(), [
            "build", *common, "--root-id", page_id]))

        build_result = load(workdir / "build-direct-result.json")
        root_id = collect_ids(build_result).get(root_ref(spec))
        if not isinstance(root_id, int):
            raise ValueError("build result has no id for the root frame")
        report["rootId"] = root_id

        record("asset_plan", run_script(Path(__file__).resolve(), [
            "plan", *common, "--offset-x", args.offset_x, "--offset-y", args.offset_y,
            "--plan", "figcraft-plan.json", "--build-result", "build-direct-result.json",
            "--asset-map", "asset-map.json", "--layout-offset", "layout-offset.json",
            "--plan-out", "asset-placement-ready.json",
            "--exec-out", "asset-execution-plan.json", "--allow-unreferenced-skips"]))
        record("asset_dry_run", run_script(Path(__file__).resolve(), [
            "assets", "--workdir", workdir, "--dry-run"]))
        record("asset_apply", run_script(Path(__file__).resolve(), [
            "assets", "--workdir", workdir]))

        built = workdir / "figcraft-built.png"
        with Client(client_name="figma-to-figcraft-run-export") as client:
            response = client.tool("export", {"ids": [root_id], "format": "png",
                                              "path": str(built)})
        report["steps"].append({"step": "export", "result": response})
        if not built.is_file():
            raise RuntimeError(f"export did not write {built}")

        record("verify", run_script(Path(__file__).resolve(), [
            "verify", *common, "--offset-x", args.offset_x, "--offset-y", args.offset_y,
            "--exec-file", "asset-execution-plan.json",
            "--layout-offset", "layout-offset.json",
            "--build-result", "build-direct-result.json",
            "--root-id", root_id, "--tolerance", 24,
            "--compare-image", built, "--compare-image", workdir / "reference.png",
            "--verify-out", "verify-wiring.json"]))

        execution = load(workdir / "asset-execution-result.json")
        verification = load(workdir / "verify-wiring.json")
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


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="command", required=True)

    def common(subparser: argparse.ArgumentParser, offset: bool = False) -> None:
        subparser.add_argument("--workdir", required=True)
        if offset:
            subparser.add_argument("--offset-x", type=float, default=0.0)
            subparser.add_argument("--offset-y", type=float, default=0.0)
        subparser.add_argument("--source-spec", default=DEFAULT_SOURCE_SPEC)
        subparser.add_argument("--spec-out", default="build-spec.json")
        subparser.add_argument("--layout-filter", default="layout-filter.json")

    prep = sub.add_parser("prepare", help="write offset spec and dry-run the build")
    common(prep, offset=True)
    prep.add_argument("--layout-offset", default="layout-offset.json")
    prep.set_defaults(func=cmd_prepare)

    build = sub.add_parser("build", help="apply the precomputed spec")
    common(build)
    build.add_argument("--root-id", required=True, type=int)
    build.set_defaults(func=cmd_build)

    plan = sub.add_parser("plan", help="precompute asset placement JSON")
    common(plan, offset=True)
    plan.add_argument("--plan", default="figcraft-plan.json")
    plan.add_argument("--build-result", default="build-direct-result.json")
    plan.add_argument("--asset-map", default="asset-map.json")
    plan.add_argument("--layout-offset", default="layout-offset.json")
    plan.add_argument("--mode", choices=("fill", "fit", "crop", "tile"), default="fit")
    plan.add_argument("--plan-out", default="asset-placement-ready.json")
    plan.add_argument("--exec-out", default="asset-execution-plan.json")
    plan.add_argument("--allow-unreferenced-skips", action="store_true",
                      help="treat failed assets unused by the emitted plan as warnings")
    plan.set_defaults(func=cmd_plan)

    assets = sub.add_parser("assets", help="execute the precomputed JSON plan")
    assets.add_argument("--workdir", required=True)
    assets.add_argument("--exec-file", default="asset-execution-plan.json")
    assets.add_argument("--result", default="asset-execution-result.json")
    assets.add_argument("--dry-run", action="store_true")
    assets.set_defaults(func=cmd_assets)

    verify = sub.add_parser("verify", help="check JSON arithmetic and compare captures")
    common(verify, offset=True)
    verify.add_argument("--exec-file", default="asset-execution-plan.json")
    verify.add_argument("--layout-offset", default="layout-offset.json")
    verify.add_argument("--build-result", default="build-direct-result.json")
    verify.add_argument("--compare-image", action="append")
    verify.add_argument("--root-id", type=int)
    verify.add_argument("--tolerance", type=float, default=24)
    verify.add_argument("--verify-out", default="verify-wiring.json")
    verify.set_defaults(func=cmd_verify)

    run = sub.add_parser(
        "run",
        help="one-shot port: acquire, scan, emit, build, place, export and verify",
        description="Run the complete compact port flow. Every coordinate is "
                    "precomputed into JSON before any FigCraft mutation.",
    )
    run.add_argument("--workdir", required=True)
    run.add_argument("--file-key", required=True)
    run.add_argument("--node-id", required=True)
    run.add_argument("--figcraft-page-id", type=int,
                     help="default: current FigCraft page from inspect_document")
    run.add_argument("--offset-x", type=float, default=0.0)
    run.add_argument("--offset-y", type=float, default=0.0)
    run.add_argument("--session-id",
                     help="optional Figma session; retried fresh if acquisition fails")
    run.add_argument("--page-id", type=int,
                     help="known Figma page id, skips the page search")
    run.add_argument("--lookup-workers", type=int, default=8,
                     help="parallel Figma page metadata lookups (default 8)")
    run.add_argument("--refresh-page-cache", action="store_true",
                     help="ignore cached page lookup report")
    run.add_argument("--layout-refs", default="",
                     help="comma-separated Figma ref prefixes allowed to keep auto layout")
    run.add_argument("--description", default="DFS scan for FigCraft port")
    run.add_argument("--density", type=float, default=0.8)
    run.add_argument("--target-width", type=float, default=1280)
    run.set_defaults(func=cmd_run)
    return p


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        return args.func(args)
    except (FileNotFoundError, ValueError, RuntimeError, subprocess.CalledProcessError) as error:
        print(json.dumps({"status": "fail", "error": str(error)}, indent=2))
        return 1


if __name__ == "__main__":
    sys.exit(main())
