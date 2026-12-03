#!/usr/bin/env python3
"""An all-absolute port keeps its layout, its boxes and its asset origins.

This pins the three faults that broke a 214-node port whose every frame was
placed absolutely, none of them laid out:

- the plan stripped `layout` from every node whose parent was not *flexible*,
  which is every node when nothing is in a flow, root included;
- the build then dropped `sizingH`/`sizingV` for the same nodes;
- the asset origin was computed by subtracting the root twice, so a bell icon
  was imported thousands of pixels from its badge.
"""
from __future__ import annotations

import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

import build_direct  # noqa: E402
import dfs_to_plan  # noqa: E402
import figcraft_wiring  # noqa: E402


def scan_node(ref, parent, depth, rel, size, *, flex=False, gaps=None, abs_pos=None,
              offset=None):
    """One scan entry: `rel` is parent-local, `abs_pos` the device corner.

    `offset` is the parent-local offset a context-only node is measured with;
    without it the node has none, which is the ordinary case.
    """
    position = {
        "relX": {"value": rel[0]}, "relY": {"value": rel[1]},
        "width": {"value": size[0]}, "height": {"value": size[1]},
        "absX": {"value": (abs_pos or rel)[0]}, "absY": {"value": (abs_pos or rel)[1]},
    }
    if offset is not None:
        position["offsetX"], position["offsetY"] = {"value": offset[0]}, {"value": offset[1]}
    node = {"id": ref, "parentId": parent, "depth": depth, "primitive": "frame",
            "name": ref, "figmaType": "FRAME", "position": position,
            "text": {}, "assets": [], "gaps": list(gaps or []), "childIds": []}
    if flex:
        node["layout"] = {"display": {"value": "flex"},
                          "direction": {"value": "vertical"}}
    return node


# Page sits at 1000,500 on the Figma canvas. Sidebar is placed inside it, and
# the badge is a context-only node: Figma exposes no box for it, so the scan
# derives it from its parent's device corner plus its own offset, landing at
# 1008,516. The position has to come from the scan's own rule, not from the
# parent's corner: a scan that copied 1000,500 down would make every child of a
# measured parent share its parent's place, which is the bug this guards.
SCAN = {
    "version": 1,
    "traversal": {"algorithm": "preorder DFS", "root": "1:1", "nodes": 3,
                  "maxDepth": 2},
    "nodes": [
        scan_node("1:1", None, 0, (0, 0), (1280, 900), flex=True, abs_pos=(1000, 500)),
        scan_node("1:2", "1:1", 1, (0, 0), (48, 900), flex=True, abs_pos=(1000, 500)),
        scan_node("1:3", "1:2", 2, (8, 16), (32, 32), gaps=["metadata-node-missing"],
                  abs_pos=(1008, 516), offset=(8, 16)),
    ],
}


def plan_from(scan, layout_prefixes=None):
    """Run the real planner over a scan dict and return its build spec."""
    with tempfile.TemporaryDirectory() as workdir:
        scan_path = Path(workdir) / "dfs-scan.json"
        scan_path.write_text(json.dumps(scan), encoding="utf-8")
        spec_path = Path(workdir) / "build-spec.json"
        argv = ["--scan", str(scan_path), "--out", str(Path(workdir) / "plan.json"),
                "--build-spec", str(spec_path)]
        if layout_prefixes is not None:
            filter_path = Path(workdir) / "layout-filter.json"
            filter_path.write_text(json.dumps(layout_prefixes), encoding="utf-8")
            argv += ["--layout-filter", str(filter_path)]
        self_argv = list(argv)
        _run(self_argv)
        return json.loads(spec_path.read_text(encoding="utf-8")), list(scan["nodes"])


def _run(argv):
    import io
    import contextlib
    with contextlib.redirect_stdout(io.StringIO()):
        code = dfs_to_plan.main(argv)
    if code not in (0, None):
        raise AssertionError(f"dfs_to_plan exited {code}")


