#!/usr/bin/env python3
"""Regression tests for the DFS scanner and direct-primitive emitter."""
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

import build_direct  # noqa: E402
import dfs_scan  # noqa: E402
import dfs_to_plan  # noqa: E402
from primitives import ALLOWED_PRIMITIVES, DIRECT_FIGCRAFT_TYPES  # noqa: E402

METADATA = """Currently selected nodes:
- 1:1: Root
  <frame id="1:1" name="Root" x="10" y="20" width="200" height="100">
    <frame id="1:2" name="Child" x="30" y="50" width="80" height="40">
      <text id="1:3" name="Label" x="32" y="52" width="50" height="16">Halo</text>
      <vector id="1:4" name="Dot" x="60" y="52" width="8" height="8" hidden="true" />
      <vector id="1:5" name="Arrow" x="64" y="52" width="16" height="16" />
      <instance id="1:6" name="Instance" x="80" y="52" width="20" height="20" />
      <group id="1:7" name="Group" x="100" y="52" width="20" height="20" />
    </frame>
  </frame>

IMPORTANT: This tree is partial.
"""

CONTEXT = """const imgArrow = "https://example.com/arrow.svg";

function Icon() {
  return <img src={imgArrow} className="size-[16px]" />;
}

export default function Root() {
  return (
    <div data-node-id="1:1" data-name="Root" className="flex items-center gap-[12px_8px] bg-[linear-gradient(to right, #fff, #000)] [transform:rotate(12deg)]">
      <div data-node-id="1:2" data-name="Child" className="flex flex-col items-center justify-between opacity-50">
        <Icon />
        <img data-node-id="1:5" data-name="Arrow" src={imgArrow} className="w-[16px] h-[16px]" />
        <p data-node-id="1:3" data-name="Label" className="shrink-0 text-[color:#ff0000] text-[length:14px] text-center tracking-[0.5px] shadow-md">Halo</p>
      </div>
    </div>
  );
}
"""

ASSET_MAP = {
    "assets": {
        "imgArrow": {
            "var": "imgArrow",
            "url": "https://example.com/arrow.svg",
            "path": "assets/arrow.svg",
            "status": "downloaded",
            "sha256": "abc",
        }
    }
}


