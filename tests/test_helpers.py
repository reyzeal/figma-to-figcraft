#!/usr/bin/env python3
"""Regression tests for the work directory helper scripts."""
from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

import asset_coordinate_fixes  # noqa: E402
import figcraft  # noqa: E402
import figcraft_wiring  # noqa: E402
import plan_spec  # noqa: E402
import pixel_probe  # noqa: E402
import plan_to_dict  # noqa: E402
import text_literal_check  # noqa: E402
import workdir_report  # noqa: E402


def dump(path: Path, data: object) -> None:
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


class TestHelperScripts(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.workdir = Path(self.temp.name)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_plan_to_dict_keeps_list_backup(self) -> None:
        plan = self.workdir / "figcraft-plan.json"
        dump(plan, {
            "nodes": [
                {"id": "frame:1:1", "dfsRef": "1:1"},
                {"id": "text:1:2", "dfsRef": "1:2"},
            ]
        })
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = plan_to_dict.main(["--plan", str(plan)])
        self.assertEqual(code, 0)
        data = json.loads(plan.read_text(encoding="utf-8"))
        self.assertIsInstance(data["nodes"], dict)
        self.assertEqual(data["nodes"]["1:2"]["id"], "text:1:2")
        backup = self.workdir / "figcraft-plan-list.json"
        self.assertIsInstance(json.loads(backup.read_text(encoding="utf-8"))["nodes"], list)

    def test_wiring_parser_exposes_lookup_tuning(self) -> None:
        opts = figcraft.parser().parse_args([
            "run", "--workdir", str(self.workdir), "--file-key", "key",
            "--node-id", "1:2", "--lookup-workers", "12", "--refresh-page-cache",
        ])
        self.assertEqual(opts.lookup_workers, 12)
        self.assertTrue(opts.refresh_page_cache)

    def test_asset_coordinate_fixes_subtracts_parent_geometry(self) -> None:
        dump(self.workdir / "build-direct-result.json", {"ids": {"1:1": 100, "1:2": 101}})
        dump(self.workdir / "build-spec.json", {
            "nodes": [{"figmaRef": "1:2", "geometry": {"x": 30, "y": 50}}]
        })
        dump(self.workdir / "asset-placement.json", {
            "placements": [{
                "asset": "icon",
                "responses": [
                    {"command": "file.import", "response": {"id": 200}},
                    {"command": "node.reparent", "params": {"parent": 101}, "response": {"ok": True}},
                    {"command": "node.set", "params": {"absolute": True, "id": 200, "x": 30, "y": 100},
                     "response": {"ok": True}},
                ],
            }]
        })
        out = self.workdir / "asset-coordinate-fixes.json"
        with contextlib.redirect_stdout(io.StringIO()):
            code = asset_coordinate_fixes.main(["--workdir", str(self.workdir), "--out", str(out)])
        self.assertEqual(code, 0)
        report = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(report["commands"], [
            {"command": "node.set", "params": {"id": 200, "x": 0.0, "y": 50.0}}
        ])
        self.assertEqual(report["skipped"], [])

    def test_execution_entry_canonical_coordinates_with_nested_parent(self) -> None:
        spec = {
            "coordinateSpace": "parent-relative",
            "nodes": [
                {"figmaRef": "1:1", "parentRef": None, "dfsIndex": 0,
                 "geometry": {"x": 0, "y": 0}},
                {"figmaRef": "1:2", "parentRef": "1:1", "dfsIndex": 1,
                 "geometry": {"x": 100, "y": 20}},
                {"figmaRef": "1:3", "parentRef": "1:2", "dfsIndex": 2,
                 "geometry": {"x": 30, "y": 50}},
                {"figmaRef": "1:4", "parentRef": "1:3", "dfsIndex": 3,
                 "geometry": {"x": 5, "y": 6}},
            ],
        }
        inferred = {"1:1": {"x": 200, "y": 400}}
        self.assertEqual(figcraft_wiring.root_relative_position(spec, "1:4", inferred),
                         (335.0, 476.0))
        self.assertEqual(figcraft_wiring.root_relative_position(spec, "1:3", inferred),
                         (330.0, 470.0))
        args = {
            "placeholder": 88,
            "steps": [
                {"command": "file.import", "params": {"path": "icon.svg", "x": 335, "y": 476}},
                {"command": "node.reparent", "params": {"parent": 99, "index": 0}},
                {"command": "node.set", "params": {
                    "absolute": True, "id": "$imported", "x": 0, "y": 0,
                    "width": 24, "height": 24}},
            ],
        }
        entry = figcraft_wiring.make_execution_entry(
            "icon:1:4", "sequence", args, spec, {99: "1:3"},
            -200, -400, inferred)
        self.assertEqual((entry["pageX"], entry["pageY"]), (335.0, 476.0))
        self.assertEqual((entry["parentRoot"]["x"], entry["parentRoot"]["y"]),
                         (330.0, 470.0))
        self.assertEqual((entry["relativeX"], entry["relativeY"]), (5.0, 6.0))
        self.assertEqual(entry["coordinateSpace"], "root-relative")
        self.assertEqual(entry["canonicalGeometry"], {
            "coordinateSpace": "root-relative", "x": 335.0, "y": 476.0})
        self.assertEqual(entry["relativeCoordinateSpace"], "parent-relative")
        self.assertEqual((entry["steps"][0]["params"]["x"],
                          entry["steps"][0]["params"]["y"]), (335.0, 476.0))
        self.assertEqual((entry["steps"][-1]["params"]["x"],
                          entry["steps"][-1]["params"]["y"]), (5.0, 6.0))
        self.assertNotIn("absolute", entry["steps"][-1]["params"])

        root_relative = json.loads(json.dumps(spec))
        root_relative["coordinateSpace"] = "root-relative"
        root_relative["nodes"][1]["geometry"] = {"x": 100, "y": 20}
        root_relative["nodes"][2]["geometry"] = {"x": 130, "y": 70}
        root_relative["nodes"][3]["geometry"] = {"x": 135, "y": 76}
        same = figcraft_wiring.make_execution_entry(
            "icon:1:4", "sequence", args, root_relative, {99: "1:3"},
            0, 0, inferred)
        self.assertEqual((same["pageX"], same["pageY"]), (335.0, 476.0))
        self.assertEqual((same["relativeX"], same["relativeY"]), (5.0, 6.0))

    def test_spec_generators_declare_coordinate_space(self) -> None:
        spec = plan_spec.build({
            "target": {"rootId": "1:1"},
            "nodes": {"1:1": {"parentRef": None, "geometry": {
                "x": 0, "y": 0, "width": 100, "height": 100}}},
        })
        self.assertEqual(spec["coordinateSpace"], "parent-relative")
        self.assertEqual(figcraft_wiring.spec_coordinate_space({}), "root-relative")
        self.assertEqual(figcraft_wiring.spec_coordinate_space(spec), "parent-relative")

    def test_text_literal_check_flags_wrappers_only(self) -> None:
        spec = self.workdir / "build-spec.json"
        dump(spec, {"nodes": [
            {"figmaRef": "1:1", "properties": {"characters": "Contact"}},
            {"figmaRef": "1:2", "properties": {"characters": "{` Contact`}"}},
        ]})
        result = text_literal_check.check_file(spec)
        self.assertEqual([hit["ref"] for hit in result["hits"]], ["1:2"])
        self.assertEqual(result["hits"][0]["value"], "{` Contact`}")

    def test_workdir_reports_scan_counts_and_reverse_map(self) -> None:
        (self.workdir / "raw").mkdir(exist_ok=True)
        dump(self.workdir / "raw/fetch.json", {"nodeId": "1:1", "targetWidth": 100})
        dump(self.workdir / "asset-map.json", {"assets": {"icon": {"status": "downloaded"}}})
        dump(self.workdir / "dfs-scan.json", {
            "nodes": [{"id": "1:1", "gaps": [{"code": "metadata-node-missing"}]}]
        })
        dump(self.workdir / "build-direct-result.json", {"ids": {"1:1": 55}, "createdCount": 1})
        dump(self.workdir / "asset-placement.json", {"placements": [], "skipped": []})
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = workdir_report.main(["--workdir", str(self.workdir), "--ids", "55"])
        self.assertEqual(code, 0)
        report = json.loads(output.getvalue())
        self.assertEqual(report["scan"]["gapCodes"], {"metadata-node-missing": 1})
        self.assertEqual(report["ids"][0]["figmaRef"], "1:1")

    def test_plan_asset_vars_and_skip_classification(self) -> None:
        plan = {"nodes": {
            "1:1": {"payload": {"assets": [{"var": "icon"}],
                                  "vector": {"assetRefs": ["badge"]}}},
        }}
        self.assertEqual(figcraft_wiring.plan_asset_vars(plan), {"icon", "badge"})
        warnings, fatal = figcraft_wiring.classify_skips([
            {"asset": "icon", "reason": "status failed"},
            {"asset": "footer_note", "reason": "status failed"},
        ], plan)
        self.assertEqual(fatal, [{"asset": "icon", "reason": "status failed"}])
        self.assertEqual(warnings[0]["asset"], "footer_note")
        self.assertEqual(warnings[0]["classification"], "unreferenced")

    def test_validate_spec_root_requires_measured_geometry(self) -> None:
        spec = {"nodes": [{"figmaRef": "8575:99232",
                           "geometry": {"x": 0, "y": 0, "width": 375, "height": 778}}]}
        self.assertEqual(figcraft_wiring.validate_spec_root(spec, "8575-99232")["width"], 375)
        with self.assertRaises(ValueError):
            figcraft_wiring.validate_spec_root(
                {"nodes": [{"figmaRef": "8575:99232", "geometry": {"x": 0}}]},
                "8575:99232")

    def test_run_subcommand_exists(self) -> None:
        args = figcraft.parser().parse_args([
            "run", "--workdir", "/tmp/port", "--file-key", "KEY",
            "--node-id", "1:2", "--offset-x", "400",
        ])
        self.assertEqual(args.command, "run")
        self.assertEqual(args.offset_x, 400.0)
        self.assertEqual(args.layout_refs, "")

    def test_run_always_creates_new_frame_without_reuse(self) -> None:
        source = (SCRIPTS / "figcraft_wiring.py").read_text(encoding="utf-8")
        runner = source[source.index("def cmd_run("):]
        self.assertIn("Always build a new frame", runner)
        self.assertNotIn("reusable_root", runner)
        self.assertNotIn("transform.moveTo", runner)
        self.assertNotIn('"command": "edit.delete"', runner)
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            figcraft.parser().parse_args([
                "run", "--workdir", "/tmp/port", "--file-key", "KEY",
                "--node-id", "1:2", "--fresh-frame",
            ])

    def test_pixel_probe_helpers(self) -> None:
        self.assertEqual(pixel_probe.to_pixel(10, 20, 1024, 690, 1280), (8, 16))
        args = SimpleNamespace(threshold=120, nonwhite=253, delta=20, gray_low=170,
                               gray_high=240)
        self.assertTrue(pixel_probe.matches("dark", (40, 40, 40), args))
        self.assertTrue(pixel_probe.matches("purple", (190, 130, 240), args))
        self.assertFalse(pixel_probe.matches("gray", (190, 130, 240), args))


if __name__ == "__main__":
    unittest.main()
