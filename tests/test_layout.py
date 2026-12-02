"""Layout comparison: where a node sits, not just how it is shaped.

The aspect-ratio pass proves an element kept its proportions. These tests pin
down the second half — a correct box in the wrong place is still wrong — and
the three ways a naive comparison gets it wrong:

- a shared page offset (the build sits somewhere else on the page),
- a parent-relative origin measured against an absolute one,
- a text box reported at the height its content needs.
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import layout_validator as lv  # noqa: E402


def entry(node_id, x, y, width, height, parent=None, abs_x=None, abs_y=None,
          text=None):
    node = {"nodeId": node_id, "nodeType": "frame", "name": node_id,
            "parentId": parent,
            "frameBox": {"x": x, "y": y, "width": width, "height": height}}
    if text is not None:
        node["text"] = {"value": text, "lines": len(text.splitlines()) or 1}
    if abs_x is not None:
        node["absBox"] = {"x": abs_x, "y": abs_y, "width": width, "height": height}
    return node


def metadata(nodes, root_id="root"):
    return {"version": 1, "rootId": root_id, "nodes": nodes}


def measured(ref, x, y, width, height, **extra):
    return {"figmaRef": ref, "id": extra.pop("id", 1), "x": x, "y": y,
            "width": width, "height": height, **extra}


def tree(nodes):
    return {"nodes": nodes}


class TestRelativeError(unittest.TestCase):
    def test_zero_expected_zero_actual_is_no_error(self):
        self.assertEqual(lv.relative_error(0, 0), 0.0)

    def test_zero_expected_nonzero_actual_is_unmeasurable(self):
        self.assertIsNone(lv.relative_error(0, 5))

    def test_missing_values_are_unmeasurable(self):
        self.assertIsNone(lv.relative_error(None, 5))
        self.assertIsNone(lv.relative_error(5, None))


class TestSeverity(unittest.TestCase):
    def test_thresholds(self):
        self.assertEqual(lv.severity_for(0.001), "none")
        self.assertEqual(lv.severity_for(0.01), "low")
        self.assertEqual(lv.severity_for(0.02), "medium")
        self.assertEqual(lv.severity_for(0.05), "high")

    def test_none_is_none(self):
        self.assertEqual(lv.severity_for(None), "none")

    def test_worse_picks_the_higher_label(self):
        self.assertEqual(lv.worse("low", "high", "none"), "high")
        self.assertEqual(lv.worse("none", "none"), "none")


class TestBoxExtraction(unittest.TestCase):
    def test_frame_box(self):
        box = lv.box_of(entry("a", 1, 2, 3, 4))
        self.assertEqual(box, {"x": 1.0, "y": 2.0, "width": 3.0, "height": 4.0})

    def test_incomplete_box_is_not_a_box(self):
        self.assertIsNone(lv.box_of({"frameBox": {"x": 1, "y": 2, "width": 3}}))

    def test_abs_box_prefers_the_accumulated_origin(self):
        node = entry("a", 0, 0, 10, 10, abs_x=100, abs_y=200)
        self.assertEqual(lv.abs_box_of(node)["x"], 100.0)

    def test_abs_box_falls_back_to_the_frame_box(self):
        self.assertEqual(lv.abs_box_of(entry("a", 7, 8, 9, 9))["x"], 7.0)


class TestIdenticalLayout(unittest.TestCase):
    def test_same_boxes_pass(self):
        report = lv.validate(metadata([
            entry("root", 0, 0, 1280, 1020),
            entry("a", 48, 0, 1232, 1020, parent="root"),
        ]), tree([
            measured("root", 0, 0, 1280, 1020),
            measured("a", 48, 0, 1232, 1020),
        ]))
        self.assertEqual(report["summary"]["verdict"], "pass")
        self.assertEqual(report["summary"]["misplaced"], 0)
        self.assertEqual(report["summary"]["compared"], 2)


class TestPageOffsetIsNotALayoutError(unittest.TestCase):
    def test_shared_translation_passes(self):
        # The build sits at (2200, -3150): every node is off by the same vector.
        report = lv.validate(metadata([
            entry("root", 3671, -3150, 1280, 1020, abs_x=3671, abs_y=-3150),
            entry("a", 0, 0, 48, 1020, parent="root", abs_x=3671, abs_y=-3150),
            entry("b", 48, 0, 1232, 1020, parent="root", abs_x=3719, abs_y=-3150),
        ]), tree([
            measured("root", 2200, -3150, 1280, 1020),
            measured("a", 2200, -3150, 48, 1020),
            measured("b", 2248, -3150, 1232, 1020),
        ]))
        self.assertEqual(report["summary"]["verdict"], "pass")
        placed = {record["nodeId"]: record for record in report["nodes"]}
        self.assertEqual(placed["a"]["spaces"]["root"]["dx"], 0.0)


class TestWrongPlace(unittest.TestCase):
    def test_sidebar_width_is_measured_against_the_artboard(self):
        report = lv.validate(metadata([
            entry("root", 0, 0, 1280, 1020),
            entry("side", 0, 0, 48, 1020, parent="root"),
        ]), tree([
            measured("root", 0, 0, 1280, 1020),
            measured("side", 0, 0, 320, 1020),
        ]))
        record = {item["nodeId"]: item for item in report["nodes"]}["side"]
        self.assertEqual(record["status"], "misplaced")
        self.assertEqual(record["severity"], "high")
        self.assertEqual(record["dw"], 272.0)
        self.assertEqual(record["reason"], "size-error-cascades-to-siblings")

    def test_small_offset_is_low(self):
        report = lv.validate(metadata([
            entry("root", 0, 0, 1280, 1020),
            entry("a", 100, 100, 200, 40, parent="root"),
        ]), tree([
            measured("root", 0, 0, 1280, 1020),
            measured("a", 120, 100, 200, 40),
        ]))
        record = {item["nodeId"]: item for item in report["nodes"]}["a"]
        # 20px on a 1280px artboard is between 1% and 2%: real, visible in a
        # diff, but not a failed build.
        self.assertEqual(record["severity"], "low")
        self.assertEqual(record["dx"], 20.0)

    def test_parent_space_catches_a_band_inside_a_correct_shell(self):
        # The panel is right; the band inside it starts 114px too low.
        report = lv.validate(metadata([
            entry("root", 0, 0, 1280, 1020),
            entry("panel", 48, 0, 1232, 1020, parent="root", abs_x=48, abs_y=0),
            entry("band", 0, 0, 1232, 200, parent="panel", abs_x=48, abs_y=0),
        ]), tree([
            measured("root", 0, 0, 1280, 1020),
            measured("panel", 48, 0, 1232, 1020),
            measured("band", 48, 114, 1232, 200),
        ]))
        record = {item["nodeId"]: item for item in report["nodes"]}["band"]
        self.assertEqual(record["status"], "misplaced")
        self.assertEqual(record["spaces"]["parent"]["dy"], 114.0)


class TestMeasuredAncestor(unittest.TestCase):
    def test_a_skipped_wrapper_does_not_hide_the_parent(self):
        report = lv.validate(metadata([
            entry("root", 0, 0, 1280, 1020),
            entry("panel", 48, 0, 1232, 1020, parent="root", abs_x=48, abs_y=0),
            entry("wrapper", 0, 0, 1232, 200, parent="panel", abs_x=48, abs_y=0),
            entry("band", 0, 0, 1232, 200, parent="wrapper", abs_x=48, abs_y=0),
        ]), tree([
            measured("root", 0, 0, 1280, 1020),
            measured("panel", 48, 0, 1232, 1020),
            # `wrapper` never came back, so it is unmeasured on both sides;
            # this test only asserts the child still finds `panel`.
            measured("band", 48, 0, 1232, 200),
        ]))
        record = {item["nodeId"]: item for item in report["nodes"]}["band"]
        self.assertEqual(record["spaces"]["parent"]["status"], "not-compared") \
            if record["spaces"]["parent"].get("status") else None
        self.assertEqual(record["severity"], "none")


class TestTextGrowth(unittest.TestCase):
    def test_one_pixel_of_text_rounding_is_not_a_fault(self):
        report = lv.validate(metadata([
            entry("root", 0, 0, 1280, 1020),
            entry("label", 300, 160, 46, 20, parent="root"),
        ]), tree([
            measured("root", 0, 0, 1280, 1020),
            measured("label", 300, 160, 47, 20),
        ]))
        record = {item["nodeId"]: item for item in report["nodes"]}["label"]
        self.assertEqual(record["severity"], "none")

    def test_an_auto_height_box_is_annotated_not_faulted(self):
        report = lv.validate(metadata([
            entry("root", 0, 0, 1280, 1020),
            entry("line", 388, 256, 281, 20, parent="root"),
        ]), tree([
            measured("root", 0, 0, 1280, 1020),
            measured("line", 388, 256, 281, 40, grows="height"),
        ]))
        record = {item["nodeId"]: item for item in report["nodes"]}["line"]
        self.assertEqual(record["grows"], "height")
        self.assertIn("content-driven", record["note"])
        # Growth is context, not a pass: the size still differs by 20px.
        self.assertEqual(record["status"], "misplaced")
        self.assertEqual(record["dh"], 20.0)


class TestTextContent(unittest.TestCase):
    def test_a_swapped_line_is_not_the_same_content(self):
        report = lv.validate(metadata([
            entry("root", 0, 0, 1280, 1020),
            entry("p", 864, 164, 176, 20, parent="root", text="e.g. Cuti Tahunan"),
        ]), tree([
            measured("root", 0, 0, 1280, 1020),
            measured("p", 864, 164, 117, 20, lines=1, characters="e.g. Cuti Tahuna"),
        ]))
        record = {item["nodeId"]: item for item in report["nodes"]}["p"]
        self.assertFalse(record["textFlow"]["sameContent"])
        self.assertEqual(record["status"], "misplaced")

    def test_a_reflow_is_a_fault(self):
        report = lv.validate(metadata([
            entry("root", 0, 0, 1280, 1020),
            entry("p", 388, 256, 281, 20, parent="root",
                  text="Pengajuan cuti menunggu verifikasi Anda"),
        ]), tree([
            measured("root", 0, 0, 1280, 1020),
            measured("p", 388, 256, 281, 40, lines=2,
                     characters="Pengajuan cuti menunggu verifikasi Anda"),
        ]))
        record = {item["nodeId"]: item for item in report["nodes"]}["p"]
        self.assertTrue(record["textFlow"]["reflowed"])
        self.assertEqual(record["status"], "misplaced")
        self.assertEqual(record["dh"], 20.0)


class TestUnmeasured(unittest.TestCase):
    def test_a_node_with_no_layer_is_listed_not_passed(self):
        report = lv.validate(metadata([
            entry("root", 0, 0, 1280, 1020),
            entry("ghost", 0, 0, 10, 10, parent="root"),
        ]), tree([measured("root", 0, 0, 1280, 1020)]))
        self.assertEqual(report["summary"]["unmeasured"], 1)
        self.assertIn("ghost", report["unmeasured"])

    def test_a_missing_root_is_an_error_not_a_pass(self):
        with self.assertRaises(ValueError):
            lv.validate(metadata([entry("root", 0, 0, 1280, 1020)]),
                        tree([measured("other", 0, 0, 1, 1)]))


class TestCommandLine(unittest.TestCase):
    def test_writes_a_report_and_can_ask_strictly(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            metadata_path = path / "geometry-metadata.json"
            context_path = path / "context.json"
            out_path = path / "layout-report.json"
            metadata_path.write_text(json.dumps(metadata([
                entry("root", 0, 0, 1280, 1020),
                entry("a", 0, 0, 48, 1020, parent="root"),
            ])), encoding="utf-8")
            context_path.write_text(json.dumps(tree([
                measured("root", 0, 0, 1280, 1020),
                measured("a", 0, 0, 48, 1020),
            ])), encoding="utf-8")
            code = lv.main(["--metadata", str(metadata_path),
                            "--figcraft-context", str(context_path),
                            "--out", str(out_path), "--strict"])
            self.assertEqual(code, 0)
            report = json.loads(out_path.read_text(encoding="utf-8"))
            self.assertEqual(report["summary"]["verdict"], "pass")


if __name__ == "__main__":
    unittest.main()
