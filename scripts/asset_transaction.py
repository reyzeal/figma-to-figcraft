#!/usr/bin/env python3
"""Transaction journal and compensation for FigCraft asset execution.

Every mutation is written to the journal before and after it runs, together
with the node ids it created and the command that can undo it. A failed asset
is rolled back on the spot; an interrupted asset is recovered on the next
non-dry run. The journal is the audit trail for both cases.
"""
from __future__ import annotations

import contextlib
import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA = 1

MUTATIONS = ("node.set", "node.reparent", "image.place", "edit.delete")

ERROR_KINDS = {
    "file.import": "asset-import-failed",
    "node.set": "property-update-failed",
    "node.reparent": "hierarchy-update-failed",
    "image.place": "image-place-failed",
    "edit.delete": "placeholder-delete-failed",
    "verify": "replacement-verification-failed",
    "rollback": "compensation-failed",
    "session": "execution-session-failed",
}

FAILED_STATUSES = ("failed", "rolled_back", "rollback_incomplete", "rollback_failed")


class AssetFailure(RuntimeError):
    """A step failed with a known command and stage."""

    def __init__(self, command: str, message: str, stage: str = "execute") -> None:
        super().__init__(message)
        self.command = command
        self.stage = stage


class EmptySvgAsset(AssetFailure):
    """The source SVG carries no geometry, so there is nothing to place.

    Figma exports exactly what the document holds, and a fully transparent
    icon exports as an empty group. That is a property of the source, not a
    transient failure: retrying cannot fix it, and calling it an error would
    make every such port look broken.
    """

    def __init__(self, asset: Any, imported: int) -> None:
        super().__init__("file.import",
                         f"{asset}: the source SVG has no geometry (empty group), "
                         f"nothing to place")
        self.asset = asset
        self.imported = imported


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def save_json(path: Path, value: Any) -> None:
    """Write JSON atomically so a crash cannot leave a truncated journal."""
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(dir=str(path.parent),
                                             prefix=f"{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(value, handle, indent=2, ensure_ascii=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        raise


def new_journal(execution: str, dry_run: bool) -> dict[str, Any]:
    return {
        "schema": SCHEMA,
        "status": "running",
        "execution": execution,
        "dryRun": dry_run,
        "startedAt": utc_now(),
        "assets": [],
        "recoveries": [],
    }


def load_journal(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if (isinstance(data, dict) and data.get("schema") == SCHEMA
            and isinstance(data.get("assets"), list)):
        return data
    return None


def save_journal(path: Path, journal: dict[str, Any]) -> None:
    journal["updatedAt"] = utc_now()
    save_json(path, journal)


def add_asset(journal: dict[str, Any], entry: dict[str, Any]) -> dict[str, Any]:
    asset = {
        "asset": entry.get("asset"),
        "status": "pending",
        "placeholder": entry.get("placeholder"),
        "operations": [],
        "createdIds": [],
        "compensations": [],
        "checkpoint": None,
        "error": None,
        "placed": None,
    }
    journal["assets"].append(asset)
    return asset


def response_failed(response: Any) -> bool:
    return isinstance(response, dict) and (
        response.get("ok") is False or bool(response.get("error"))
    )


def response_message(response: Any) -> str:
    if isinstance(response, dict):
        for key in ("error", "reason", "message"):
            if response.get(key):
                return str(response[key])
    return f"command returned a failed response: {response}"


def error_record(error: Any, command: str = "unknown", stage: str = "execute") -> dict[str, str]:
    if isinstance(error, AssetFailure):
        command = error.command or command
        stage = error.stage or stage
    kind = ERROR_KINDS.get(command, "command-failed")
    if stage == "verify":
        kind = "replacement-verification-failed"
    elif stage == "rollback":
        kind = "compensation-failed"
    elif "child" in str(error).lower() and "import" in str(error).lower():
        kind = "import-structure-failed"
    return {"kind": kind, "command": command, "stage": stage,
            "message": str(error)[:2000]}


def target_ids(params: dict[str, Any]) -> list[int]:
    ids: list[int] = []
    candidates: list[Any] = []
    for key in ("id", "target"):
        if key in params:
            candidates.append(params[key])
    candidates.extend(params.get("ids") or [])
    for value in candidates:
        if isinstance(value, int) and not isinstance(value, bool) and value not in ids:
            ids.append(value)
    return ids


def snapshot(client: Any, node_id: int) -> dict[str, Any] | None:
    try:
        node = client.tool("get_node", {"id": node_id})
    except Exception:  # noqa: BLE001 - inspection must not mask the real step error
        return None
    return node if isinstance(node, dict) else None


def capture_snapshots(client: Any, command: str, params: dict[str, Any],
                      created_ids: list[int]) -> dict[int, dict[str, Any]]:
    """Read pre-mutation state of existing nodes only."""
    if command not in MUTATIONS:
        return {}
    snapshots: dict[int, dict[str, Any]] = {}
    for node_id in target_ids(params):
        if node_id in created_ids:
            continue
        node = snapshot(client, node_id)
        if node is not None:
            snapshots[node_id] = node
    return snapshots


def compensation_records(command: str, params: dict[str, Any],
                         snapshots: dict[int, dict[str, Any]],
                         created_ids: list[int]) -> list[dict[str, Any]]:
    """Build undo commands. Unavailable undo paths are recorded, not hidden."""
    records: list[dict[str, Any]] = []
    if command in MUTATIONS:
        targets = target_ids(params)
        if targets and all(node_id in created_ids for node_id in targets):
            # A node created by this asset is removed with its import root.
            return []
    if command == "file.import":
        for node_id in created_ids:
            records.append({"command": "edit.delete", "params": {"ids": [node_id]},
                            "reason": f"imported root {node_id}", "status": "pending"})
        if not records:
            records.append(_unavailable("file.import returned no node id"))
        return records

    for node_id, node in snapshots.items():
        if command == "node.set":
            keys = [key for key in params
                    if key not in ("id", "ids", "absolute")
                    and key in node
                    and isinstance(node[key], (int, float, str, bool, type(None)))]
            if not keys:
                continue
            values = {key: node[key] for key in keys}
            reason = f"restore {', '.join(keys)} on {node_id}"
            undo_command = "node.set"
            undo_params = {"id": node_id, **values}
        elif command == "node.reparent":
            parent = node.get("parent", node.get("parentId"))
            if not isinstance(parent, int) or isinstance(parent, bool):
                continue
            undo_command = "node.reparent"
            undo_params = {"ids": [node_id], "parent": parent}
            index = node.get("index")
            if isinstance(index, int) and not isinstance(index, bool):
                undo_params["index"] = index
            reason = f"restore parent {parent} on {node_id}"
        elif command == "image.place":
            keys = [key for key in ("fills", "fill") if key in node]
            if not keys:
                continue
            undo_command = "node.set"
            undo_params = {"id": node_id, **{key: node[key] for key in keys}}
            reason = f"restore {', '.join(keys)} on {node_id}"
        else:
            continue
        records.append({"command": undo_command, "params": undo_params,
                        "reason": reason, "status": "pending"})
    if not records:
        records.append(_unavailable(f"no automatic undo for {command}"))
    return records


def _unavailable(reason: str) -> dict[str, Any]:
    return {"command": None, "params": {}, "reason": reason,
            "status": "unavailable"}


def verify_replacement(client: Any, entry: dict[str, Any],
                       state: dict[str, Any]) -> dict[str, Any]:
    """Confirm the import and placeholder are still present before deletion."""
    targets: list[tuple[str, Any]] = []
    if state.get("imported") is not None:
        targets.append(("importedRoot", state["imported"]))
    if state.get("importedChild") is not None:
        targets.append(("importedChild", state["importedChild"]))
    placeholder = entry.get("placeholder")
    if isinstance(placeholder, int) and not isinstance(placeholder, bool):
        targets.append(("placeholder", placeholder))
    checks: list[dict[str, Any]] = []
    for label, node_id in targets:
        present = False
        try:
            node = client.tool("get_node", {"id": node_id, "depth": 1})
            present = isinstance(node, dict)
        except Exception:  # noqa: BLE001 - a failed probe is a failed check
            present = False
        checks.append({"label": label, "id": node_id, "present": present})
    ok = bool(targets) and all(check["present"] for check in checks)
    return {"status": "pass" if ok else "fail", "checks": checks}


def apply_compensations(client: Any, asset: dict[str, Any],
                        journal: dict[str, Any], journal_path: Path) -> list[dict[str, str]]:
    """Undo pending operations in reverse order and checkpoint each attempt."""
    failures: list[dict[str, str]] = []
    for record in reversed(asset["compensations"]):
        if record["status"] != "pending" or not record.get("command"):
            continue
        command = record["command"]
        try:
            response = client.tool("run_command",
                                   {"command": command, "params": record["params"]})
            if response_failed(response):
                raise AssetFailure(command, response_message(response), stage="rollback")
            record["status"] = "applied"
            record["response"] = response
        except Exception as error:  # noqa: BLE001 - keep compensating the rest
            record["status"] = "failed"
            record["error"] = error_record(error, command, "rollback")
            failures.append(record["error"])
        save_journal(journal_path, journal)

    pending = [record for record in asset["compensations"]
               if record["status"] in ("pending", "unavailable", "failed")]
    if failures:
        asset["status"] = "rollback_failed"
    elif pending:
        asset["status"] = "rollback_incomplete"
    else:
        asset["status"] = "rolled_back"
    save_journal(journal_path, journal)
    return failures


def recover_interrupted(client: Any, journal: dict[str, Any],
                        journal_path: Path) -> list[dict[str, Any]]:
    """Compensate assets whose journal checkpoint says they were interrupted."""
    recoveries: list[dict[str, Any]] = []
    for asset in journal["assets"]:
        if asset.get("status") != "running":
            continue
        failures = apply_compensations(client, asset, journal, journal_path)
        recoveries.append({"asset": asset.get("asset"), "status": asset["status"],
                           "failures": failures})
    journal["status"] = "fail" if any(item["failures"] for item in recoveries) else "pass"
    save_journal(journal_path, journal)
    return recoveries


def final_status(journal: dict[str, Any], errors: list[Any] | None = None) -> str:
    assets = journal.get("assets", [])
    committed = [asset for asset in assets if asset["status"] == "committed"]
    unfinished = [asset for asset in assets
                  if asset["status"] == "running" or asset["status"] in FAILED_STATUSES]
    if unfinished or errors:
        return "partial" if committed else "fail"
    return "pass"
