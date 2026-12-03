#!/usr/bin/env python3
"""Regression tests for transactional asset execution and recovery."""
from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

import asset_transaction as tx  # noqa: E402
import figcraft_wiring  # noqa: E402


def dump(path: Path, data: object) -> None:
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


class FakeClient:
    """Records commands and keeps just enough document state for tests."""

    def __init__(self, fail_at=None, missing_ids=(), empty_imports=0):
        self.fail_at = fail_at or {}
        self.missing_ids = set(missing_ids)
        self.empty_imports = empty_imports
        self.nodes = {101: {"id": 101, "x": 10, "y": 20, "clip": False},
                      102: {"id": 102, "x": 0, "y": 0, "clip": False}}
        self.calls: list[tuple[str, dict]] = []
        self.counts: dict[str, int] = {}

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def tool(self, name, params):
        self.calls.append((name, deepcopy(params)))
        if name == "get_node":
            node_id = params["id"]
            if node_id in self.missing_ids or node_id not in self.nodes:
                return None
            return deepcopy(self.nodes[node_id])
        if name != "run_command":
            raise AssertionError(f"unexpected tool {name}: {params}")
        command = params["command"]
        self.counts[command] = self.counts.get(command, 0) + 1
        if self.counts[command] in self.fail_at.get(command, ()):
            return {"ok": False, "error": f"injected {command} failure"}
        args = params.get("params", {})
        if command == "file.import":
            root = 200 + sum(1 for call in self.calls
                             if call[0] == "run_command" and call[1]["command"] == "file.import") - 1
            child = root + 10000
            if self.empty_imports > 0:
                # A transparent source exports as an empty group: the import
                # answers with a layer that holds nothing.
                self.empty_imports -= 1
                self.nodes[root] = {"id": root, "x": 0, "y": 0, "clip": True,
                                    "children": []}
                return {"ok": True, "id": root}
            self.nodes[root] = {"id": root, "x": 0, "y": 0, "clip": True,
                                "children": [{"id": child}]}
            self.nodes[child] = {"id": child, "x": 0, "y": 0, "clip": True}
            return {"ok": True, "id": root}
        if command == "edit.delete":
            for node_id in args.get("ids", []):
                self.nodes.pop(node_id, None)
            return {"ok": True}
        if command == "node.set":
            node = self.nodes.get(args.get("id"))
            if node is not None:
                node.update({key: value for key, value in args.items()
                             if key not in ("id", "absolute")})
            return {"ok": True}
        if command == "node.reparent":
            return {"ok": True}
        if command == "image.place":
            return {"ok": True}
        raise AssertionError(f"unexpected command {command}: {params}")

    def commands(self, command):
        return [params for name, params in self.calls
                if name == "run_command" and params["command"] == command]


def sequence(placeholder=101, asset="icon:1:1"):
    return {
        "asset": asset,
        "tool": "sequence",
        "placeholder": placeholder,
        "steps": [
            {"command": "file.import", "params": {"path": "/tmp/icon.svg", "x": 0, "y": 0}},
            {"command": "node.set", "params": {"id": "$imported", "clip": False}},
            {"command": "node.reparent", "params": {"ids": ["$imported"], "parent": 102}},
            {"command": "node.set", "params": {"id": "$importedChild", "x": 0, "y": 0}},
            {"command": "node.set", "params": {"id": "$imported", "x": 10, "y": 20}},
            {"command": "edit.delete", "params": {"ids": [placeholder]}},
        ],
    }


