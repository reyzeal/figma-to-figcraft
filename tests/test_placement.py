#!/usr/bin/env python3
"""The built tree has to land where the spec says, not beside it.

Every case here is a placement fault that reached a real port: a child created
before its parent (so no parent id, so no parent box to subtract), a frame that
carries auto layout and lays its children out on its own, and a `create_node`
that quietly keeps a different box than the one it was given.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

import build_direct  # noqa: E402

# The real shape of the fault: the sidebar's Header is listed before the
# siblings that contain it, and every node carries a root-relative absolute box.
SPEC = {
    "coordinateSpace": "root-relative",
    "nodes": [
        {"figmaRef": "1:1", "name": "Page", "type": "frame", "dfsIndex": 0, "depth": 0,
         "parentRef": None, "geometry": {"x": 2200, "y": -3150, "width": 1280, "height": 1020}},
        {"figmaRef": "1:3", "name": "Item", "type": "frame", "dfsIndex": 2, "depth": 3,
         "parentRef": "1:2", "geometry": {"x": 2208, "y": -3142, "width": 32, "height": 32}},
        {"figmaRef": "1:2", "name": "Menu", "type": "frame", "dfsIndex": 1, "depth": 2,
         "parentRef": "1:1", "geometry": {"x": 2208, "y": -3142, "width": 32, "height": 76}},
        {"figmaRef": "1:4", "name": "Icon", "type": "vector", "dfsIndex": 3, "depth": 4,
         "parentRef": "1:3", "geometry": {"x": 2216, "y": -3134, "width": 16, "height": 16}},
        {"figmaRef": "1:5", "name": "Item2", "type": "frame", "dfsIndex": 4, "depth": 3,
         "parentRef": "1:2", "geometry": {"x": 2208, "y": -3102, "width": 32, "height": 32}},
    ],
}


class RecordingClient:
    """Answer `node.get` with a box the test decides, and record node.set."""

    first_id = 101

    def __init__(self, boxes: dict[int, dict[str, float]] | None = None) -> None:
        self.boxes = dict(boxes or {})
        self.sets: list[dict] = []
        self.made = 0

    def __enter__(self) -> "RecordingClient":
        return self

    def __exit__(self, *_: object) -> None:
        return None

    def tool(self, name: str, args: dict) -> dict:
        if name == "create_node":
            node_id = self.first_id + self.made
            self.made += 1
            box = {"id": node_id, "x": args.get("x"), "y": args.get("y"),
                   "width": args.get("width"), "height": args.get("height")}
            box.update(self.boxes.get(node_id, {}))
            self.boxes[node_id] = box
            return {"id": node_id, "node": dict(box)}
        if name == "run_command" and args.get("command") == "node.get":
            node_id = args["params"]["id"]
            return {"id": node_id, **self.boxes.get(node_id, {"id": node_id})}
        if name == "run_command" and args.get("command") == "node.set":
            self.sets.append(dict(args["params"]))
            node_id = args["params"]["id"]
            self.boxes.setdefault(node_id, {}).update(
                {key: value for key, value in args["params"].items()
                 if key in ("x", "y", "width", "height")})
            return {"status": "ok"}
        raise AssertionError(f"unexpected tool call {name} {args}")


class TestCallOrder(unittest.TestCase):
    def test_a_parent_is_always_created_before_its_children(self) -> None:
        calls = build_direct.make_calls(SPEC, "page", None, None)
        made = [call["_figmaRef"] for call in calls]
        for call in calls:
            parent = call["_parentRef"]
            if parent is not None:
                self.assertLess(made.index(parent), made.index(call["_figmaRef"]),
                                f"{call['_figmaRef']} was created before its parent {parent}")

    def test_spec_order_is_kept_where_it_is_already_valid(self) -> None:
        spec = {"nodes": [dict(node) for node in SPEC["nodes"]]}
        spec["nodes"][1]["dfsIndex"], spec["nodes"][2]["dfsIndex"] = 1, 2
        # dfsIndex is the scan order and decides the order within each level;
        # 1:5 (dfsIndex 3) still comes before 1:4 (dfsIndex 4).
        made = [call["_figmaRef"] for call in build_direct.make_calls(spec, "page", None, None)]
        self.assertEqual(made, ["1:1", "1:2", "1:3", "1:5", "1:4"])

    def test_a_cycle_is_refused_instead_of_guessed(self) -> None:
        spec = {"nodes": [
            {"figmaRef": "1:1", "name": "Page", "type": "frame", "dfsIndex": 0,
             "parentRef": None, "geometry": {"x": 0, "y": 0, "width": 10, "height": 10}},
            {"figmaRef": "1:2", "name": "A", "type": "frame", "dfsIndex": 1,
             "parentRef": "1:3", "geometry": {"x": 0, "y": 0, "width": 10, "height": 10}},
            {"figmaRef": "1:3", "name": "B", "type": "frame", "dfsIndex": 2,
             "parentRef": "1:2", "geometry": {"x": 0, "y": 0, "width": 10, "height": 10}},
        ]}
        with self.assertRaises(ValueError):
            build_direct.make_calls(spec, "page", None, None)


class TestRelativeGeometry(unittest.TestCase):
    def test_a_child_is_measured_from_its_own_parent_box(self) -> None:
        calls = {call["_figmaRef"]: call for call in build_direct.make_calls(SPEC, "page", None, None)}
        # Menu sits at the root corner; Item sits 8,8 inside it, never 2208.
        self.assertEqual((calls["1:2"]["x"], calls["1:2"]["y"]), (8.0, 8.0))
        self.assertEqual((calls["1:3"]["x"], calls["1:3"]["y"]), (0.0, 0.0))
        self.assertEqual((calls["1:4"]["x"], calls["1:4"]["y"]), (8.0, 8.0))
        self.assertEqual((calls["1:5"]["x"], calls["1:5"]["y"]), (0.0, 40.0))

    def test_the_root_keeps_its_page_box(self) -> None:
        root = build_direct.make_calls(SPEC, "page", None, None)[0]
        self.assertEqual((root["x"], root["y"]), (2200, -3150))
        self.assertEqual(root["parent"], "page")


class TestEnforcedBox(unittest.TestCase):
    def test_a_hug_axis_is_not_enforced(self) -> None:
        wanted = build_direct.box_to_enforce({
            "x": 8, "y": 8, "width": 32, "height": 76,
            "props": {"sizingH": "hug", "sizingV": "hug"}})
        self.assertEqual(wanted, {"x": 8, "y": 8})

    def test_a_fixed_axis_is_enforced(self) -> None:
        wanted = build_direct.box_to_enforce({
            "x": 8, "y": 8, "width": 32, "height": 32,
            "props": {"sizingH": "fixed", "sizingV": "fixed"}})
        self.assertEqual(wanted, {"x": 8, "y": 8, "width": 32, "height": 32})


class TestApplyCalls(unittest.TestCase):
    def test_auto_layout_position_is_corrected_and_flagged_absolute(self) -> None:
        class Args:
            root_id = "page"

        # FigCraft answered 48,48 for a child that asked for 8,8 — the flow
        # position a vertical auto layout parent hands out.
        client = RecordingClient(boxes={101: {"x": 48.0, "y": 48.0, "width": 32.0, "height": 32.0}})
        build_direct.Client = lambda *_, **__: client
        calls = [{"type": "frame", "name": "Item", "x": 8, "y": 8, "width": 32, "height": 32,
                  "props": {}, "select": False, "_figmaRef": "1:3", "_parentRef": None}]
        errors = build_direct.apply_calls(calls, {}, Args())
        self.assertEqual(errors, [])
        placed = [entry for entry in client.sets if entry.get("x") == 8]
        self.assertTrue(placed, client.sets)
        self.assertTrue(placed[0].get("absolute"))

    def test_a_box_the_document_refuses_is_reported(self) -> None:
        class Args:
            root_id = "page"

        class Stubborn(RecordingClient):
            def tool(self, name: str, args: dict) -> dict:
                result = super().tool(name, args)
                if name == "run_command" and args.get("command") == "node.set":
                    self.boxes[args["params"]["id"]] = {"id": args["params"]["id"],
                                                        "x": 99.0, "y": 99.0,
                                                        "width": 32.0, "height": 32.0}
                return result

        client = Stubborn(boxes={101: {"x": 48.0, "y": 48.0, "width": 32.0, "height": 32.0}})
        build_direct.Client = lambda *_, **__: client
        calls = [{"type": "frame", "name": "Item", "x": 8, "y": 8, "width": 32, "height": 32,
                  "props": {}, "select": False, "_figmaRef": "1:3", "_parentRef": None}]
        errors = build_direct.apply_calls(calls, {}, Args())
        self.assertTrue(errors and "FigCraft kept" in errors[0], errors)


if __name__ == "__main__":
    unittest.main(verbosity=2)
