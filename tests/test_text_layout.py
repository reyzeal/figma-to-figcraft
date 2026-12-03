#!/usr/bin/env python3
"""Regression tests for text-fit widening and inline run styling."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

import dfs_scan  # noqa: E402
import text_layout  # noqa: E402


class TestTextFit(unittest.TestCase):
    def test_widens_text_and_clipping_ancestor(self):
        plan = {"nodes": {
            "text": {"kind": "text", "parentRef": "box",
                     "geometry": {"width": 100},
                     "payload": {"text": {"value": "Panjang sekali",
                                          "fontFamily": "Inter",
                                          "fontSize": 14}}},
            "box": {"kind": "frame", "parentRef": "root",
                    "geometry": {"width": 100}},
            "root": {"kind": "frame", "parentRef": None,
                     "geometry": {"width": 500}},
        }}
        calls = []

        def measure(text, family, style, size, spacing, workdir):
            calls.append((text, family, style, size, spacing))
            return 108.2

        report = text_layout.repair_widths(plan, Path("/tmp"), measure=measure)
        self.assertEqual(report["status"], "pass")
        self.assertEqual([item["figmaRef"] for item in report["widened"]],
                         ["text"])
        self.assertEqual(report["unclipped"], ["box"])
        self.assertEqual(plan["nodes"]["text"]["geometry"]["width"], 110)
        self.assertEqual(plan["nodes"]["box"]["geometry"]["width"], 100)
        self.assertTrue(plan["nodes"]["box"]["_textFitUnclip"])
        self.assertEqual(plan["nodes"]["root"]["geometry"]["width"], 500)
        self.assertEqual(calls[0][1], "Inter")
        self.assertEqual(calls[0][2], "Regular")

    def test_leaves_a_box_with_enough_slack(self):
        plan = {"nodes": {"text": {
            "kind": "text", "parentRef": None, "geometry": {"width": 120},
            "payload": {"text": {"value": "Pendek", "fontSize": 12}},
        }}}
        report = text_layout.repair_widths(plan, Path("/tmp"),
                                           measure=lambda *args: 110.0)
        self.assertEqual(report["status"], "no-change")
        self.assertEqual(plan["nodes"]["text"]["geometry"]["width"], 120)


class TestInlineRuns(unittest.TestCase):
    def test_var_color_and_tailwind_weight_become_run_styles(self):
        nodes = [
            {"id": "p", "rawId": "p", "parentId": None, "tag": "p",
             "synthetic": False, "text": "", "rawText": "",
             "classTokens": [], "childIds": ["a", "b"]},
            {"id": "a", "rawId": "a", "parentId": "p", "tag": "span",
             "synthetic": True, "edgeText": "In-App:", "rawText": "In-App:",
             "classTokens": ["font-medium", "text-[color:var(--foreground,#0a0a0a)]"]},
            {"id": "b", "rawId": "b", "parentId": "p", "tag": "span",
             "synthetic": True, "edgeText": " tampil", "rawText": " tampil",
             "classTokens": ["font-normal", "text-[color:var(--ring,#737373)]"]},
        ]
        dfs_scan.collapse_inline_text(nodes, {"p"})
        parent = nodes[0]
        runs = parent["inlineRuns"]
        self.assertEqual([run["text"] for run in runs], ["In-App:", " tampil"])
        self.assertEqual([run["start"] for run in runs], [0, 7])
        self.assertEqual([run["end"] for run in runs], [7, 14])
        self.assertEqual(runs[0]["style"]["color"], "#0a0a0a")
        self.assertEqual(runs[0]["style"]["fontWeight"], 500)
        self.assertEqual(runs[0]["style"]["fontStyle"], "Medium")
        self.assertEqual(runs[1]["style"]["color"], "#737373")
        self.assertEqual(runs[1]["style"]["fontStyle"], "Regular")

        groups = {
            "appearance": {"fontSize": {"value": 0}, "lineHeight": {"value": 0},
                           "fontFamily": {"value": "Inter"}},
            "fill": {"color": {"value": "#3b0764"}},
        }
        style = dfs_scan.effective_text_style(parent, groups)
        self.assertEqual(style["color"], "#737373")
        self.assertEqual(style["fontStyle"], "Regular")
        self.assertEqual(style["fontWeight"], 400)

    def test_style_commands_cover_each_run_range(self):
        spec = {"nodes": [{
            "figmaRef": "8574:94910",
            "textRuns": [
                {"start": 0, "end": 7,
                 "style": {"color": "#0a0a0a", "fontStyle": "Medium",
                           "fontWeight": 500}},
                {"start": 7, "end": 14,
                 "style": {"color": "#737373", "fontStyle": "normal",
                           "fontWeight": 400}},
            ],
        }]}
        commands = text_layout.style_commands(spec, {"8574:94910": 42})
        self.assertEqual(len(commands), 2)
        self.assertEqual([cmd["params"]["start"] for cmd in commands], [0, 7])
        self.assertEqual([cmd["params"]["end"] for cmd in commands], [7, 14])
        self.assertEqual(commands[0]["params"]["textFills"],
                         [{"type": "solid", "color": "#0a0a0a"}])
        self.assertEqual(commands[0]["params"]["fontStyle"], "Medium")
        self.assertEqual(commands[1]["params"]["fontStyle"], "Regular")
        self.assertEqual(commands[1]["params"]["fontWeight"], 400)

    def test_apply_styles_uses_one_batch(self):
        class Client:
            def __init__(self):
                self.calls = []

            def tool(self, name, args):
                self.calls.append((name, args))
                return [{"ok": True}, {"ok": True}]

        client = Client()
        result = text_layout.apply_styles(client, [
            {"command": "text.style", "params": {"id": 1}},
            {"command": "text.style", "params": {"id": 1}},
        ])
        self.assertEqual(result["status"], "pass")
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(client.calls[0][0], "batch")
        self.assertEqual(client.calls[0][1]["onError"], "continue")


if __name__ == "__main__":
    unittest.main()