class TestAssetTransactions(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.workdir = Path(self.temp.name)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def opts(self, dry_run=False) -> SimpleNamespace:
        return SimpleNamespace(workdir=str(self.workdir), exec_file="exec.json",
                               result="asset-execution-result.json",
                               journal="asset-execution-journal.json", dry_run=dry_run,
                               asset_batch=False)

    def run_assets(self, entries, client, dry_run=False):
        dump(self.workdir / "exec.json", {"placements": entries})
        with contextlib.redirect_stdout(io.StringIO()):
            code = figcraft_wiring.cmd_assets(self.opts(dry_run), lambda: client)
        result = json.loads((self.workdir / "asset-execution-result.json").read_text())
        journal = json.loads((self.workdir / "asset-execution-journal.json").read_text())
        return code, result, journal

    def test_failed_mutation_rolls_back_import_without_deleting_placeholder(self) -> None:
        client = FakeClient(fail_at={"node.set": (2,)})
        code, result, journal = self.run_assets([sequence()], client)
        self.assertEqual(code, 1)
        self.assertEqual(result["status"], "fail")
        self.assertEqual(result["errors"][0]["kind"], "property-update-failed")
        self.assertEqual(result["errors"][0]["command"], "node.set")
        asset = journal["assets"][0]
        self.assertEqual(asset["status"], "rolled_back")
        self.assertIn(101, client.nodes)
        self.assertNotIn(200, client.nodes)
        deleted = [item["params"]["ids"] for item in client.commands("edit.delete")]
        self.assertEqual(deleted, [[200]])
        self.assertIsNotNone(asset["checkpoint"])
        self.assertEqual(asset["checkpoint"]["status"], "rolled_back")
        self.assertEqual(result["counts"]["rolled_back"], 1)

    def test_empty_svg_is_skipped_not_failed(self) -> None:
        """A source with no geometry is reported as skipped, and undone."""
        client = FakeClient(empty_imports=1)
        code, result, journal = self.run_assets([sequence()], client)
        self.assertEqual(code, 0)
        self.assertEqual(result["status"], "pass")
        self.assertEqual(result["errors"], [])
        self.assertEqual(len(result["skipped"]), 1)
        self.assertEqual(result["skipped"][0]["kind"], "empty-source-svg")
        self.assertEqual(result["counts"]["skipped"], 1)
        # The import still existed, so it must be gone again.
        self.assertNotIn(200, client.nodes)
        self.assertEqual([item["params"]["ids"] for item in client.commands("edit.delete")],
                         [[200]])
        # The placeholder is untouched: nothing replaced it.
        self.assertIn(101, client.nodes)

    def test_empty_svg_compensation_is_journaled_before_the_refusal(self) -> None:
        """The undo record exists even though the check fails afterwards."""
        client = FakeClient(empty_imports=1)
        code, result, journal = self.run_assets([sequence()], client)
        asset = journal["assets"][0]
        self.assertEqual(asset["status"], "skipped")
        self.assertEqual([item["status"] for item in asset["compensations"]], ["applied"])

    def test_partial_status_when_later_asset_fails(self) -> None:
        client = FakeClient(fail_at={"node.set": (4,)})
        entries = [sequence(), sequence(placeholder=103, asset="logo:2:2")]
        client.nodes[103] = {"id": 103, "x": 5, "y": 5}
        code, result, journal = self.run_assets(entries, client)
        self.assertEqual(code, 2)
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["executed"], 2)
        self.assertEqual([item["status"] for item in journal["assets"]],
                         ["committed", "rolled_back"])
        self.assertNotIn(101, client.nodes)
        self.assertIn(103, client.nodes)
        self.assertIn(10200, client.nodes)
        self.assertEqual([item["checkpoint"]["status"] for item in journal["assets"]],
                         ["committed", "rolled_back"])

    def test_verification_gate_prevents_placeholder_deletion(self) -> None:
        client = FakeClient(missing_ids=(10200,))
        code, result, journal = self.run_assets([sequence()], client)
        self.assertEqual(code, 1)
        self.assertEqual(result["errors"][0]["kind"], "replacement-verification-failed")
        self.assertEqual(journal["assets"][0]["verification"]["status"], "fail")
        self.assertIn(101, client.nodes)
        self.assertNotIn(200, client.nodes)
        self.assertEqual([item["params"]["ids"] for item in client.commands("edit.delete")],
                         [[200]])

    def test_interrupted_journal_is_recovered_on_next_run(self) -> None:
        dump(self.workdir / "exec.json", {"placements": []})
        dump(self.workdir / "asset-execution-journal.json", {
            "schema": tx.SCHEMA,
            "status": "running",
            "execution": "exec.json",
            "dryRun": False,
            "assets": [{
                "asset": "icon:1:1",
                "status": "running",
                "placeholder": 101,
                "operations": [],
                "createdIds": [200, 201],
                "compensations": [{"command": "edit.delete", "params": {"ids": [200]},
                                   "reason": "imported root 200", "status": "pending"}],
                "checkpoint": None,
                "error": None,
            }],
            "recoveries": [],
        })
        client = FakeClient()
        with contextlib.redirect_stdout(io.StringIO()):
            code = figcraft_wiring.cmd_assets(self.opts(), lambda: client)
        journal = json.loads((self.workdir / "asset-execution-journal.json").read_text())
        self.assertEqual(code, 0)
        self.assertEqual([item["params"]["ids"] for item in client.commands("edit.delete")],
                         [[200]])
        self.assertEqual(journal["recoveries"][0]["status"], "rolled_back")
        self.assertEqual(journal["status"], "pass")

    def test_dry_run_does_not_touch_client(self) -> None:
        class NoCalls(FakeClient):
            def tool(self, name, params):
                raise AssertionError(f"dry-run called {name}: {params}")

        code, result, _ = self.run_assets([sequence()], NoCalls(), dry_run=True)
        self.assertEqual(code, 0)
        self.assertTrue(result["dryRun"])
        self.assertEqual(result["status"], "pass")
        self.assertEqual(result["results"][0]["status"], "committed")
        self.assertEqual(len(result["results"][0]["responses"]), 6)

    def test_missing_plan_still_writes_final_report(self) -> None:
        client = FakeClient()
        with contextlib.redirect_stdout(io.StringIO()):
            code = figcraft_wiring.cmd_assets(self.opts(), lambda: client)
        result = json.loads((self.workdir / "asset-execution-result.json").read_text())
        self.assertEqual(code, 1)
        self.assertEqual(result["status"], "fail")
        self.assertEqual(result["errors"][0]["kind"], "execution-session-failed")


