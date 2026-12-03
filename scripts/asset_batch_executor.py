#!/usr/bin/env python3
"""Execute a placement plan with a few FigCraft batch calls."""
from __future__ import annotations

from pathlib import Path
from typing import Any

import asset_batch as ab
import asset_transaction as tx
from asset_placer import substitute


def execute(client: Any, entries: list[dict[str, Any]],
            records: list[dict[str, Any]], states: list[dict[str, Any]],
            journal: dict[str, Any], journal_path: Path,
            errors: list[dict[str, Any]],
            skipped: list[dict[str, Any]]) -> None:
    """Place all assets, verify, then delete placeholders in three round trips."""
    batch = ab.build(entries)
    for state in states:
        state["status"] = "running"
    tx.save_journal(journal_path, journal)

    reads = ab.snapshot_batch(batch)
    snapshots: dict[int, dict[str, Any]] = {}
    if reads["commands"]:
        snapshot_results = ab.run_batch(client, reads["commands"],
                                        f"Inspect {len(entries)} asset targets")
        snapshots = ab.parse_snapshots(snapshot_results, reads)

    results = ab.run_batch(client, batch["commands"], f"Place {len(entries)} assets")
    parsed = ab.parse(results, batch)
    for index in range(len(entries)):
        state = states[index]
        record = records[index]
        info = parsed[index]
        state["createdIds"] = [value for value in (info["imported"], info["importedChild"],
                                                   info["placed"])
                               if isinstance(value, int) and not isinstance(value, bool)]
        indices = [position for position, item in enumerate(batch["meta"])
                   if item["asset"] == index]
        record["responses"].append({
            "command": "batch",
            "params": {"onError": "continue", "steps": indices,
                       "deferredDeletes": sum(1 for item in batch["deletes"]
                                              if item["asset"] == index)},
            "response": [results[position] for position in indices],
        })
        meta_by_step = [item for item in batch["meta"] if item["asset"] == index]
        for step, item in zip(info["steps"], meta_by_step):
            if not step["ok"] or item["kind"] == "child":
                continue
            params = substitute(item["original"], info["imported"],
                                info["importedChild"], info["placed"])
            targets = tx.target_ids(params)
            before = {str(key): snapshots[key] for key in targets if key in snapshots}
            undo = tx.compensation_records(
                item["command"], params,
                {key: snapshots[key] for key in targets if key in snapshots},
                state["createdIds"],
            )
            if item["kind"] == "import" and info["imported"] is not None:
                undo = tx.compensation_records("file.import", params, {},
                                               [info["imported"]])
            if item["kind"] == "placed" and info["placed"] is not None:
                undo = [{"command": "edit.delete", "params": {"ids": [info["placed"]]},
                         "reason": f"placed image {info['placed']}", "status": "pending"}]
            operation = {"command": item["command"], "params": params,
                         "response": step["response"], "status": "success",
                         "createdIds": [], "compensations": [], "before": before}
            state["operations"].append(operation)
            state["compensations"].extend(undo)
            operation["compensations"].extend(undo)
        tx.save_journal(journal_path, journal)

    failures: dict[int, Exception] = {}
    for index, info in parsed.items():
        if info["empty"]:
            failures[index] = tx.EmptySvgAsset(info["empty"]["asset"],
                                               info["empty"]["imported"])
        elif info["failed"]:
            first = info["errors"][0]
            failures[index] = tx.AssetFailure(
                first["command"], first["message"] or "batch step failed")

    verification = ab.verification_batch(entries, parsed)
    verify_results = (ab.run_batch(client, verification["commands"],
                                   f"Verify {len(entries)} assets")
                      if verification["commands"] else [])
    verified = ab.parse_verification(verify_results, verification, len(entries))

    for index, entry in enumerate(entries):
        if index in failures or entry.get("tool") != "sequence":
            continue
        record = records[index]
        state = states[index]
        record["verification"] = verified[index]
        state["verification"] = verified[index]
        tx.save_journal(journal_path, journal)
        if verified[index]["status"] != "pass":
            failures[index] = tx.AssetFailure("verify", "replacement verification failed",
                                              stage="verify")

    def finish(index: int) -> None:
        state = states[index]
        state["checkpoint"] = {
            "status": state["status"],
            "operations": len(state["operations"]),
            "createdIds": list(state["createdIds"]),
            "at": tx.utc_now(),
        }
        tx.save_journal(journal_path, journal)

    def roll_back(index: int, error: Exception) -> None:
        asset = entries[index].get("asset")
        classified = tx.error_record(error)
        states[index]["error"] = classified
        records[index]["error"] = classified
        if isinstance(error, tx.EmptySvgAsset):
            skipped.append({"asset": asset, "kind": "empty-source-svg",
                            "message": str(error)})
        else:
            errors.append({"asset": asset, **classified})
        try:
            tx.apply_compensations(client, states[index], journal, journal_path)
        except Exception as rollback_error:  # noqa: BLE001 - keep the report honest
            errors.append({"asset": asset,
                           **tx.error_record(rollback_error, "rollback", "rollback")})
        finish(index)

    for index, error in failures.items():
        roll_back(index, error)
    for index in range(len(entries)):
        if index not in failures:
            states[index]["status"] = "committed"
            records[index]["status"] = "committed"
            finish(index)

    deletable = {index for index in range(len(entries))
                 if index not in failures and entries[index].get("tool") == "sequence"}
    deletes = ab.delete_batch(batch, parsed, deletable)
    if not deletes["commands"]:
        return
    delete_results = ab.run_batch(client, deletes["commands"], "Delete asset placeholders")
    for result, item in zip(delete_results, deletes["meta"]):
        ok = isinstance(result, dict) and result.get("ok") is True
        record = records[item["asset"]]
        record["responses"].append({"command": "edit.delete", "params": item["params"],
                                    "response": result})
        if ok:
            continue
        message = result.get("error") if isinstance(result, dict) else str(result)
        roll_back(item["asset"],
                  tx.AssetFailure("edit.delete", message or "placeholder delete failed"))
    tx.save_journal(journal_path, journal)
