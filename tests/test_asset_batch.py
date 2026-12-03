#!/usr/bin/env python3
"""Regression tests for batched asset placement."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

import asset_batch as ab  # noqa: E402
import asset_batch_executor as abe  # noqa: E402
import asset_transaction as tx  # noqa: E402
import figcraft_wiring  # noqa: E402


def resolve(value, refs):
    if isinstance(value, dict) and "$ref" in value:
        base = refs[value["$ref"]]
        for part in value.get("field", "").split("/"):
            if part:
                base = base[int(part)] if isinstance(base, list) else base[part]
        return base
    if isinstance(value, list):
        return [resolve(item, refs) for item in value]
    if isinstance(value, dict):
        return {key: resolve(item, refs) for key, item in value.items()}
    return value


class BatchClient:
    """A tiny document that understands ref-aware `batch` calls."""

    def __init__(self):
        self.nodes = {101: {"id": 101, "x": 10, "y": 20, "cornerRadius": 0},
                      102: {"id": 102, "x": 0, "y": 0}}
        self.batches: list[dict] = []
        self.next_id = 200

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def tool(self, name, params):
        if name == "get_node":
            node = self.nodes.get(params["id"])
            return deepcopy(node) if node is not None else None
        if name == "run_command":
            return self._command(params["command"],
                                 resolve(params.get("params", {}), {}))
        if name != "batch":
            raise AssertionError(f"unexpected tool {name}: {params}")
        self.batches.append(params)
        refs: dict[str, object] = {}
        results: list[dict] = []
        for step in params["commands"]:
            command = step["command"]
            args = resolve(step.get("params", {}), refs)
            result = self._command(command, args)
            ok = not (isinstance(result, dict) and result.get("ok") is False)
            results.append({"step": len(results), "command": command, "ok": ok,
                            "result": result if ok else None,
                            "error": None if ok else result.get("error")})
            if step.get("as") and ok:
                if command in ("file.import", "image.place") and isinstance(result, dict):
                    refs[step["as"]] = result.get("id", result)
                else:
                    refs[step["as"]] = result
        return results

    def _command(self, command, args):
        if command == "node.get":
            node = self.nodes.get(args["id"])
            if not isinstance(node, dict):
                return None
            if args.get("fields") == ["children"]:
                return {"id": node["id"], "children": deepcopy(node.get("children", []))}
            return deepcopy(node)
        if command == "file.import":
            root = self.next_id
            child = root + 10000
            self.next_id += 1
            self.nodes[root] = {"id": root, "x": 0, "y": 0,
                                "children": [{"id": child}]}
            self.nodes[child] = {"id": child, "x": 0, "y": 0}
            return {"ok": True, "id": root}
        if command == "image.place":
            placed = self.next_id
            self.next_id += 1
            self.nodes[placed] = {"id": placed, "x": 0, "y": 0}
            return {"ok": True, "id": placed}
        if command == "node.set":
            node = self.nodes.get(args.get("id"))
            if node is not None:
                node.update({key: value for key, value in args.items()
                             if key not in ("id", "absolute")})
            return {"ok": True}
        if command == "node.reparent":
            return {"ok": True}
        if command == "edit.delete":
            for node_id in args.get("ids", []):
                self.nodes.pop(node_id, None)
            return {"ok": True}
        raise AssertionError(f"unexpected command {command}: {args}")


def svg_entry(placeholder=101, asset="icon:1:1"):
    return {
        "asset": asset,
        "tool": "sequence",
        "placeholder": placeholder,
        "steps": [
            {"command": "node.set", "params": {"id": placeholder, "cornerRadius": 8}},
            {"command": "file.import", "params": {"path": "/tmp/icon.svg", "x": 0, "y": 0}},
            {"command": "node.set", "params": {"id": "$imported", "clip": False}},
            {"command": "node.reparent", "params": {"ids": ["$imported"], "parent": 102}},
            {"command": "node.set", "params": {"id": "$importedChild", "x": 1}},
            {"command": "edit.delete", "params": {"ids": [placeholder]}},
        ],
    }


def image_entry():
    return {
        "asset": "avatar:2:2",
        "tool": "sequence",
        "placeholder": 101,
        "steps": [
            {"command": "image.place", "params": {"path": "/tmp/avatar.png", "parent": 102}},
            {"command": "node.set", "params": {"id": "$placed", "cornerRadius": 20}},
            {"command": "edit.delete", "params": {"ids": [101]}},
        ],
    }


class TestAssetBatchHelpers(unittest.TestCase):
    def test_build_rewrites_placeholders_and_defers_delete(self):
        batch = ab.build([svg_entry(), image_entry()])
        commands = batch["commands"]
        imported = next(step for step in commands if step["command"] == "file.import")
        child = next(step for step in commands if step["command"] == "node.get")
        placed = next(step for step in commands if step["command"] == "image.place")
        self.assertEqual(imported["as"], "a0_import")
        self.assertEqual(child["params"]["id"], {"$ref": "a0_import"})
        self.assertIn({"$ref": "a0_node", "field": "children/0/id"},
                      [step["params"].get("id") for step in commands])
        self.assertEqual(placed["as"], "a1_placed")
        self.assertEqual(len(batch["deletes"]), 2)
        self.assertTrue(all(item["command"] == "edit.delete" for item in batch["deletes"]))

    def test_snapshot_batch_collects_static_ids_once(self):
        batch = ab.build([svg_entry(), svg_entry(placeholder=103, asset="icon:2:2")])
        reads = ab.snapshot_batch(batch)
        self.assertEqual(reads["ids"], [101, 103])

    def test_parse_maps_results_to_assets(self):
        batch = ab.build([svg_entry()])
        results = [
            {"ok": True, "result": {"ok": True}},
            {"ok": True, "result": {"ok": True, "id": 200}},
            {"ok": True, "result": {"id": 200, "children": [{"id": 10200}]}},
            {"ok": True, "result": {"ok": True}},
            {"ok": True, "result": {"ok": True}},
            {"ok": True, "result": {"ok": True}},
        ]
        states = ab.parse(results, batch)
        self.assertFalse(states[0]["failed"])
        self.assertEqual(states[0]["imported"], 200)
        self.assertEqual(states[0]["importedChild"], 10200)

    def test_parse_reports_empty_import_without_failure(self):
        batch = ab.build([svg_entry()])
        results = [
            {"ok": True, "result": {"ok": True}},
            {"ok": True, "result": {"ok": True, "id": 200}},
            {"ok": True, "result": {"id": 200, "children": []}},
            {"ok": True, "result": {"ok": True}},
            {"ok": True, "result": {"ok": True}},
            {"ok": True, "result": {"ok": True}},
        ]
        states = ab.parse(results, batch)
        self.assertEqual(states[0]["empty"], {"asset": "icon:1:1", "imported": 200})
        self.assertFalse(states[0]["failed"])

    def test_parse_reports_failed_step(self):
        batch = ab.build([svg_entry()])
        results = [{"ok": False, "error": "boom"}] * len(batch["commands"])
        states = ab.parse(results, batch)
        self.assertTrue(states[0]["failed"])
        self.assertEqual(states[0]["errors"][0]["command"], "node.set")

    def test_verification_and_delete_batches(self):
        entries = [svg_entry()]
        batch = ab.build(entries)
        states = ab.parse([{"ok": True, "result": {"ok": True}},
                           {"ok": True, "result": {"ok": True, "id": 200}},
                           {"ok": True, "result": {"children": [{"id": 10200}]}},
                           {"ok": True, "result": {"ok": True}},
                           {"ok": True, "result": {"ok": True}},
                           {"ok": True, "result": {"ok": True}}], batch)
        reads = ab.verification_batch(entries, states)
        self.assertEqual([item["label"] for item in reads["meta"]],
                         ["importedRoot", "importedChild", "placeholder"])
        verified = ab.parse_verification(
            [{"ok": True, "result": {"id": 200}},
             {"ok": True, "result": {"id": 10200}},
             {"ok": True, "result": {"id": 101}}], reads, 1)
        self.assertEqual(verified[0]["status"], "pass")
        deletes = ab.delete_batch(batch, states, {0})
        self.assertEqual(deletes["commands"][0]["params"], {"ids": [101]})


class TestReplacementLayers(unittest.TestCase):
    def test_reads_replacement_id_from_a_batched_response(self):
        with tempfile.TemporaryDirectory() as temp:
            workdir = Path(temp)
            (workdir / "asset-execution-result.json").write_text(json.dumps({
                "results": [{
                    "placeholder": 101,
                    "responses": [{
                        "command": "batch",
                        "response": [
                            {"command": "node.get", "ok": True, "result": {"id": 101}},
                            {"command": "file.import", "ok": True,
                             "result": {"id": 200}},
                        ],
                    }],
                }],
            }), encoding="utf-8")
            self.assertEqual(figcraft_wiring.replacement_layers(workdir), {"101": 200})

    def test_still_reads_a_sequential_response(self):
        with tempfile.TemporaryDirectory() as temp:
            workdir = Path(temp)
            (workdir / "asset-execution-result.json").write_text(json.dumps({
                "results": [{
                    "placeholder": 101,
                    "responses": [{
                        "command": "file.import",
                        "response": {"id": 300},
                    }],
                }],
            }), encoding="utf-8")
            self.assertEqual(figcraft_wiring.replacement_layers(workdir), {"101": 300})


class TestAssetBatchExecution(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.workdir = Path(self.temp.name)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_svg_and_image_place_in_one_batch(self):
        entries = [svg_entry(), image_entry()]
        client = BatchClient()
        journal = tx.new_journal("exec.json", False)
        states = [tx.add_asset(journal, entry) for entry in entries]
        records = [{"asset": entry["asset"], "responses": [], "status": "running"}
                   for entry in entries]
        errors: list[dict] = []
        skipped: list[dict] = []
        path = self.workdir / "journal.json"
        abe.execute(client, entries, records, states, journal, path, errors, skipped)
        self.assertEqual(errors, [])
        self.assertEqual(skipped, [])
        self.assertEqual([state["status"] for state in states],
                         ["committed", "committed"])
        self.assertEqual([len(record["responses"][0]["response"]) for record in records],
                         [6, 2])
        self.assertEqual([step["command"]
                          for step in records[1]["responses"][0]["response"]],
                         ["image.place", "node.set"])
        self.assertEqual(len(client.batches), 4)
        self.assertEqual([batch.get("label") for batch in client.batches],
                         ["Inspect 2 asset targets", "Place 2 assets",
                          "Verify 2 assets", "Delete asset placeholders"])
        self.assertNotIn(101, client.nodes)
        self.assertIn(200, client.nodes)
        self.assertIn(10200, client.nodes)
        self.assertIn(201, client.nodes)
        self.assertEqual(states[0]["createdIds"], [200, 10200])
        self.assertEqual(states[1]["createdIds"], [201])
        self.assertEqual(states[0]["verification"]["status"], "pass")
        self.assertEqual(states[1]["verification"]["status"], "pass")
        undo = [item["params"].get("cornerRadius") for item in states[0]["compensations"]
                if item["command"] == "node.set"]
        self.assertEqual(undo, [0])

    def test_placeholder_delete_failure_rolls_back_only_that_asset(self):
        entries = [svg_entry(), svg_entry(placeholder=103, asset="icon:2:2")]
        client = BatchClient()
        client.nodes[103] = {"id": 103, "x": 5, "y": 5, "cornerRadius": 0}
        original_delete = client._command

        def delete_once(command, args):
            if command == "edit.delete" and args.get("ids") == [103]:
                return {"ok": False, "error": "injected delete failure"}
            return original_delete(command, args)

        client._command = delete_once
        journal = tx.new_journal("exec.json", False)
        states = [tx.add_asset(journal, entry) for entry in entries]
        records = [{"asset": entry["asset"], "responses": [], "status": "running"}
                   for entry in entries]
        errors: list[dict] = []
        skipped: list[dict] = []
        abe.execute(client, entries, records, states, journal,
                    self.workdir / "journal.json", errors, skipped)
        self.assertEqual(states[0]["status"], "committed")
        self.assertEqual(states[1]["status"], "rolled_back")
        self.assertEqual([error["asset"] for error in errors], ["icon:2:2"])
        self.assertNotIn(101, client.nodes)
        self.assertIn(103, client.nodes)

    def test_dry_run_still_uses_the_sequential_path(self):
        client = BatchClient()
        workdir = self.workdir
        (workdir / "exec.json").write_text(json.dumps({"placements": [svg_entry(),
                                                                     svg_entry()]}),
                                           encoding="utf-8")
        opts = SimpleNamespace(workdir=str(workdir), exec_file="exec.json",
                               result="result.json", journal="journal.json",
                               dry_run=True)
        with mock.patch("builtins.print"):
            code = figcraft_wiring.cmd_assets(opts, lambda: client)
        self.assertEqual(code, 0)
        self.assertEqual(client.batches, [])