class TestPlanShape(unittest.TestCase):
    """A plan comes back keyed or as the raw list, and placement runs on both."""

    def test_a_list_plan_is_read_by_ref(self):
        import asset_placer
        plan = {"nodes": [{"dfsRef": "1:2", "parentRef": "1:1",
                           "geometry": {"x": 16, "y": 12, "width": 16, "height": 16}}]}
        self.assertEqual(asset_placer.plan_geometry(plan, "1:2")["x"], 16.0)
        self.assertEqual(asset_placer.parent_id(plan, {"1:1": 900}, "1:2"), 900)

    def test_a_keyed_plan_still_works(self):
        import asset_placer
        plan = {"nodes": {"1:2": {"parentRef": "1:1",
                                 "geometry": {"x": 8, "y": 4, "width": 32, "height": 32}}}}
        self.assertEqual(asset_placer.plan_geometry(plan, "1:2")["y"], 4.0)
        self.assertEqual(asset_placer.parent_id(plan, {"1:1": 42}, "1:2"), 42)

    def test_an_unknown_ref_is_empty_not_a_crash(self):
        import asset_placer
        self.assertEqual(asset_placer.plan_geometry({"nodes": []}, "9:9"), {})
        self.assertIsNone(asset_placer.parent_id({"nodes": []}, {}, "9:9"))


if __name__ == "__main__":
    unittest.main()


class TestRasterReplacesItsPlaceholder(unittest.TestCase):
    """A raster must become a real image layer, not a fill on an empty vector.

    The placeholder `build_direct.py` creates for a raster is a VECTOR with no
    path. Painting an image onto it draws nothing (it exports pure black), so
    placement has to add a layer and drop the empty one.
    """

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.workdir = Path(self.temp.name)
        (self.workdir / "assets").mkdir()
        (self.workdir / "assets" / "photo.png").write_bytes(b"\x89PNG\r\n\x1a\n")
        dump(self.workdir / "figcraft-plan.json", {"nodes": {
            "1:1": {"dfsRef": "1:1", "parentRef": "1:0",
                    "geometry": {"x": 8, "y": 688, "width": 32, "height": 32}},
            "1:0": {"dfsRef": "1:0", "parentRef": None,
                    "geometry": {"x": 0, "y": 0, "width": 100, "height": 900}},
        }})
        dump(self.workdir / "asset-map.json", {"assets": {"photo": {
            "path": "assets/photo.png", "status": "downloaded", "mediaType": "image/png",
            "nodeRef": "1:1", "nodeIndex": 0}}})

    def tearDown(self) -> None:
        self.temp.cleanup()

    def commands(self):
        import asset_placer
        assets = asset_placer.asset_records(asset_placer.load_json(
            str(self.workdir / "asset-map.json")))
        plan = asset_placer.load_json(str(self.workdir / "figcraft-plan.json"))
        commands, skipped = asset_placer.build_commands(
            str(self.workdir), plan, {"1:1": 501, "1:0": 500}, assets, "fit", None, [])
        self.assertEqual(skipped, [])
        self.assertEqual(len(commands), 1)
        return commands[0][2]["steps"]

    def test_image_is_placed_as_its_own_layer(self) -> None:
        steps = self.commands()
        self.assertEqual(steps[0]["command"], "image.place")

    def test_the_placement_carries_no_target(self) -> None:
        params = self.commands()[0]["params"]
        self.assertNotIn("target", params,
                         "painting the placeholder leaves an empty vector: it exports black")
        self.assertEqual(params["parent"], 500)
        self.assertEqual(params["width"], 32)
        self.assertEqual(params["height"], 32)

    def test_the_empty_placeholder_is_deleted(self) -> None:
        steps = self.commands()
        self.assertEqual(steps[-1]["command"], "edit.delete")
        self.assertEqual(steps[-1]["params"]["ids"], [501])

    def test_nothing_touches_the_placeholder_after_it_is_deleted(self) -> None:
        """A late `node.set` on a deleted id fails the whole asset.

        The radius step used to sit after `edit.delete`, so every asset came
        back `no such node 16014` and was rolled back.
        """
        steps = self.commands()
        deleted_at = next(index for index, step in enumerate(steps)
                          if step["command"] == "edit.delete")
        after = steps[deleted_at + 1:]
        touching = [step for step in after
                    if step.get("params", {}).get("id") == 501]
        self.assertEqual(touching, [], f"steps after the delete target it: {touching}")

    def test_a_rounded_placeholder_is_rounded_before_it_goes(self) -> None:
        dump(self.workdir / "build-spec.json", {"nodes": [
            {"ids": {"figcraft": 501},
             "properties": {"type": "vector", "cornerRadius": 9999}}]})
        steps = self.commands()
        radius = [step for step in steps
                  if step["command"] == "node.set"
                  and "cornerRadius" in step.get("params", {})]
        self.assertEqual(len(radius), 1, "the avatar radius should be applied once")
        # The new layer carries the shape: it is what the reader sees, and the
        # placeholder is gone by the time this runs.
        self.assertEqual(radius[0]["params"]["id"], "$placed")


