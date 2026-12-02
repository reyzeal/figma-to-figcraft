#!/usr/bin/env python3
"""Regression tests for aspect-ratio repair: plan it, then apply it to the spec."""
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

import aspect_ratio_repair as repair  # noqa: E402


def record(node_id: str, role: str, status: str, figma: tuple, built: tuple,
           *, severity: str = "high", source: str = "figcraft-document",
           figcraft_id: int | None = None) -> dict:
    """One validator record, shaped like distortion-report.json."""
    width_f, height_f = figma
    width_c, height_c = built
    return {
        "nodeId": node_id,
        "figcraftId": figcraft_id,
        "name": node_id,
        "nodeType": "VECTOR",
        "role": role,
        "status": status,
        "severity": severity,
        "figma": {"width": width_f, "height": height_f,
                  "aspectRatio": width_f / height_f},
        "figcraft": {"width": width_c, "height": height_c,
                     "aspectRatio": (width_c / height_c) if height_c else None,
                     "source": source},
        "aspectRatioError": abs((width_c / height_c) - (width_f / height_f)) / (width_f / height_f),
        "scaleError": max(abs(width_c - width_f) / width_f, abs(height_c - height_f) / height_f),
        "widthError": abs(width_c - width_f) / width_f,
        "heightError": abs(height_c - height_f) / height_f,
    }


def spec_node(ref: str, width: float, height: float, **props) -> dict:
    return {"figmaRef": ref, "parentRef": None, "dfsIndex": 0, "type": "vector",
            "geometry": {"x": 0, "y": 0, "width": width, "height": height},
            "props": props}


def report_of(*records: dict) -> dict:
    return {"version": 1, "nodes": list(records), "summary": {}}


def spec_of(*nodes: dict) -> dict:
    return {"coordinateSpace": "root-relative", "nodes": list(nodes)}


class TestRepairPlanner(unittest.TestCase):
    def test_preserved_aspect_icon_is_repaired_on_both_axes(self) -> None:
        plan = repair.plan_repairs(
            report_of(record("1:3", "icon", "distorted", (24, 24), (30, 24))),
            spec_of(spec_node("1:3", 30, 24)))
        self.assertEqual(plan["status"], "repair")
        [item] = plan["repairs"]
        self.assertEqual(item["action"], "safe")
        self.assertEqual(item["repairType"], "aspect-ratio")
        self.assertEqual(item["before"], {"width": 30.0, "height": 24.0})
        self.assertEqual(item["after"], {"width": 24.0, "height": 24.0})
        self.assertEqual(item["keptAxis"], "height")
        self.assertEqual(item["confidence"], "medium",
                         "no explicit fixed axis in the spec: never claim high confidence")

    def test_text_is_diagnosed_but_never_resized(self) -> None:
        plan = repair.plan_repairs(
            report_of(record("1:4", "text", "free", (200, 16), (200, 24))),
            spec_of(spec_node("1:4", 200, 24)))
        self.assertEqual(plan["repairs"], [])
        self.assertEqual(plan["summary"]["review"], [])

    def test_container_distortion_goes_to_review_with_a_reason(self) -> None:
        plan = repair.plan_repairs(
            report_of(record("1:1", "container", "distorted", (400, 200), (400, 260))),
            spec_of(spec_node("1:1", 400, 260)))
        self.assertEqual(plan["repairs"], [])
        [item] = plan["review"]
        self.assertEqual(item["reason"], "container-follows-layout")
        self.assertEqual(plan["status"], "fail")

    def test_cropped_image_keeps_its_crop(self) -> None:
        plan = repair.plan_repairs(
            report_of(record("1:5", "image", "cropped", (200, 100), (200, 100))),
            spec_of(spec_node("1:5", 200, 100)))
        self.assertEqual(plan["repairs"], [],
                         "a cropped frame is meant to differ from the intrinsic ratio")
        [item] = plan["review"]
        self.assertEqual(item["reason"], "cropped-image-keeps-its-crop")

    def test_single_hug_axis_makes_the_repair_unsafe(self) -> None:
        plan = repair.plan_repairs(
            report_of(record("1:3", "vector", "distorted", (24, 24), (30, 24))),
            spec_of(spec_node("1:3", 30, 24, sizingH="hug", sizingV="fixed")))
        self.assertEqual(plan["repairs"], [])
        [item] = plan["review"]
        self.assertEqual(item["reason"], "hug-axis-owns-a-dimension")

    def test_already_correct_node_is_skipped_not_repaired(self) -> None:
        plan = repair.plan_repairs(
            report_of(record("1:3", "icon", "ok", (24, 24), (24, 24))),
            spec_of(spec_node("1:3", 24, 24)))
        self.assertEqual(plan["repairs"], [])
        self.assertEqual(plan["status"], "pass")

    def test_missing_spec_node_is_reported_as_unsafe(self) -> None:
        plan = repair.plan_repairs(
            report_of(record("9:9", "icon", "distorted", (24, 24), (30, 24))),
            spec_of())
        self.assertEqual(plan["repairs"], [])
        self.assertEqual(plan["review"][0]["reason"], "no-spec-node")

    def test_fixed_both_axes_falls_back_to_the_smaller_error(self) -> None:
        plan = repair.plan_repairs(
            report_of(record("1:3", "icon", "distorted", (24, 24), (24, 30))),
            spec_of(spec_node("1:3", 24, 30, sizingH="fixed", sizingV="fixed")))
        [item] = plan["repairs"]
        self.assertEqual(item["keptAxis"], "width",
                         "both axes are fixed, so the axis already matching Figma anchors")
        self.assertEqual(item["anchorReason"], "width-error-smaller")
        self.assertEqual(item["after"], {"width": 24.0, "height": 24.0})

    def test_correction_never_shrinks_the_anchor_axis_beyond_headroom(self) -> None:
        width, height = repair.corrected_size(30, 24, 2.0, "width", 0.02)
        self.assertEqual((width, height), (30, 15.0))
        width, height = repair.corrected_size(30, 24, 2.0, "height", 0.02)
        self.assertEqual((width, height), (30.6, 15.3),
                         "height anchoring must not shrink width; it grows within headroom")


