#!/usr/bin/env python3
"""Pure helpers for running asset placement sequences as FigCraft batches."""
from __future__ import annotations

from typing import Any

BATCH_TOOL = "batch"
MUTATIONS = ("node.set", "node.reparent", "image.place", "edit.delete")


def _ref(value: Any, index: int) -> Any:
    if isinstance(value, str):
        if value == "$imported":
            return {"$ref": f"a{index}_import"}
        if value == "$importedChild":
            return {"$ref": f"a{index}_node", "field": "children/0/id"}
        if value == "$placed":
            return {"$ref": f"a{index}_placed"}
        return value
    if isinstance(value, list):
        return [_ref(item, index) for item in value]
    if isinstance(value, dict):
        return {key: _ref(item, index) for key, item in value.items()}
    return value


def _resolve(value: Any, imported: Any, child: Any, placed: Any) -> Any:
    if isinstance(value, str):
        if value == "$imported":
            return imported
        if value == "$importedChild":
            return child
        if value == "$placed":
            return placed
        return value
    if isinstance(value, list):
        return [_resolve(item, imported, child, placed) for item in value]
    if isinstance(value, dict):
        return {key: _resolve(item, imported, child, placed) for key, item in value.items()}
    return value


def _steps(entry: dict[str, Any]) -> list[dict[str, Any]]:
    if entry.get("tool") == "sequence":
        return list(entry.get("steps") or [])
    args = entry.get("args") or {}
    return [{"command": args.get("command", "unknown"), "params": args.get("params") or {}}]


def _static_ids(params: dict[str, Any]) -> list[int]:
    values: list[Any] = []
    for key in ("id", "target"):
        if key in params:
            values.append(params[key])
    values.extend(params.get("ids") or [])
    ids: list[int] = []
    for value in values:
        if isinstance(value, int) and not isinstance(value, bool) and value not in ids:
            ids.append(value)
    return ids


def build(entries: list[dict[str, Any]], start_index: int = 0) -> dict[str, Any]:
    """Turn placement entries into one command list plus step-to-asset metadata."""
    commands: list[dict[str, Any]] = []
    meta: list[dict[str, Any]] = []
    deletes: list[dict[str, Any]] = []
    for offset, entry in enumerate(entries):
        index = start_index + offset
        asset = entry.get("asset")
        for step in _steps(entry):
            command = step.get("command")
            original = step.get("params") or {}
            params = _ref(original, index)
            if command == "edit.delete":
                deletes.append({"asset": index, "assetName": asset,
                                "command": command, "params": original})
                continue
            if command == "file.import":
                alias = f"a{index}_import"
                commands.append({"command": command, "params": params, "as": alias})
                meta.append({"asset": index, "assetName": asset, "command": command,
                             "params": params, "original": original, "kind": "import"})
                child_alias = f"a{index}_node"
                child_params = {"id": {"$ref": alias}, "fields": ["children"]}
                commands.append({"command": "node.get", "params": child_params,
                                 "as": child_alias})
                meta.append({"asset": index, "assetName": asset, "command": "node.get",
                             "params": child_params, "original": child_params,
                             "kind": "child"})
                continue
            if command == "image.place":
                alias = f"a{index}_placed"
                commands.append({"command": command, "params": params, "as": alias})
                meta.append({"asset": index, "assetName": asset, "command": command,
                             "params": params, "original": original, "kind": "placed"})
                continue
            commands.append({"command": command, "params": params})
            meta.append({"asset": index, "assetName": asset, "command": command,
                         "params": params, "original": original, "kind": "step"})
    return {"commands": commands, "meta": meta, "deletes": deletes,
            "assetCount": len(entries), "startIndex": start_index}


def snapshot_batch(batch: dict[str, Any]) -> dict[str, Any]:
    """Read pre-mutation state for static ids in a single batch."""
    ids: list[int] = []
    for item in batch["meta"]:
        command = item["command"]
        if command not in MUTATIONS:
            continue
        for node_id in _static_ids(item["original"]):
            if node_id not in ids:
                ids.append(node_id)
    return {"commands": [{"command": "node.get", "params": {"id": node_id}}
                         for node_id in ids],
            "ids": ids}


def parse_snapshots(results: list[dict[str, Any]],
                    reads: dict[str, Any]) -> dict[int, dict[str, Any]]:
    snapshots: dict[int, dict[str, Any]] = {}
    for result, node_id in zip(results, reads["ids"]):
        value = result.get("result") if isinstance(result, dict) else None
        if isinstance(value, dict):
            snapshots[node_id] = value
    return snapshots