class TestDfsScan(unittest.TestCase):
    def setUp(self) -> None:
        self.root, self.metadata_nodes = dfs_scan.parse_metadata(METADATA, "1:1")
        self.component_assets = dfs_scan.parse_component_assets(CONTEXT)
        self.context_nodes = dfs_scan.parse_jsx(CONTEXT, self.component_assets)

    def test_metadata_is_preorder_with_relative_and_offset_geometry(self) -> None:
        self.assertEqual([node["id"] for node in self.metadata_nodes],
                         ["1:1", "1:2", "1:3", "1:4", "1:5", "1:6", "1:7"])
        root = self.metadata_nodes[0]
        self.assertEqual(root["position"]["relX"]["value"], 0)
        self.assertEqual(root["position"]["absX"]["value"], 10)
        child = self.metadata_nodes[1]
        self.assertEqual(child["parentId"], "1:1")
        self.assertEqual(child["position"]["relX"]["value"], 30)
        self.assertEqual(child["position"]["relY"]["value"], 50)
        self.assertEqual(child["position"]["offsetX"]["value"], 30)
        self.assertEqual(child["position"]["offsetY"]["value"], 50)
        self.assertEqual(self.metadata_nodes[2]["position"]["relX"]["value"], 62)
        self.assertTrue(self.metadata_nodes[3]["hidden"])
        self.assertEqual(self.metadata_nodes[4]["position"]["relX"]["value"], 94)

    def test_virtual_ids_are_canonicalized(self) -> None:
        self.assertEqual(dfs_scan.canonical_ref("I2981:53601;3340:2356"), "2981:53601;3340:2356")

    def test_class_splitting_preserves_arbitrary_values_with_spaces(self) -> None:
        tokens = dfs_scan.split_classes("gap-[12px_8px] bg-[linear-gradient(to right, red, blue)] w-[10px]")
        self.assertEqual(tokens, ["gap-[12px_8px]", "bg-[linear-gradient(to right, red, blue)]", "w-[10px]"])

    def test_unwrap_strips_tailwind_var_and_trailing_paren(self) -> None:
        value = dfs_scan.unwrap("[var(--color/text,'#0a0a0a')]")
        self.assertEqual(value, "#0a0a0a")

    def test_html_entities_in_metadata_names(self) -> None:
        name = self.root["name"]
        self.assertEqual(name, "Root")

    def test_context_parser_attaches_component_asset_to_parent(self) -> None:
        by_id = {node["id"]: node for node in self.context_nodes}
        self.assertIn("imgArrow", by_id["1:2/jsx:Icon:3"]["assetVars"])
        self.assertEqual(by_id["1:3"]["text"], "Halo")
        self.assertEqual(by_id["1:1"]["classTokens"][0], "flex")

    def test_jsx_text_unwraps_literal_expressions(self) -> None:
        source = """export default function Root() { return (
          <div data-node-id="1:1;2:1">
            <p data-node-id="1:1;2:2" data-name={`Label`}>{` Contact`}</p>
            <p data-node-id="1:1;2:3">{"Next"}</p>
            <p data-node-id="1:1;2:4">{'Back'}</p>
            <p data-node-id="1:1;2:5">{title}</p>
            <p data-node-id="1:1;2:6">A &amp; B</p>
            <p data-node-id="1:1;2:7">{/* note */}</p>
          </div>
        ); }
        """
        by_id = {node["id"]: node for node in dfs_scan.parse_jsx(source, {})}
        self.assertEqual(by_id["1:1;2:2"]["text"], "Contact")
        self.assertEqual(by_id["1:1;2:2"]["name"], "Label")
        self.assertEqual(by_id["1:1;2:2"]["rawText"], "{` Contact`}")
        self.assertEqual(by_id["1:1;2:3"]["text"], "Next")
        self.assertEqual(by_id["1:1;2:4"]["text"], "Back")
        self.assertEqual(by_id["1:1;2:5"]["text"], "")
        self.assertEqual(by_id["1:1;2:6"]["text"], "A & B")
        self.assertEqual(by_id["1:1;2:7"]["text"], "")

    def test_all_seven_property_groups_are_normalized(self) -> None:
        groups = dfs_scan.blank_groups()
        dfs_scan.parse_classes(self.context_nodes[0]["classTokens"], groups)
        self.assertEqual(groups["alignment"]["alignItems"]["value"], "center")
        child_groups = dfs_scan.blank_groups()
        dfs_scan.parse_classes(self.context_nodes[1]["classTokens"], child_groups)
        self.assertEqual(child_groups["alignment"]["justifyContent"]["value"], "space-between")
        self.assertEqual(groups["rotation"]["degrees"]["value"], 12)
        self.assertEqual(groups["layout"]["display"]["value"], "flex")
        self.assertEqual(groups["fill"]["background"][0]["value"], "linear-gradient(to right, #fff, #000)")
        self.assertEqual(child_groups["appearance"]["opacity"]["value"], 0.5)
        by_id = {node["id"]: node for node in self.context_nodes}
        text_groups = dfs_scan.blank_groups()
        dfs_scan.parse_classes(by_id["1:3"]["classTokens"], text_groups)
        self.assertTrue(text_groups["effects"]["shadow"])
        self.assertEqual(text_groups["appearance"]["letterSpacing"]["value"], 0.5)

    def test_merge_emits_only_direct_primitives_and_keeps_hidden_node(self) -> None:
        nodes, summary = dfs_scan.merge_nodes(self.root, self.metadata_nodes, self.context_nodes, ASSET_MAP)
        self.assertEqual(summary["hidden"], 1)
        self.assertTrue({node["primitive"] for node in nodes}.issubset(set(ALLOWED_PRIMITIVES) | {None}))
        self.assertEqual(summary["primitives"]["frame"], 2)
        self.assertEqual(summary["primitives"]["text"], 1)
        self.assertEqual(summary["primitives"]["vector"], 3)
        self.assertEqual(summary["primitives"]["component"], 1)
        self.assertEqual(summary["unsupported"], 1)
        by_id = {node["id"]: node for node in nodes}
        self.assertEqual(by_id["1:6"]["primitive"], "component")
        self.assertNotIn("unsupported-primitive", by_id["1:6"]["gaps"])
        self.assertEqual(by_id["1:7"]["primitive"], None)
        self.assertIn("unsupported-primitive", by_id["1:7"]["gaps"])
        self.assertEqual(by_id["1:3"]["primitive"], "text")
        self.assertEqual(by_id["1:3"]["text"]["value"], "Halo")
        self.assertEqual(by_id["1:3"]["text"]["color"], "#ff0000")
        self.assertEqual(by_id["1:2/jsx:Icon:3"]["assets"][0]["path"], "assets/arrow.svg")
        self.assertEqual([node["dfsIndex"] for node in nodes], list(range(len(nodes))))
        self.assertIn("hidden-node", by_id["1:4"]["gaps"])

    def test_pending_asset_is_not_reported_as_missing_file(self) -> None:
        pending = {"assets": {"imgArrow": {
            "url": "https://example.com/arrow.svg",
            "path": None, "status": "pending",
        }}}
        nodes, _ = dfs_scan.merge_nodes(self.root, self.metadata_nodes,
                                        self.context_nodes, pending)
        by_id = {node["id"]: node for node in nodes}
        self.assertIn("imgArrow", [a["var"] for a in by_id["1:5"]["assets"]])
        self.assertNotIn("missing-asset-file", by_id["1:5"]["gaps"])
        self.assertNotIn("missing-asset-file",
                         by_id["1:2/jsx:Icon:3"]["gaps"])

        failed = {"assets": {"imgArrow": {
            "url": "https://example.com/arrow.svg",
            "path": None, "status": "failed",
        }}}
        nodes, _ = dfs_scan.merge_nodes(self.root, self.metadata_nodes,
                                        self.context_nodes, failed)
        by_id = {node["id"]: node for node in nodes}
        self.assertIn("missing-asset-file", by_id["1:5"]["gaps"])

    def test_raster_asset_is_a_vector_and_unknown_metadata_type_is_unsupported(self) -> None:
        nodes, _ = dfs_scan.merge_nodes(self.root, self.metadata_nodes, self.context_nodes, ASSET_MAP)
        by_id = {node["id"]: node for node in nodes}
        self.assertEqual(by_id["1:5"]["primitive"], "vector")
        self.assertIn("imgArrow", by_id["1:5"]["vector"]["assetRefs"])
        self.assertEqual(by_id["1:1"]["primitive"], "frame")
        self.assertEqual(by_id["1:6"]["primitive"], "component")
        self.assertEqual(by_id["1:7"]["primitive"], None)

    def test_context_only_node_is_recorded_not_dropped(self) -> None:
        nodes, _ = dfs_scan.merge_nodes(self.root, self.metadata_nodes, self.context_nodes, ASSET_MAP)
        synthetic = next(node for node in nodes if node["id"] == "1:2/jsx:Icon:3")
        self.assertIn("metadata-node-missing", synthetic["gaps"])
        self.assertEqual(synthetic["parentId"], "1:2")
        self.assertIsNotNone(dfs_scan.group_number(synthetic["position"], "relX"))

    def test_border_var_color_becomes_a_stroke(self) -> None:
        groups = dfs_scan.blank_groups()
        dfs_scan.parse_classes(
            ["border", "border-[var(--primary,#9333ea)]", "rounded-[99px]"], groups,
        )
        self.assertEqual(groups["appearance"]["borderWidth"]["value"], 1)
        self.assertEqual(groups["fill"]["stroke"][0]["value"], "#9333ea")

        width_only = dfs_scan.blank_groups()
        dfs_scan.parse_classes(
            ["border-[length:var(--border,1px)]", "border-[var(--border,#e5e5e5)]"],
            width_only,
        )
        self.assertEqual(width_only["fill"].get("stroke"), [{"source": "context",
                                                              "raw": "border-[var(--border,#e5e5e5)]",
                                                              "value": "#e5e5e5"}])
        self.assertEqual(width_only["appearance"]["borderWidth"]["value"], 1.0)

    def test_asset_uses_explicitly_sized_wrapper_as_host(self) -> None:
        outer = {"id": "outer", "parentId": "root", "classTokens": ["flex"],
                 "assetVars": [], "text": ""}
        inner = {"id": "inner", "parentId": "outer", "classTokens": ["size-[14px]"],
                 "assetVars": [], "text": ""}
        img = {"id": "img", "parentId": "inner", "classTokens": ["absolute", "inset-0"],
               "assetVars": ["icon"], "text": ""}
        host, vars_found, leaves = dfs_scan.find_asset_host(outer, [outer, inner, img])
        self.assertEqual(host["id"], "inner")
        self.assertEqual(vars_found, ["icon"])
        self.assertEqual(leaves, ["img"])

    def test_explicitly_sized_asset_leaf_is_the_host(self) -> None:
        outer = {"id": "item", "parentId": "menu",
                 "classTokens": ["size-[32px]", "p-[8px]"],
                 "assetVars": [], "text": ""}
        icon = {"id": "icon", "parentId": "item",
                "classTokens": ["size-[16px]"],
                "assetVars": ["stack"], "text": ""}
        host, vars_found, leaves = dfs_scan.find_asset_host(outer, [outer, icon])
        self.assertEqual(host["id"], "icon")
        self.assertEqual(vars_found, ["stack"])
        self.assertEqual(leaves, ["icon"])

    def test_component_asset_behind_false_default_condition_is_ignored(self) -> None:
        source = """
const imgAvatar = \"https://example/avatar.png\";
const imgBadge = \"https://example/badge.svg\";
function Circle({ showBadge = false }) {
  return (
    <div className=\"relative size-[32px]\">
      <img src={imgAvatar} />
      {showBadge && (
        <div className=\"size-[8px]\"><img src={imgBadge} /></div>
      )}
    </div>
  );
}
export default function Root() {
  return <div data-node-id=\"1:1\"><Circle className=\"size-[32px]\" /></div>;
}
"""
        component_assets = dfs_scan.parse_component_assets(source)
        self.assertEqual(component_assets["Circle"], ["imgAvatar"])
        nodes = {node["id"]: node for node in dfs_scan.parse_jsx(source, component_assets)}
        self.assertEqual(nodes["1:1/jsx:Circle:2"]["assetVars"], ["imgAvatar"])

    def _condition_assets(self, body: str, props: str = "") -> list[str]:
        source = f"function C({props}) {{ return ({body}); }}"
        return dfs_scan.parse_component_assets(source).get("C", [])

    def test_true_default_keeps_conditional_asset(self) -> None:
        body = "{showBadge && (<div><img src={imgBadge} /></div>)}"
        self.assertEqual(self._condition_assets(body, "showBadge = true"), ["imgBadge"])

    def test_ternary_visibility_follows_known_condition(self) -> None:
        true_case = "{showBadge ? <img src={imgBadge} /> : null}"
        false_case = "{showBadge ? null : <img src={imgFallback} />}"
        self.assertEqual(self._condition_assets(true_case, "showBadge = true"), ["imgBadge"])
        self.assertEqual(self._condition_assets(true_case, "showBadge = false"), [])
        self.assertEqual(self._condition_assets(false_case, "showBadge = false"), ["imgFallback"])
        self.assertEqual(self._condition_assets(false_case, "showBadge = true"), [])

    def test_nested_conditional_uses_effective_state(self) -> None:
        body = "{isPremium && (showBadge && <img src={imgBadge} />)}"
        self.assertEqual(self._condition_assets(body, "showBadge = false"), [])
        self.assertEqual(self._condition_assets(body, "showBadge = true, isPremium = false"), [])
        self.assertEqual(self._condition_assets(body, "showBadge = true, isPremium = true"), ["imgBadge"])

    def test_dynamic_condition_stays_unknown_and_keeps_asset(self) -> None:
        count_case = "{items.length > 0 && <img src={imgItem} />}"
        ternary_case = "{isPremium ? <img src={imgPremium} /> : <img src={imgFree} />}"
        self.assertEqual(self._condition_assets(count_case), ["imgItem"])
        self.assertEqual(self._condition_assets(ternary_case), ["imgPremium", "imgFree"])

    def test_hidden_conditional_component_tag_is_not_parsed(self) -> None:
        source = """
const imgBadge = \"https://example/badge.svg\";
function Badge() { return <img src={imgBadge} />; }
export default function Root({ showBadge = false }) {
  return (
    <div data-node-id=\"1:1\">
      {showBadge && <Badge />}
      <span data-node-id=\"1:2\">x</span>
    </div>
  );
}
"""
        nodes = dfs_scan.parse_jsx(source, dfs_scan.parse_component_assets(source))
        self.assertNotIn("Badge", [node["tag"] for node in nodes])
        self.assertEqual([node["assetVars"] for node in nodes], [[], []])

    def test_asset_without_explicit_size_falls_back_to_ancestor(self) -> None:
        outer = {"id": "item", "parentId": "menu",
                 "classTokens": ["size-[14px]", "p-[6px]"],
                 "assetVars": [], "text": ""}
        middle = {"id": "wrap", "parentId": "item",
                  "classTokens": ["flex"], "assetVars": [], "text": ""}
        image = {"id": "img", "parentId": "wrap",
                 "classTokens": ["absolute", "inset-0"],
                 "assetVars": ["icon"], "text": ""}
        host, vars_found, leaves = dfs_scan.find_asset_host(outer, [outer, middle, image])
        self.assertEqual(host["id"], "item")
        self.assertEqual(vars_found, ["icon"])
        self.assertEqual(leaves, ["img"])

    def test_absolute_left_and_top_are_applied_to_inferred_geometry(self) -> None:
        parent_groups = dfs_scan.blank_groups()
        for key, value in {"relX": 10.0, "relY": 20.0, "width": 100.0, "height": 100.0}.items():
            parent_groups["position"][key] = dfs_scan.source_value(value, "metadata", key)
        parent = {"id": "p", "parentId": None, "primitive": "frame", "gaps": [],
                  "position": parent_groups["position"], "layout": parent_groups["layout"],
                  "alignment": parent_groups["alignment"]}
        child_groups = dfs_scan.blank_groups()
        dfs_scan.parse_classes(["absolute", "left-[2px]", "top-[3px]", "size-[20px]"], child_groups)
        child = {"id": "c", "parentId": "p", "primitive": "frame",
                 "gaps": ["metadata-node-missing"], "position": child_groups["position"],
                 "layout": child_groups["layout"], "alignment": child_groups["alignment"]}
        dfs_scan.infer_context_geometry([parent, child])
        self.assertEqual(dfs_scan.group_number(child["position"], "relX"), 12.0)
        self.assertEqual(dfs_scan.group_number(child["position"], "relY"), 23.0)
        self.assertNotIn("missing-position", child["gaps"])

    def test_flex_centering_uses_both_justify_and_items(self) -> None:
        parent_groups = dfs_scan.blank_groups()
        for key, value in {"relX": 0.0, "relY": 0.0, "width": 32.0, "height": 32.0}.items():
            parent_groups["position"][key] = dfs_scan.source_value(value, "metadata", key)
        dfs_scan.parse_classes(["flex", "items-center", "justify-center"], parent_groups)
        parent = {"id": "p", "parentId": None, "primitive": "frame", "gaps": [],
                  "position": parent_groups["position"], "layout": parent_groups["layout"],
                  "alignment": parent_groups["alignment"]}
        child_groups = dfs_scan.blank_groups()
        dfs_scan.parse_classes(["size-[16px]"], child_groups)
        child = {"id": "c", "parentId": "p", "primitive": "vector",
                 "gaps": ["metadata-node-missing"], "position": child_groups["position"],
                 "layout": child_groups["layout"], "alignment": child_groups["alignment"]}
        dfs_scan.infer_context_geometry([parent, child])
        self.assertEqual(dfs_scan.group_number(child["position"], "relX"), 8.0)
        self.assertEqual(dfs_scan.group_number(child["position"], "relY"), 8.0)

    def test_padding_shorthand_and_justify_center_place_overflowing_child(self) -> None:
        parent_groups = dfs_scan.blank_groups()
        for key, value in {"relX": 0.0, "relY": 0.0, "width": 24.0, "height": 24.0}.items():
            parent_groups["position"][key] = dfs_scan.source_value(value, "metadata", key)
        dfs_scan.parse_classes(
            ["flex", "flex-col", "items-center", "justify-center", "p-[10px]"],
            parent_groups,
        )
        self.assertEqual(parent_groups["layout"]["padding"]["all"]["value"], 10.0)
        parent = {"id": "p", "parentId": None, "primitive": "frame", "gaps": [],
                  "position": parent_groups["position"], "layout": parent_groups["layout"],
                  "alignment": parent_groups["alignment"]}
        child_groups = dfs_scan.blank_groups()
        dfs_scan.parse_classes(["size-[16px]"], child_groups)
        child = {"id": "c", "parentId": "p", "primitive": "vector",
                 "gaps": ["metadata-node-missing"], "position": child_groups["position"],
                 "layout": child_groups["layout"], "alignment": child_groups["alignment"]}
        dfs_scan.infer_context_geometry([parent, child])
        self.assertEqual(dfs_scan.group_number(child["position"], "relX"), 4.0)
        self.assertEqual(dfs_scan.group_number(child["position"], "relY"), 4.0)

    def test_nested_context_children_add_up_their_own_offsets(self) -> None:
        # None of these three exists in Figma metadata, so the only geometry is
        # what the classes say. The gap in the middle must sum, not restart.
        measured = dfs_scan.blank_groups()
        for key, value in {"relX": 0.0, "relY": 0.0, "width": 48.0, "height": 40.0}.items():
            measured["position"][key] = dfs_scan.source_value(value, "metadata", key)
        dfs_scan.parse_classes(["flex", "p-0"], measured)
        spine = {"id": "spine", "parentId": "root", "primitive": "frame", "gaps": [],
                 "position": measured["position"], "layout": measured["layout"],
                 "alignment": measured["alignment"]}

        header = dfs_scan.blank_groups()
        dfs_scan.parse_classes(["flex", "p-[8px]"], header)
        spine_child = {"id": "header", "parentId": "spine", "primitive": "frame",
                       "gaps": ["metadata-node-missing"],
                       "position": header["position"], "layout": header["layout"],
                       "alignment": header["alignment"]}

        avatar = dfs_scan.blank_groups()
        dfs_scan.parse_classes(["flex", "size-[32px]"], avatar)
        avatar_node = {"id": "avatar", "parentId": "header", "primitive": "frame",
                       "gaps": ["metadata-node-missing"],
                       "position": avatar["position"], "layout": avatar["layout"],
                       "alignment": avatar["alignment"]}

        logo = dfs_scan.blank_groups()
        dfs_scan.parse_classes(["flex", "size-[16px]"], logo)
        logo_node = {"id": "logo", "parentId": "avatar", "primitive": "frame",
                     "gaps": ["metadata-node-missing"],
                     "position": logo["position"], "layout": logo["layout"],
                     "alignment": logo["alignment"]}

        dfs_scan.infer_context_geometry([spine, spine_child, avatar_node, logo_node])
        self.assertEqual(dfs_scan.group_number(avatar_node["position"], "relX"), 8.0)
        self.assertEqual(dfs_scan.group_number(avatar_node["position"], "relY"), 8.0)
        self.assertEqual(dfs_scan.group_number(logo_node["position"], "relX"), 8.0)
        self.assertEqual(dfs_scan.group_number(logo_node["position"], "relY"), 8.0)

    def test_text_filling_a_centered_parent_is_center_aligned(self) -> None:
        parent_groups = dfs_scan.blank_groups()
        for key, value in {"relX": 0.0, "relY": 0.0, "width": 96.0, "height": 48.0}.items():
            parent_groups["position"][key] = dfs_scan.source_value(value, "metadata", key)
        dfs_scan.parse_classes(["flex", "flex-col", "items-center"], parent_groups)
        parent = {"id": "p", "parentId": None, "primitive": "component", "gaps": [],
                  "position": parent_groups["position"], "layout": parent_groups["layout"],
                  "alignment": parent_groups["alignment"]}
        child_groups = dfs_scan.blank_groups()
        for key, value in {"relX": 0.0, "relY": 26.0, "width": 96.0, "height": 22.0}.items():
            child_groups["position"][key] = dfs_scan.source_value(value, "inferred-context", key)
        child = {"id": "c", "parentId": "p", "primitive": "text",
                 "gaps": [], "position": child_groups["position"],
                 "layout": child_groups["layout"], "alignment": child_groups["alignment"],
                 "text": {"value": "Education", "align": None}}
        dfs_scan.infer_text_alignment([parent, child])
        self.assertEqual(child["text"]["align"], "center")
        self.assertEqual(child["text"]["alignV"], "middle")
        self.assertEqual(dfs_scan.group_number(child["alignment"], "textAlign"), "center")
        self.assertEqual(dfs_scan.group_number(child["alignment"], "textAlignVertical"), "middle")

    def test_horizontal_parent_centers_text_box_but_not_glyphs(self) -> None:
        parent_groups = dfs_scan.blank_groups()
        for key, value in {"relX": 0.0, "relY": 0.0, "width": 165.0, "height": 24.0}.items():
            parent_groups["position"][key] = dfs_scan.source_value(value, "metadata", key)
        dfs_scan.parse_classes(["flex", "items-center", "justify-center"], parent_groups)
        parent = {"id": "p", "parentId": None, "primitive": "frame", "gaps": [],
                  "position": parent_groups["position"], "layout": parent_groups["layout"],
                  "alignment": parent_groups["alignment"]}
        child_groups = dfs_scan.blank_groups()
        for key, value in {"relX": 0.0, "relY": 0.0, "width": 165.0, "height": 24.0}.items():
            child_groups["position"][key] = dfs_scan.source_value(value, "inferred-context", key)
        child = {"id": "c", "parentId": "p", "primitive": "text",
                 "gaps": [], "position": child_groups["position"],
                 "layout": child_groups["layout"], "alignment": child_groups["alignment"],
                 "text": {"value": "Account information", "align": None}}
        dfs_scan.infer_text_alignment([parent, child])
        self.assertIsNone(child["text"]["align"])
        self.assertEqual(child["text"]["alignV"], "middle")


