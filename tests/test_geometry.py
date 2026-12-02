#!/usr/bin/env python3
"""Regression tests for the geometry IR and the aspect-ratio validator."""
from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

import aspect_ratio_validator as validator  # noqa: E402
import dfs_scan  # noqa: E402
import geometry_analyzer as analyzer  # noqa: E402

METADATA = """Currently selected nodes:
- 1:1: Card
  <frame id="1:1" name="Card" x="0" y="0" width="400" height="200">
    <frame id="1:2" name="Icon Box" x="16" y="16" width="24" height="24">
      <vector id="1:3" name="Chevron Icon" x="16" y="16" width="24" height="24" />
    </frame>
    <text id="1:4" name="Title" x="48" y="20" width="200" height="16">Title</text>
    <frame id="1:5" name="Hero" x="16" y="60" width="200" height="100">
      <vector id="1:6" name="Photo" x="16" y="60" width="200" height="100" />
    </frame>
    <rectangle id="1:7" name="Divider" x="16" y="170" width="368" height="1" />
  </frame>

IMPORTANT: This tree is partial.
"""

CONTEXT = """const imgChevronIcon = "https://example.com/chevron.svg";
const imgPhoto = "https://example.com/photo.png";

function Icon() {
  return <img src={imgChevronIcon} className="size-[24px]" />;
}

export default function Card() {
  return (
    <div data-node-id="1:1" className="flex flex-col w-[400px] h-[200px]">
      <div data-node-id="1:2" className="size-[24px]">
        <Icon />
      </div>
      <p data-node-id="1:4">Title</p>
      <div data-node-id="1:5" className="w-[200px] h-[100px]">
        <img src={imgPhoto} className="w-[200px] h-[100px]" />
      </div>
      <div data-node-id="1:7" className="w-[368px] h-[1px]" />
    </div>
  );
}
"""

def _spec_map(spec: dict | None) -> dict:
    """build-spec.json holds a node list; the validator indexes it by figmaRef."""
    if not spec:
        return {}
    return {node["figmaRef"]: node for node in spec.get("nodes") or []}


SQUARE_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">
  <path d="M4 4 H20 V20 H4 Z" fill="none" stroke="currentColor" stroke-width="2"/>
