"""Effects reach the build spec.

A Tailwind `shadow-[…]` is the only thing Figma uses to separate a switch knob
or an unread badge from the surface behind it. The scan records it, the plan
carries it, and it has to survive into the spec's `properties` — a frame whose
shadow is dropped renders as a flat shape with no edge, and nothing else in the
pipeline will complain.
"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import dfs_to_plan as d2p  # noqa: E402


def shadows(*values):
    return d2p.shadow_effects([{"value": value, "source": "context", "raw": value}
                               for value in values])


class ShadowEffects(unittest.TestCase):
    def test_ring_becomes_spread_drop_shadow(self):
        self.assertEqual(
            shadows("shadow-[0px 0px 0px 2px white]"),
            [{"type": "dropShadow", "color": "#FFFFFFFF",
              "offset": [0, 0], "radius": 0, "spread": 2}])

    def test_tailwind_stack_keeps_every_layer_in_order(self):
        effects = shadows("shadow-[0px 1px 3px 0px rgba(0,0,0,0.1),"
                          "0px 1px 2px 0px rgba(0,0,0,0.1)]")
        self.assertEqual([(e["radius"], e["offset"], e["color"]) for e in effects],
                         [(3, [0, 1], "#0000001A"), (2, [0, 1], "#0000001A")])

    def test_underscored_variant_parses_the_same(self):
        self.assertEqual(shadows("drop-shadow-[0px_1px_1px_rgba(0,0,0,0.05)]"),
                         [{"type": "dropShadow", "color": "#0000000D",
                           "offset": [0, 1], "radius": 1, "spread": 0}])

    def test_inset_is_an_inner_shadow(self):
        self.assertEqual(shadows("shadow-[inset_0px_1px_2px_rgba(0,0,0,0.2)]")[0]["type"],
                         "innerShadow")

    def test_unknown_layer_drops_the_whole_set(self):
        # Half a stack renders a lift without its ring, which looks like a
        # misplacement; no shadow is at least a shadow the design never had.
        self.assertEqual(shadows("shadow-[0px_1px_2px_rgba(0,0,0,0.1), nonsense]"), [])

    def test_no_shadow_means_no_effects_key(self):
        node = {"primitive": "shape", "effects": {}, "fill": {}, "appearance": {},
                "alignment": {}, "layout": {}, "assets": [], "text": {},
                "vector": {}, "rotation": {}}
        self.assertNotIn("effects", d2p.build_properties(node))

    def test_frame_shadow_reaches_properties(self):
        node = {"primitive": "shape", "fill": {}, "appearance": {},
                "alignment": {}, "layout": {}, "assets": [], "text": {},
                "vector": {}, "rotation": {},
                "effects": {"shadow": [{"value": "shadow-[0px 0px 0px 2px white]",
                                        "source": "context", "raw": ""}]}}
        self.assertEqual(d2p.build_properties(node)["effects"],
                         [{"type": "dropShadow", "color": "#FFFFFFFF",
                           "offset": [0, 0], "radius": 0, "spread": 2}])


if __name__ == "__main__":
    unittest.main()