def parse(results: list[dict[str, Any]], batch: dict[str, Any]) -> dict[int, dict[str, Any]]:
    """Map batch results back to per-asset created ids and step failures."""
    if len(results) != len(batch["meta"]):
        raise ValueError(f"batch returned {len(results)} results for "
                         f"{len(batch['meta'])} steps")
    states: dict[int, dict[str, Any]] = {}
    for index in range(batch["startIndex"], batch["startIndex"] + batch["assetCount"]):
        states[index] = {"steps": [], "failed": False, "errors": [],
                         "imported": None, "importedChild": None, "placed": None,
                         "empty": None}
    for result, item in zip(results, batch["meta"]):
        state = states[item["asset"]]
        ok = isinstance(result, dict) and result.get("ok") is True
        value = result.get("result") if isinstance(result, dict) else None
        step = {"command": item["command"], "params": item["params"],
                "original": item["original"], "kind": item["kind"],
                "ok": ok, "response": value,
                "error": result.get("error") if isinstance(result, dict) else str(result)}
        state["steps"].append(step)
        if not ok:
            state["failed"] = True
            state["errors"].append({"command": item["command"],
                                    "message": step["error"] or "batch step failed"})
            continue
        if item["kind"] == "import":
            imported = value.get("id") if isinstance(value, dict) else value
            if isinstance(imported, int) and not isinstance(imported, bool):
                state["imported"] = imported
            else:
                state["failed"] = True
                state["errors"].append({"command": "file.import",
                                        "message": f"no id returned: {value}"})
        elif item["kind"] == "child":
            children = value.get("children") if isinstance(value, dict) else None
            if not children:
                if state["imported"] is not None and not state["failed"]:
                    state["empty"] = {"asset": item["assetName"],
                                      "imported": state["imported"]}
                continue
            child = children[0].get("id") if isinstance(children[0], dict) else None
            if isinstance(child, int) and not isinstance(child, bool):
                state["importedChild"] = child
            else:
                state["failed"] = True
                state["errors"].append({"command": "file.import",
                                        "message": "imported SVG has no child"})
        elif item["kind"] == "placed":
            placed = value.get("id") if isinstance(value, dict) else value
            if isinstance(placed, int) and not isinstance(placed, bool):
                state["placed"] = placed
    return states


def verification_batch(entries: list[dict[str, Any]],
                       states: dict[int, dict[str, Any]],
                       start_index: int = 0) -> dict[str, Any]:
    """Check imported layers and placeholders after the placement batch."""
    commands: list[dict[str, Any]] = []
    meta: list[dict[str, Any]] = []
    for offset, entry in enumerate(entries):
        if entry.get("tool") != "sequence":
            continue
        index = start_index + offset
        state = states[index]
        targets: list[tuple[str, Any]] = []
        if state["imported"] is not None:
            targets.append(("importedRoot", state["imported"]))
        if state["importedChild"] is not None:
            targets.append(("importedChild", state["importedChild"]))
        placeholder = entry.get("placeholder")
        if isinstance(placeholder, int) and not isinstance(placeholder, bool):
            targets.append(("placeholder", placeholder))
        for label, node_id in targets:
            commands.append({"command": "node.get", "params": {"id": node_id}})
            meta.append({"asset": index, "label": label, "id": node_id})
    return {"commands": commands, "meta": meta}


def parse_verification(results: list[dict[str, Any]],
                       reads: dict[str, Any], count: int,
                       start_index: int = 0) -> dict[int, dict[str, Any]]:
    verified: dict[int, dict[str, Any]] = {}
    for index in range(start_index, start_index + count):
        verified[index] = {"status": "fail", "checks": []}
    for result, item in zip(results, reads["meta"]):
        value = result.get("result") if isinstance(result, dict) else None
        verified[item["asset"]]["checks"].append({
            "label": item["label"], "id": item["id"],
            "present": isinstance(value, dict),
        })
    for entry in verified.values():
        if entry["checks"]:
            entry["status"] = "pass" if all(check["present"]
                                            for check in entry["checks"]) else "fail"
    return verified


def delete_batch(batch: dict[str, Any], states: dict[int, dict[str, Any]],
                 indexes: set[int]) -> dict[str, Any]:
    """Defer placeholder deletion until every replacement has been verified."""
    commands: list[dict[str, Any]] = []
    meta: list[dict[str, Any]] = []
    for item in batch["deletes"]:
        if item["asset"] not in indexes:
            continue
        state = states[item["asset"]]
        params = _resolve(item["params"], state["imported"],
                          state["importedChild"], state["placed"])
        commands.append({"command": item["command"], "params": params})
        meta.append({"asset": item["asset"], "command": item["command"],
                     "params": params})
    return {"commands": commands, "meta": meta}


def run_batch(client: Any, commands: list[dict[str, Any]], label: str) -> list[dict[str, Any]]:
    response = client.tool(BATCH_TOOL, {"commands": commands, "label": label,
                                        "onError": "continue"})
    if not isinstance(response, list):
        raise RuntimeError(f"batch returned an unexpected response: {response}")
    return response