</svg>
"""


class GeometryFixture(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.workdir = Path(self.temp.name)
        (self.workdir / "raw").mkdir()
        (self.workdir / "raw" / "metadata.txt").write_text(METADATA, encoding="utf-8")
        (self.workdir / "raw" / "design-context.txt").write_text(CONTEXT, encoding="utf-8")
        (self.workdir / "assets").mkdir()
        (self.workdir / "assets" / "chevron.svg").write_text(SQUARE_SVG, encoding="utf-8")
        asset_map = {
            "assets": {
                "imgChevronIcon": {"url": "https://example.com/chevron.svg",
                                   "path": "assets/chevron.svg"},
                "imgPhoto": {"url": "https://example.com/photo.png",
                             "path": "assets/photo.png", "status": "failed"},
            }
        }
        (self.workdir / "asset-map.json").write_text(json.dumps(asset_map), encoding="utf-8")
        dfs_scan.main(["--workdir", str(self.workdir), "--node-id", "1:1",
                       "--out", str(self.workdir / "dfs-scan.json")])
        self.scan = json.loads((self.workdir / "dfs-scan.json").read_text(encoding="utf-8"))
        self.metadata = analyzer.analyze(self.scan, {}, self.workdir / "assets")
        self.by_id = {entry["nodeId"]: entry for entry in self.metadata["nodes"]}

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_aspect_ratio_is_numeric_and_exact(self) -> None:
        icon = self.by_id["1:3"]
        self.assertEqual(icon["frameBox"]["width"], 24.0)
        self.assertEqual(icon["frameBox"]["height"], 24.0)
        self.assertEqual(icon["frameBox"]["aspectRatio"], 1.0)
        self.assertIsInstance(icon["frameBox"]["aspectRatio"], float)
        hero = self.by_id["1:5"]["frameBox"]["aspectRatio"]
        self.assertAlmostEqual(hero, 2.0)
        card = self.by_id["1:1"]["frameBox"]["aspectRatio"]
        self.assertAlmostEqual(card, 2.0)

    def test_zero_side_gives_null_ratio_not_zero(self) -> None:
        self.assertIsNone(analyzer.ratio(0, 10))
        self.assertIsNone(analyzer.ratio(10, None))
        self.assertIsNone(analyzer.ratio(None, None))

    def test_ir_keeps_parent_layout_visibility_and_assets(self) -> None:
        child = self.by_id["1:3"]
        self.assertEqual(child["parentId"], "1:2")
        self.assertTrue(child["isVisible"])
        self.assertTrue(self.by_id["1:2"]["container"])
        self.assertTrue(self.by_id["1:1"]["container"])
        self.assertIsNone(child["constraints"],
                          "metadata has no constraints: report null, never invent NONE")

    def test_asset_ownership_follows_the_sized_wrapper(self) -> None:
        # Rule 7: only asset leaves merge; the wrapper with its own size hosts it.
        host = self.icon_host()
        self.assertEqual(host["parentId"], "1:2")
        self.assertTrue(host["isAsset"])
        self.assertEqual(host["assets"][0]["kind"], "svg")
        self.assertTrue(host["assets"][0]["local"])
        self.assertEqual(self.by_id["1:3"]["assets"], [],
                         "the metadata vector carries no asset of its own")
        self.assertEqual(self.metadata["summary"]["assets"], 2)

    def test_intrinsic_bounds_differ_from_the_frame_box(self) -> None:
        host = self.icon_host()
        intrinsic = host["intrinsicBox"]
        self.assertIsNotNone(intrinsic)
        self.assertIn("aspectRatio", intrinsic)
        self.assertNotEqual(id(intrinsic), id(host["frameBox"]))
        self.assertEqual(intrinsic["source"], "svg-painted-bounds")
        # Square icon, but the paint is inset by the 2px stroke on a 24 viewBox.
        self.assertAlmostEqual(intrinsic["width"], 18.0)
        self.assertAlmostEqual(host["frameBox"]["width"], 24.0)

    def test_missing_asset_file_is_not_measured(self) -> None:
        photo = self.photo_host()
        self.assertEqual(photo["assets"][0]["kind"], "unknown")
        self.assertIsNone(photo["assets"][0]["intrinsicBox"])
        self.assertNotIn("intrinsicBox", photo)
        self.assertIsNone(photo["assets"][0]["local"])

    def icon_host(self) -> dict:
        return next(entry for entry in self.metadata["nodes"]
                    if entry["isAsset"] and entry["assets"][0]["ref"] == "imgChevronIcon")

    def photo_host(self) -> dict:
        return next(entry for entry in self.metadata["nodes"]
                    if entry["isAsset"] and entry["assets"][0]["ref"] == "imgPhoto")


class TestAspectRatioValidator(GeometryFixture):
    def report(self, sizes: dict, build_spec: dict | None = None) -> dict:
        context = {"nodes": [{"figmaRef": ref, "geometry": {"width": size[0], "height": size[1]}}
                             for ref, size in sizes.items()]}
        return validator.validate(self.metadata, validator.flatten_tree(context), {},
                                  _spec_map(build_spec))

    def record(self, report: dict, node_id: str) -> dict:
        return next(item for item in report["nodes"] if item["nodeId"] == node_id)

    def test_distorted_icon_is_distortion_not_failure_of_other_roles(self) -> None:
        report = self.report({"1:3": (30, 24), "1:2": (24, 24), "1:1": (400, 200),
                              "1:4": (300, 40)})
        icon = self.record(report, "1:3")
        self.assertEqual(icon["status"], "distorted")
        self.assertAlmostEqual(icon["aspectRatioError"], 0.25)
        self.assertEqual(icon["severity"], "high")
        self.assertEqual(self.record(report, "1:4")["status"], "free",
                         "text is never judged by the frame ratio")
        self.assertEqual(self.record(report, "1:1")["status"], "free",
                         "a frame follows layout, not the ratio")
        self.assertEqual(report["summary"]["verdict"], "fail")

    def test_uniform_scale_is_not_distortion(self) -> None:
        report = self.report({"1:3": (48, 48)})
        icon = self.record(report, "1:3")
        self.assertEqual(icon["status"], "scaled")
        self.assertAlmostEqual(icon["aspectRatioError"], 0.0)
        self.assertAlmostEqual(icon["scaleError"], 1.0)
        self.assertEqual(report["summary"]["verdict"], "pass")

    def test_container_ratio_is_never_forced_onto_children(self) -> None:
        # The card is 2:1. Its child text box is 4:1 and the divider is 368:1.
        report = self.report({"1:1": (400, 200), "1:4": (200, 16), "1:7": (368, 1)})
        for node_id in ("1:4", "1:7"):
            record = self.record(report, node_id)
            self.assertFalse(record["preserveAspect"])
            self.assertEqual(record["status"], "free")

    def test_image_crop_from_explicit_fill_media_is_reported_separately(self) -> None:
        entry = json.loads(json.dumps(self.by_id["1:5"]))
        entry["fillMedia"] = {"fills": [{"type": "image", "fit": "FILL"}],
                              "imageFit": "FILL"}
        metadata = {"version": 1, "nodes": [entry]}
        report = validator.validate(metadata, {"1:5": {"geometry": {"width": 200, "height": 100}}},
                                    {}, {})
        record = report["nodes"][0]
        self.assertEqual(record["status"], "cropped")
        self.assertEqual(record["reason"], "image-fit:FILL")

    def test_image_ratio_inferred_from_fills_is_flagged(self) -> None:
        entry = json.loads(json.dumps(self.by_id["1:6"]))
        entry["intrinsicBox"] = {"width": 100.0, "height": 100.0, "aspectRatio": 1.0,
                                 "source": "intrinsic-pixels"}
        entry["fillMedia"] = {"fills": [{"type": "image", "fit": None}], "imageFit": None}
        metadata = {"version": 1, "nodes": [entry]}
        report = validator.validate(metadata, {"1:6": {"geometry": {"width": 200, "height": 100}}},
                                    {}, {})
        record = report["nodes"][0]
        self.assertEqual(record["status"], "cropped")
        self.assertIn("warnings", record)
        self.assertIn("crop-assumed-without-node-api-evidence", record["warnings"][0])

    def test_merged_asset_leaf_is_compared_at_its_host(self) -> None:
        entry = json.loads(json.dumps(self.by_id["1:3"]))
        entry["mergedIntoParent"] = True
        metadata = {"version": 1, "nodes": [entry]}
        report = validator.validate(metadata, {"1:3": {"geometry": {"width": 30, "height": 24}}},
                                    {}, {})
        self.assertEqual(report["nodes"][0]["status"], "asset-host")

    def test_build_spec_size_is_used_only_when_the_document_is_absent(self) -> None:
        spec = {"nodes": [{"figmaRef": "1:3", "type": "vector",
                           "geometry": {"x": 16, "y": 16, "width": 30, "height": 24}}]}
        report = self.report({}, spec)
        icon = self.record(report, "1:3")
        self.assertEqual(icon["figcraft"]["source"], "build-spec")
        self.assertEqual(icon["status"], "distorted")
        spec_path = self.workdir / "build-spec.json"
        spec_path.write_text(json.dumps(spec), encoding="utf-8")
        out = self.workdir / "distortion-report.json"
        code = validator.main(["--metadata", str(self.metadata_path()),
                               "--build-spec", str(spec_path), "--out", str(out)])
        self.assertEqual(code, 0)
        written = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(written["warnings"][0].split(":")[0], "no-figcraft-context")

    def metadata_path(self) -> Path:
        out = self.workdir / "geometry-metadata.json"
        out.write_text(json.dumps(self.metadata), encoding="utf-8")
        return out

    def test_unmapped_node_is_not_compared_rather_than_passing(self) -> None:
        report = self.report({"1:1": (400, 200)})
        icon = self.record(report, "1:3")
        self.assertEqual(icon["status"], "not-compared")
        self.assertEqual(icon["reason"], "unmapped")
        self.assertIsNone(icon["aspectRatioError"])

    def test_relative_error_guard_branches(self) -> None:
        self.assertIsNone(validator.relative_error(0, 1))
        self.assertIsNone(validator.relative_error(None, 1))
        self.assertAlmostEqual(validator.relative_error(1.0, 1.25), 0.25)


class TestGeometryAnalyzerCli(GeometryFixture):
    def test_cli_writes_metadata_and_summary(self) -> None:
        out = self.workdir / "geometry-metadata.json"
        code = analyzer.main(["--scan", str(self.workdir / "dfs-scan.json"),
                              "--assets", str(self.workdir / "assets"),
                              "--out", str(out)])
        self.assertEqual(code, 0)
        data = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(data["version"], 1)
        self.assertIn("order", data)
        self.assertEqual(len(data["nodes"]), len(self.scan["nodes"]))
        self.assertGreaterEqual(data["summary"]["withIntrinsicBox"], 1)

    def test_wiring_geometry_command_reports_without_a_document(self) -> None:
        import figcraft
        import figcraft_wiring

        args = figcraft.parser().parse_args([
            "geometry", "--workdir", str(self.workdir), "--no-document"])
        self.assertEqual(figcraft_wiring.cmd_geometry(args), 0)
        result = json.loads((self.workdir / "geometry-validation.json").read_text(encoding="utf-8"))
        self.assertEqual(result["status"], "pass")
        self.assertTrue(any(note.startswith("no-figcraft-context") for note in result["notes"]))
        self.assertEqual(result["summary"]["compared"], 0,
                         "a spec-only run compares nothing and must not claim a pass")
        report = json.loads((self.workdir / "distortion-report.json").read_text(encoding="utf-8"))
        self.assertEqual(len(report["nodes"]), len(self.metadata["nodes"]))

    def test_wiring_geometry_command_fails_on_a_distorted_icon(self) -> None:
        import figcraft
        import figcraft_wiring

        tree = {"nodes": [{"figmaRef": "1:1", "width": 400, "height": 200,
                           "children": [{"figmaRef": "1:3", "width": 30, "height": 24}]}]}
        (self.workdir / "figcraft-context.json").write_text(json.dumps(tree), encoding="utf-8")
        args = figcraft.parser().parse_args([
            "geometry", "--workdir", str(self.workdir), "--strict"])
        self.assertEqual(figcraft_wiring.cmd_geometry(args), 1)
        report = json.loads((self.workdir / "distortion-report.json").read_text(encoding="utf-8"))
        icon = next(record for record in report["nodes"] if record["nodeId"] == "1:3")
        self.assertEqual(icon["status"], "distorted")
        self.assertAlmostEqual(icon["aspectRatioError"], 0.25)
        self.assertEqual(icon["severity"], "high")

    def test_wiring_geometry_repair_rewrites_the_spec_not_the_document(self) -> None:
        import figcraft
        import figcraft_wiring

        tree = {"nodes": [{"figmaRef": "1:1", "width": 400, "height": 200,
                           "children": [{"figmaRef": "1:3", "width": 30, "height": 24}]}]}
        (self.workdir / "figcraft-context.json").write_text(json.dumps(tree), encoding="utf-8")
        spec = {"coordinateSpace": "root-relative", "nodes": [
            {"figmaRef": "1:1", "type": "frame", "geometry": {
                "x": 0, "y": 0, "width": 400, "height": 200}},
            {"figmaRef": "1:3", "parentRef": "1:1", "type": "vector", "geometry": {
                "x": 24, "y": 16, "width": 30, "height": 24}},
        ]}
        spec_path = self.workdir / "build-spec.json"
        spec_path.write_text(json.dumps(spec), encoding="utf-8")

        dry = figcraft.parser().parse_args([
            "geometry", "--workdir", str(self.workdir), "--repair-dry-run"])
        self.assertEqual(figcraft_wiring.cmd_geometry(dry), 0)
        self.assertEqual(json.loads(spec_path.read_text(encoding="utf-8")), spec,
                         "--repair-dry-run must not touch the spec")
        plan = json.loads((self.workdir / "repair-plan.json").read_text(encoding="utf-8"))
        self.assertEqual(plan["summary"]["safe"], 1)
        self.assertEqual(plan["summary"]["unsafe"], 0)

        applied = figcraft.parser().parse_args([
            "geometry", "--workdir", str(self.workdir), "--repair"])
        self.assertEqual(figcraft_wiring.cmd_geometry(applied), 0)
        journal = json.loads((self.workdir / "repair-journal.json").read_text(encoding="utf-8"))
        self.assertEqual(journal["status"], "applied")
        repaired_path = self.workdir / "build-spec-repaired.json"
        self.assertEqual(journal["spec"], str(repaired_path),
                         "the repaired spec is a separate file, not the one prepare regenerates")
        self.assertEqual(json.loads(spec_path.read_text(encoding="utf-8")), spec,
                         "the pre-repair spec stays as it was")
        repaired = json.loads(repaired_path.read_text(encoding="utf-8"))
        repaired_icon = next(node for node in repaired["nodes"] if node["figmaRef"] == "1:3")
        self.assertEqual((repaired_icon["geometry"]["width"],
                          repaired_icon["geometry"]["height"]), (24.0, 24.0))
        repaired_card = next(node for node in repaired["nodes"] if node["figmaRef"] == "1:1")
        self.assertEqual(repaired_card["geometry"],
                         {"x": 0, "y": 0, "width": 400, "height": 200},
                         "a container is never repaired")


if __name__ == "__main__":
    unittest.main()


class TestCropUsesTheViewBoxNotTheInk(unittest.TestCase):
    """A glyph that does not fill its slot is not a cropped image."""

    def entry(self, **asset) -> dict:
        base = {"nodeId": "1:1", "name": "img", "primitive": "vector", "isAsset": True,
                "geometryState": "measured", "frameBox": {"x": 0, "y": 0, "width": 16,
                                                          "height": 16, "aspectRatio": 1.0},
                "intrinsicBox": {"x": 0, "y": 0, "width": 12, "height": 14.67,
                                 "aspectRatio": 12 / 14.67, "source": "svg-painted-bounds"},
                "fillMedia": {"fills": [{"type": "image"}]},
                "assets": [dict(asset)]}
        return base

    def test_square_slot_with_narrow_glyph_is_not_cropped(self) -> None:
        record = validator.compare_node(
            self.entry(ref="icon", viewBoxAspectRatio=1.0), (16.0, 16.0), "build-spec")
        self.assertEqual(record["status"], "ok")

    def test_a_slot_that_really_differs_is_still_flagged(self) -> None:
        record = validator.compare_node(
            self.entry(ref="photo", viewBoxAspectRatio=2.0), (16.0, 16.0), "build-spec")
        self.assertEqual(record["status"], "cropped")
        self.assertEqual(record["reason"], "frame-ratio-differs-from-viewBox")

    def test_explicit_fill_scale_mode_wins_over_the_viewbox(self) -> None:
        entry = self.entry(ref="photo", viewBoxAspectRatio=1.0)
        entry["fillMedia"] = {"fills": [{"type": "image"}], "imageFit": "FILL"}
        record = validator.compare_node(entry, (16.0, 16.0), "build-spec")
        self.assertEqual(record["status"], "cropped")
        self.assertEqual(record["reason"], "image-fit:FILL")

    def test_distortion_is_still_reported_when_the_build_changed_shape(self) -> None:
        record = validator.compare_node(
            self.entry(ref="icon", viewBoxAspectRatio=1.0), (30.0, 24.0), "figcraft-document")
        self.assertEqual(record["status"], "distorted")
        self.assertAlmostEqual(record["aspectRatioError"], 0.25)


class TestUnmappedDocumentIsFatal(unittest.TestCase):
    """A requested document with no ref mapping must fail, not pass by accident."""

    def setUp(self) -> None:
        import figcraft
        import figcraft_wiring
        self.figcraft = figcraft
        self.wiring = figcraft_wiring
        self.temp = tempfile.TemporaryDirectory()
        self.workdir = Path(self.temp.name)
        scan = {"traversal": {"root": "1:1"}, "nodes": [
            {"id": "1:1", "figmaType": "VECTOR", "name": "icon", "primitive": "vector",
             "parentId": None, "depth": 0, "dfsIndex": 0, "hidden": False,
             "position": {"x": 0, "y": 0, "width": 16, "height": 16}}]}
        (self.workdir / "dfs-scan.json").write_text(json.dumps(scan), encoding="utf-8")
        spec = {"coordinateSpace": "root-relative", "nodes": [
            {"figmaRef": "1:1", "parentRef": None, "dfsIndex": 0, "type": "vector",
             "geometry": {"x": 0, "y": 0, "width": 16, "height": 16}, "properties": {}}]}
        (self.workdir / "build-spec.json").write_text(json.dumps(spec), encoding="utf-8")
        context = {"nodes": [{"id": 900, "name": "icon", "type": "VECTOR",
                              "width": 16, "height": 16, "children": []}]}
        (self.workdir / "figcraft-context.json").write_text(json.dumps(context),
                                                            encoding="utf-8")

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_document_without_refs_fails_instead_of_passing(self) -> None:
        args = self.figcraft.parser().parse_args([
            "geometry", "--workdir", str(self.workdir), "--root-id", "900"])
        with contextlib.redirect_stdout(io.StringIO()):
            code = self.wiring.cmd_geometry(args)
        self.assertEqual(code, 1, "an unmapped document must not report a pass")
        result = json.loads((self.workdir / "geometry-validation.json").read_text())
        self.assertEqual(result["status"], "fail")
        self.assertEqual(result["error"], "no-layer-mapped-to-a-figma-ref")

    def test_spec_only_runs_but_says_the_evidence_is_the_spec(self) -> None:
        args = self.figcraft.parser().parse_args([
            "geometry", "--workdir", str(self.workdir), "--no-document"])
        with contextlib.redirect_stdout(io.StringIO()):
            self.wiring.cmd_geometry(args)
        result = json.loads((self.workdir / "geometry-validation.json").read_text())
        self.assertEqual(result["evidence"]["source"], "build-spec")
        self.assertFalse(result["evidence"]["requestedDocument"])
        self.assertEqual(result["evidence"]["layersMappedToFigma"], 0)

    def test_a_mapped_document_reports_the_document_as_its_source(self) -> None:
        context = {"nodes": [{"id": 900, "name": "icon", "type": "VECTOR",
                              "width": 16, "height": 16, "figmaRef": "1:1",
                              "children": []}]}
        (self.workdir / "figcraft-context.json").write_text(json.dumps(context),
                                                            encoding="utf-8")
        args = self.figcraft.parser().parse_args([
            "geometry", "--workdir", str(self.workdir), "--root-id", "900"])
        with contextlib.redirect_stdout(io.StringIO()):
            self.wiring.cmd_geometry(args)
        result = json.loads((self.workdir / "geometry-validation.json").read_text())
        self.assertEqual(result["evidence"]["layersMappedToFigma"], 1)
        self.assertEqual(result["evidence"]["source"], "figcraft-document")


class TestFixtureMapping(unittest.TestCase):
    """An existing document has no codeLinks, so `--fixture` supplies the map."""

    def test_build_direct_result_is_accepted_as_a_fixture(self) -> None:
        import figcraft_wiring
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "build-direct-result.json"
            path.write_text(json.dumps({"ids": {"1:2": 14030, "1:3": "14031"}}),
                            encoding="utf-8")
            mapping = figcraft_wiring.load_fixture(path)
        self.assertEqual(mapping, {"1:2": 14030, "1:3": 14031})

    def test_a_flat_mapping_is_accepted_too(self) -> None:
        import figcraft_wiring
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "fixture.json"
            path.write_text(json.dumps({"1:2": 7}), encoding="utf-8")
            mapping = figcraft_wiring.load_fixture(path)
        self.assertEqual(mapping, {"1:2": 7})

    def test_an_id_that_is_not_a_number_is_refused(self) -> None:
        import figcraft_wiring
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "fixture.json"
            path.write_text(json.dumps({"1:2": "not-an-id"}), encoding="utf-8")
            with self.assertRaises(ValueError):
                figcraft_wiring.load_fixture(path)

    def test_no_fixture_means_no_mapping(self) -> None:
        import figcraft_wiring
        self.assertEqual(figcraft_wiring.load_fixture(None), {})