class TestPlacedParentStillOwnsLayout(unittest.TestCase):
    def spec(self, layout_prefixes=("1:1", "1:2", "1:3")):
        spec, _ = plan_from(SCAN, layout_prefixes=list(layout_prefixes))
        return spec

    def test_a_placed_root_keeps_the_layout_its_children_flow_in(self) -> None:
        # The root is placed at the page origin and its children still flow in
        # it. Reading `flexible` alone said no parent owns a layout, so the root
        # lost `layout` and the children were left with nothing to flow in.
        spec = self.spec()
        nodes = {node["figmaRef"]: node for node in spec["nodes"]}
        self.assertEqual(nodes["1:1"]["placement"], "absolute")
        self.assertEqual(nodes["1:1"]["properties"].get("layout"), "vertical")
        self.assertEqual(nodes["1:2"]["properties"].get("layout"), "vertical")
        self.assertEqual(spec["layout"]["flow"], ["1:2", "1:3"])

    def test_a_flow_child_carries_no_coordinate(self) -> None:
        spec = self.spec()
        nodes = {node["figmaRef"]: node for node in spec["nodes"]}
        self.assertNotIn("x", nodes["1:3"]["geometry"])

    def test_every_node_keeps_a_box_when_nothing_is_in_a_flow(self) -> None:
        # No layout refs at all is the all-absolute case: every frame is placed
        # and keeps its own box, and the layout inside them is stripped with it.
        spec = self.spec(layout_prefixes=())
        for node in spec["nodes"]:
            self.assertEqual(node["placement"], "absolute", node["figmaRef"])
            for axis in ("width", "height"):
                self.assertIn(axis, node["geometry"], f"{node['figmaRef']} lost {axis}")
        nodes = {node["figmaRef"]: node for node in spec["nodes"]}
        self.assertNotIn("layout", nodes["1:2"]["properties"])

    def test_the_root_layout_survives_an_empty_allowlist(self) -> None:
        # The root has no parent, so nothing above it can own the layout its
        # children flow in; an empty filter must not leave it pointing at one
        # the build broke off, which is how a whole placed port stops flowing.
        spec = self.spec(layout_prefixes=())
        nodes = {node["figmaRef"]: node for node in spec["nodes"]}
        self.assertEqual(nodes["1:1"]["properties"].get("layout"), "vertical")

    def test_the_builder_reads_both_layout_modes(self) -> None:
        spec = {"layout": {"flow": [], "flexible": ["1:1"], "absolute": ["1:1", "1:2"]},
                "nodes": []}
        self.assertEqual(build_direct.flow_parent_refs(spec, []), {"1:1"})
        flow_only = {"layout": {"flow": ["1:2"], "flexible": [], "absolute": []}, "nodes": []}
        self.assertEqual(build_direct.flow_parent_refs(flow_only, []), {"1:2"})

    def test_a_fill_is_kept_when_the_parent_owns_the_flow(self) -> None:
        node = {"figmaRef": "1:3", "parentRef": "1:2", "type": "frame",
                "properties": {"sizingH": "fill", "sizingV": "fill", "layout": "vertical"}}
        kept = build_direct.normalize_props(node, ["1:3"], {"1:2"})
        self.assertEqual(kept["props"].get("sizingH"), "fill")
        dropped = build_direct.normalize_props(node, ["1:3"], set())
        self.assertNotIn("sizingH", dropped["props"])