class TestRepairApplication(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.workdir = Path(self.temp.name)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def write(self, name: str, data: object) -> Path:
        path = self.workdir / name
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def run_repair(self, *extra: str) -> int:
        with contextlib.redirect_stdout(io.StringIO()):
            return repair.main(["--report", str(self.workdir / "distortion-report.json"),
                                "--spec", str(self.workdir / "build-spec.json"), *extra])

    def test_dry_run_writes_plan_and_leaves_the_spec_untouched(self) -> None:
        self.write("distortion-report.json",
                   report_of(record("1:3", "icon", "distorted", (24, 24), (30, 24))))
        spec_path = self.write("build-spec.json", spec_of(spec_node("1:3", 30, 24)))
        snapshot = spec_path.read_text(encoding="utf-8")

        self.assertEqual(self.run_repair("--dry-run"), 0)

        self.assertEqual(spec_path.read_text(encoding="utf-8"), snapshot)
        plan = json.loads((self.workdir / "repair-plan.json").read_text(encoding="utf-8"))
        self.assertEqual(plan["summary"]["safe"], 1)
        journal = json.loads((self.workdir / "repair-journal.json").read_text(encoding="utf-8"))
        self.assertTrue(journal["dryRun"])
        self.assertEqual(journal["applied"], [])

    def test_apply_rewrites_geometry_and_journals_the_change(self) -> None:
        self.write("distortion-report.json",
                   report_of(record("1:3", "icon", "distorted", (24, 24), (30, 24))))
        self.write("build-spec.json", spec_of(spec_node("1:3", 30, 24)))

        self.assertEqual(self.run_repair(), 0)

        spec = json.loads((self.workdir / "build-spec.json").read_text(encoding="utf-8"))
        geometry = spec["nodes"][0]["geometry"]
        self.assertEqual((geometry["width"], geometry["height"]), (24.0, 24.0))
        journal = json.loads((self.workdir / "repair-journal.json").read_text(encoding="utf-8"))
        self.assertEqual(journal["status"], "applied")
        [entry] = journal["applied"]
        self.assertEqual(entry["before"], {"width": 30.0, "height": 24.0})
        self.assertEqual(entry["after"], {"width": 24.0, "height": 24.0})
        self.assertEqual(entry["repairType"], "aspect-ratio")
        self.assertEqual(entry["reason"], "preserve-aspect-ratio")
        self.assertIn(entry["confidence"], ("high", "medium"))

    def test_stale_report_is_not_applied(self) -> None:
        self.write("distortion-report.json",
                   report_of(record("1:3", "icon", "distorted", (24, 24), (30, 24))))
        spec_path = self.write("build-spec.json", spec_of(spec_node("1:3", 29, 24)))
        snapshot = spec_path.read_text(encoding="utf-8")

        self.assertEqual(self.run_repair(), 0)

        self.assertEqual(spec_path.read_text(encoding="utf-8"), snapshot,
                         "a spec that moved since the report must not be overwritten")
        journal = json.loads((self.workdir / "repair-journal.json").read_text(encoding="utf-8"))
        self.assertEqual(journal["status"], "nothing-applied")
        self.assertEqual(journal["applied"][0]["applyError"], "spec-changed-since-report")


if __name__ == "__main__":
    unittest.main()


class TestRepairArtifactSeparation(unittest.TestCase):
    """`prepare` regenerates build-spec.json; the repair must not be collateral."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.workdir = Path(self.temp.name)
        self.write("distortion-report.json",
                   report_of(record("1:3", "icon", "distorted", (24, 24), (30, 24))))
        self.write("build-spec.json", spec_of(spec_node("1:3", 30, 24)))

    def tearDown(self) -> None:
        self.temp.cleanup()

    def write(self, name: str, data: object) -> Path:
        path = self.workdir / name
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def test_repair_writes_a_sibling_spec_and_keeps_the_original(self) -> None:
        with contextlib.redirect_stdout(io.StringIO()):
            repair.main(["--report", str(self.workdir / "distortion-report.json"),
                         "--spec", str(self.workdir / "build-spec.json"),
                         "--spec-out", str(self.workdir / "build-spec-repaired.json")])
        original = json.loads((self.workdir / "build-spec.json").read_text(encoding="utf-8"))
        repaired = json.loads((self.workdir / "build-spec-repaired.json").read_text(encoding="utf-8"))
        self.assertEqual(original["nodes"][0]["geometry"]["width"], 30)
        self.assertEqual(repaired["nodes"][0]["geometry"]["width"], 24.0)

    def test_repair_survives_a_prepare_regenerating_the_spec(self) -> None:
        import figcraft
        import figcraft_wiring

        spec = spec_of(spec_node("1:3", 30, 24))
        self.write("build-spec.json", spec)
        with contextlib.redirect_stdout(io.StringIO()):
            repair.main(["--report", str(self.workdir / "distortion-report.json"),
                         "--spec", str(self.workdir / "build-spec.json"),
                         "--spec-out", str(self.workdir / "build-spec-repaired.json")])
        repaired_before = (self.workdir / "build-spec-repaired.json").read_text(encoding="utf-8")

        self.write("build-spec-original.json", spec)
        prepare = figcraft.parser().parse_args(["prepare", "--workdir", str(self.workdir)])
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            try:
                figcraft_wiring.cmd_prepare(prepare)
            except Exception:  # noqa: BLE001 - the dry run needs a live FigCraft document
                pass

        self.assertEqual((self.workdir / "build-spec-repaired.json").read_text(encoding="utf-8"),
                         repaired_before, "prepare must never erase a repair")
        regenerated = json.loads((self.workdir / "build-spec.json").read_text(encoding="utf-8"))
        self.assertEqual(regenerated["nodes"][0]["geometry"]["width"], 30,
                         "prepare still derives build-spec.json from the original")

    def test_build_use_repair_requires_a_repaired_spec(self) -> None:
        import figcraft
        import figcraft_wiring

        args = figcraft.parser().parse_args([
            "build", "--workdir", str(self.workdir), "--root-id", "12", "--use-repair"])
        with self.assertRaises(FileNotFoundError):
            figcraft_wiring.cmd_build(args)
