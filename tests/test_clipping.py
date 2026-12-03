"""Clips that FigCraft adds and Figma does not.

FigCraft frames clip by default. A badge that Figma paints half outside its
host button is the ordinary case where that default is wrong, and the crop
looks like a misplacement: the pill loses its right edge and the digit leaves
with it. These tests pin the decision to the drawing, not to a class name.
"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import dfs_to_plan as d2p  # noqa: E402


def spec_node(ref, x, y, width, height, parent=None, absolute=False, hidden=False,
              position_type=None):
    node = {"figmaRef": ref, "parentRef": parent,
            "geometry": {"x": x, "y": y, "width": width, "height": height,
                         "absX": x, "absY": y},
            "properties": {}, "hidden": hidden}
    if position_type is not None:
        node["position"] = {"positionType": {"value": position_type}}
    if absolute:
        node["properties"]["absolute"] = True
    return node


def children_of(nodes):
    grouped = {}
    for node in nodes:
        grouped.setdefault(node.get("parentRef"), []).append({"dfsRef": node["figmaRef"]})
    return grouped


class StencilClip(unittest.TestCase):
    def test_badge_past_the_button_edge_unclips_its_host(self):
        nodes = [spec_node("button", 100, 100, 36, 36),
                 spec_node("badge", 126, 95, 20, 19, parent="button", absolute=True)]
        by_ref = {node["figmaRef"]: node for node in nodes}
        self.assertEqual(d2p.stencil_clip_refs(by_ref, children_of(nodes), set(by_ref)),
                         {"button"})

    def test_a_child_inside_its_parent_keeps_the_clip(self):
        nodes = [spec_node("button", 100, 100, 36, 36),
                 spec_node("bell", 109, 109, 18, 18, parent="button", absolute=True)]
        by_ref = {node["figmaRef"]: node for node in nodes}
        self.assertEqual(d2p.stencil_clip_refs(by_ref, children_of(nodes), set(by_ref)),
                         set())

    def test_flow_overflow_is_left_clipped(self):
        # A flow child that overflows means the measurement is wrong; clipping
        # it is how the wrongness shows up instead of being painted over.
        nodes = [spec_node("row", 0, 0, 100, 20),
                 spec_node("label", 90, 0, 40, 20, parent="row")]
        by_ref = {node["figmaRef"]: node for node in nodes}
        self.assertEqual(d2p.stencil_clip_refs(by_ref, children_of(nodes), set(by_ref)),
                         set())

    def test_hidden_child_does_not_unclip_anything(self):
        nodes = [spec_node("box", 0, 0, 10, 10),
                 spec_node("ghost", 50, 50, 10, 10, parent="box", absolute=True,
                           hidden=True)]
        by_ref = {node["figmaRef"]: node for node in nodes}
        self.assertEqual(d2p.stencil_clip_refs(by_ref, children_of(nodes), set(by_ref)),
                         set())

    def test_a_badge_that_escapes_its_grandparent_unclips_it_too(self):
        # The button fits its container exactly, so the direct check sees
        # nothing; the badge still leaves the container and the container's
        # clip is what crops it.
        nodes = [spec_node("container", 0, 0, 36, 36),
                 spec_node("button", 0, 0, 36, 36, parent="container"),
                 spec_node("badge", 26, -5, 20, 19, parent="button", absolute=True)]
        by_ref = {node["figmaRef"]: node for node in nodes}
        self.assertEqual(d2p.stencil_clip_refs(by_ref, children_of(nodes), set(by_ref)),
                         {"container", "button"})

    def test_scan_positioning_counts_as_absolute(self):
        node = spec_node("badge", 126, 95, 20, 19, parent="button",
                         position_type="absolute")
        self.assertTrue(d2p.absolute_child(node))


if __name__ == "__main__":
    unittest.main()