class TestSvgInk(unittest.TestCase):
    """A stroke-only icon must keep its stroke colour, not become a black fill.

    `<svg fill="none">` with `stroke="#3B0764"` on its paths has no fill to
    read, and FigCraft's importer fills every imported vector regardless — so
    an untinted import turns a thin purple outline into a solid black blob.
    """

    def write(self, name: str, body: str) -> str:
        import tempfile
        from pathlib import Path
        folder = tempfile.mkdtemp()
        path = Path(folder) / name
        path.write_text(body, encoding="utf-8")
        return str(path)

    def test_a_stroke_only_icon_reports_its_stroke(self):
        import asset_placer
        path = self.write("icon.svg", '<svg fill="none"><path stroke="#3B0764" '
                                      'stroke-width="1.125" d="M0 0L1 1"/></svg>')
        ink = asset_placer.svg_ink(path)
        self.assertEqual(ink["color"], "#3B0764")
        self.assertEqual(ink["paint"], "stroke")
        self.assertEqual(ink["strokeWeight"], 1.125)

    def test_an_explicit_fill_wins_over_a_stroke(self):
        import asset_placer
        path = self.write("mixed.svg", '<svg fill="none"><path fill="#22C55E" '
                                       'stroke="white" d="M0 0L1 1"/></svg>')
        ink = asset_placer.svg_ink(path)
        self.assertEqual(ink["color"], "#22C55E")
        self.assertEqual(ink["paint"], "fill")

    def test_the_root_fill_none_is_not_an_ink(self):
        import asset_placer
        path = self.write("empty.svg", '<svg fill="none"><path d="M0 0L1 1"/></svg>')
        self.assertIsNone(asset_placer.svg_ink(path))

    def test_a_stroke_becomes_strokes_not_fills(self):
        import asset_placer
        steps = asset_placer.ink_steps(
            self.write("icon.svg", '<svg fill="none"><path stroke="#3B0764" '
                                   'stroke-width="1.125" d="M0 0L1 1"/></svg>'), None)
        self.assertEqual(len(steps), 1)
        params = steps[0]["params"]
        self.assertEqual(params["id"], "$importedChild")
        self.assertEqual(params["fills"], [], "a stroke icon must not be filled")
        self.assertEqual(params["strokes"], [{"type": "solid", "color": "#3B0764"}])
        self.assertEqual(params["strokeWeight"], 1.125)

    def test_a_fill_svg_gets_its_own_colour(self):
        import asset_placer
        steps = asset_placer.ink_steps(
            self.write("logo.svg", '<svg fill="none"><path fill="#FAF5FF" '
                                   'd="M0 0L1 1"/></svg>'), None)
        self.assertEqual(steps[0]["params"]["fills"],
                         [{"type": "solid", "color": "#FAF5FF"}])