class TestDfsToPlan(unittest.TestCase):
    def make_scan(self, directory: Path) -> dict:
        root, metadata_nodes = dfs_scan.parse_metadata(METADATA, "1:1")
        component_assets = dfs_scan.parse_component_assets(CONTEXT)
        context_nodes = dfs_scan.parse_jsx(CONTEXT, component_assets)
        asset_map_path = directory / "asset-map.json"
        asset_map_path.write_text(json.dumps(ASSET_MAP, indent=2), encoding="utf-8")
        nodes, summary = dfs_scan.merge_nodes(root, metadata_nodes, context_nodes, ASSET_MAP)
        return {
            "version": 1,
            "source": {"workdir": str(directory), "assetMap": "asset-map.json"},
            "traversal": {"algorithm": "preorder DFS", "root": "1:1", "nodes": len(nodes), "maxDepth": 2},
            "nodes": nodes,
            "summary": summary,
        }

    def test_geometry_never_defaults_to_zero(self) -> None:
        geometry, missing = dfs_to_plan.geometry_of({"position": {}})
        self.assertEqual(missing, ["x", "y", "width", "height"])
        self.assertEqual(geometry, {})

    def test_colors_and_radius_are_figcraft_shapes(self) -> None:
        self.assertEqual(dfs_to_plan.color_value("white"), "#FFFFFF")
        self.assertEqual(dfs_to_plan.radius_value({"all": 12}), 12)
        self.assertEqual(dfs_to_plan.radius_value({"tl": 4, "br": 8}), [4, 0, 8, 0])

    def test_resizing_maps_fill_hug_and_fixed(self) -> None:
        parent = {"primitive": "frame", "layout": {
            "display": {"value": "flex", "source": "context"},
            "direction": {"value": "row", "source": "context"},
        }}
        filling = {"primitive": "frame", "layout": {
            "flex": {"value": "1", "source": "context"},
        }, "position": {}}
        filling_props = dfs_to_plan.auto_layout_properties(filling, parent)
        self.assertEqual(filling_props["sizingH"], "fill")
        filling_text = {"primitive": "text", "layout": {
            "flex": {"value": "1", "source": "context"},
        }, "position": {}}
        filling_text_props = dfs_to_plan.auto_layout_properties(filling_text, parent)
        self.assertEqual(filling_text_props["sizingH"], "fill")
        self.assertEqual(filling_text_props["textAutoResize"], "none")
        fixed_height = {"primitive": "text", "layout": {}, "position": {
            "width": {"value": 40, "source": "context"},
            "height": {"value": "auto", "source": "context"},
        }}
        props = dfs_to_plan.auto_layout_properties(fixed_height, None)
        self.assertEqual(props["sizingH"], "fixed")
        self.assertEqual(props["sizingV"], "hug")
        self.assertEqual(props["textAutoResize"], "height")
        hugging = {"primitive": "text", "layout": {
            "shrink-0": {"value": True, "source": "context"},
        }, "position": {}}
        props = dfs_to_plan.auto_layout_properties(hugging, None)
        self.assertEqual(props["sizingH"], "hug")
        self.assertEqual(props["sizingV"], "hug")
        # A hug box keeps Figma's measured width instead of re-wrapping to fit.
        self.assertEqual(props["textAutoResize"], "none")

    def test_direct_builder_keeps_text_autoresize_without_layout_prefix(self) -> None:
        normalized = build_direct.normalize_props({
            "type": "text",
            "text": "Contact",
            "properties": {
                "characters": "Contact",
                "sizingH": "hug",
                "sizingV": "hug",
                "textAlign": "center",
            },
        }, [])
        self.assertNotIn("sizingH", normalized["props"])
        self.assertNotIn("sizingV", normalized["props"])
        # `sizingH`/`sizingV` are gone, so nothing may shrink the measured box.
        # Still not a shrinking box: `none` or gone, never `widthAndHeight`.
        self.assertNotEqual(normalized["props"].get("textAutoResize"), "widthAndHeight")
        self.assertEqual(normalized["props"]["textAlign"], "center")
        self.assertEqual(normalized["text"], "Contact")

    def test_plan_and_build_spec_use_direct_primitives(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            scan = self.make_scan(directory)
            scan_path = directory / "dfs-scan.json"
            scan_path.write_text(json.dumps(scan, indent=2), encoding="utf-8")
            out = directory / "figcraft-plan.json"
            build_spec = directory / "build-spec.json"
            with contextlib.redirect_stdout(io.StringIO()):
                code = dfs_to_plan.main(["--scan", str(scan_path), "--out", str(out),
                                         "--build-spec", str(build_spec)])
            self.assertEqual(code, 0)
            plan = json.loads(out.read_text(encoding="utf-8"))
            spec = json.loads(build_spec.read_text(encoding="utf-8"))
            self.assertEqual(plan["payloadModel"], list(ALLOWED_PRIMITIVES))
            self.assertTrue({item["kind"] for item in plan["nodes"]}.issubset(ALLOWED_PRIMITIVES))
            self.assertIn("frame", {item["kind"] for item in plan["nodes"]})
            self.assertTrue(any(item["dfsRef"] == "1:7"
                                for item in plan["containers"]))
            self.assertIn("component", {item["kind"] for item in plan["nodes"]})
            self.assertTrue({item["type"] for item in spec["nodes"]}.issubset(DIRECT_FIGCRAFT_TYPES))
            self.assertIn("vector", {item["type"] for item in spec["nodes"]})
            by_ref = {item["figmaRef"]: item for item in spec["nodes"]}
            root = by_ref["1:1"]["properties"]
            self.assertEqual(root["layout"], "horizontal")
            self.assertEqual(root["gap"], 12)
            self.assertEqual(root["crossGap"], 8)
            self.assertEqual(root["crossAlign"], "center")
            child = by_ref["1:2"]["properties"]
            self.assertEqual(child["mainAlign"], "spaceBetween")
            self.assertEqual(by_ref["1:3"]["properties"]["textAlign"], "center")
            self.assertEqual(by_ref["1:3"]["properties"]["textAlignVertical"], "middle")
            self.assertEqual(by_ref["1:3"]["properties"]["sizingH"], "hug")
            self.assertEqual(by_ref["1:3"]["properties"]["textAutoResize"], "none")
            self.assertEqual(by_ref["1:1"]["index"], 0)
            self.assertEqual(by_ref["1:2"]["index"], 0)
            updated = json.loads((directory / "asset-map.json").read_text(encoding="utf-8"))
            self.assertIn(updated["assets"]["imgArrow"]["nodeRef"],
                          ("1:5", "1:2/jsx:Icon:3"))


if __name__ == "__main__":
    unittest.main()