class TestContextOnlyGeometry(unittest.TestCase):
    def test_a_context_only_node_sums_the_offsets_it_cannot_measure(self) -> None:
        # The scan's device corner for this node is its parent's plus its own
        # offset, so the plan must hand the build that same corner. Reading the
        # inherited 1000,500 would put the badge on the parent's origin.
        by_id = {node["id"]: node for node in SCAN["nodes"]}
        geometry, missing = dfs_to_plan.geometry_of(by_id["1:3"], by_id)
        self.assertEqual(missing, [])
        self.assertEqual((geometry["x"], geometry["y"]), (1008.0, 516.0))
        self.assertEqual((geometry["x"] - 1000.0, geometry["y"] - 500.0), (8.0, 16.0))

    def test_a_measured_node_keeps_its_device_position(self) -> None:
        by_id = {node["id"]: node for node in SCAN["nodes"]}
        geometry, _ = dfs_to_plan.geometry_of(by_id["1:2"], by_id)
        self.assertEqual((geometry["x"], geometry["y"]), (1000.0, 500.0))

    def test_the_plan_keeps_that_offset_all_the_way_to_the_build(self) -> None:
        # The build subtracts the parent, so the plan must hand it a box whose
        # offset is the summed one, not the inherited 0,0.
        spec, _ = plan_from(SCAN, layout_prefixes=[])
        nodes = {node["figmaRef"]: node for node in spec["nodes"]}
        self.assertEqual(nodes["1:3"]["geometry"]["x"] - 1000.0, 8.0)
        self.assertEqual(nodes["1:3"]["geometry"]["y"] - 500.0, 16.0)


class TestAssetOrigin(unittest.TestCase):
    """`pageX` and `relativeX` have to describe the same point."""

    ROOT_AT = (1000.0, 500.0)

    def spec(self, *, placement, coordinate_space="root-relative"):
        return {
            "coordinateSpace": coordinate_space,
            "nodes": [
                {"figmaRef": "1:1", "parentRef": None, "dfsIndex": 0, "placement": "absolute",
                 "geometry": {"x": 1000.0, "y": 500.0, "absX": 1000.0, "absY": 500.0}},
                # A placed node in a root-relative spec carries the device corner
                # in both `x` and `absX`, and the build subtracts its parent.
                {"figmaRef": "1:2", "parentRef": "1:1", "dfsIndex": 1, "placement": "absolute",
                 "geometry": {"x": 1000.0, "y": 540.0, "absX": 1000.0, "absY": 540.0,
                              "width": 36.0, "height": 36.0}},
                {"figmaRef": "1:3", "parentRef": "1:2", "dfsIndex": 2, "placement": placement,
                 "geometry": {"x": 1008.0, "y": 543.0, "absX": 1008.0, "absY": 543.0,
                              "width": 18.0, "height": 18.0}},
            ],
        }

    def test_a_placed_node_is_measured_from_the_root_corner(self) -> None:
        spec = self.spec(placement="absolute")
        self.assertEqual(figcraft_wiring.root_relative_position(spec, "1:3"), (8.0, 43.0))

    def test_a_flow_node_is_measured_from_its_device_position(self) -> None:
        # A flow node has no `x` of its own; only `absX`/`absY` places it.
        spec = self.spec(placement="flow")
        self.assertEqual(figcraft_wiring.root_relative_position(spec, "1:3"), (1008.0, 543.0))

    def test_an_asset_lands_inside_its_own_parent(self) -> None:
        # `relativeX` is `pageX - parent_pageX`; both ends have to come from the
        # same space, or an 18px bell is written 1237px from its badge.
        spec = self.spec(placement="absolute")
        page_x, page_y = figcraft_wiring.root_relative_position(spec, "1:3")
        parent_x, parent_y = figcraft_wiring.placeable_origin(spec, "1:2", None, {})
        self.assertEqual((page_x - parent_x, page_y - parent_y), (8.0, 3.0))

    def test_a_flow_child_is_in_its_parent_space_too(self) -> None:
        spec = self.spec(placement="flow")
        # The parent is laid out by the root, so the parent's page cell is
        # device minus root and the child's has to be as well.
        spec["nodes"][1]["placement"] = "flow"
        page_x, page_y = figcraft_wiring.root_relative_position(spec, "1:3")
        parent_x, parent_y = figcraft_wiring.placeable_origin(spec, "1:2", None, {})
        self.assertEqual((page_x - parent_x, page_y - parent_y), (8.0, 3.0))


if __name__ == "__main__":
    unittest.main(verbosity=2)
