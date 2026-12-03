#!/usr/bin/env python3
"""Source SVG preflight: empty art and a viewBox that disagrees with the node."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

import asset_placer  # noqa: E402

EMPTY = '''<svg preserveAspectRatio="none" overflow="visible" style="display: block;" \
width="32" height="32" viewBox="0 0 32 32" fill="none" xmlns="http://www.w3.org/2000/svg">
<g id="Icon" opacity="0">
</g>
</svg>
'''

DRAWN = '''<svg width="18" height="18" viewBox="0 0 18 18" fill="none" \
xmlns="http://www.w3.org/2000/svg">
<path d="M9 2v9" stroke="#3B0764"/>
</svg>
'''

BLEEDING = '''<svg width="18" height="18" viewBox="0 0 18 18" fill="none" \
xmlns="http://www.w3.org/2000/svg">
<path d="M-0.5 9C-0.5 6 3 3 9 3C15 3 17.5 6 17.5 9Z" stroke="#0A0A0A"/>
</svg>
'''


class TestSourceSvgPreflight(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.dir = Path(self.temp.name)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def write(self, name: str, text: str) -> Path:
        path = self.dir / name
        path.write_text(text, encoding="utf-8")
        return path

    def test_group_without_geometry_is_not_paint(self) -> None:
        metrics = asset_placer.svg_metrics(self.write("empty.svg", EMPTY))
        self.assertFalse(metrics["paints"])

    def test_path_is_paint(self) -> None:
        metrics = asset_placer.svg_metrics(self.write("drawn.svg", DRAWN))
        self.assertTrue(metrics["paints"])

    def test_matching_aspect_ratio_is_not_a_mismatch(self) -> None:
        metrics = asset_placer.svg_metrics(self.write("drawn.svg", DRAWN))
        self.assertIsNone(asset_placer.svg_viewbox_mismatch(metrics, 18, 18))
        self.assertIsNone(asset_placer.svg_viewbox_mismatch(metrics, 36, 36))

    def test_disagreeing_aspect_ratio_is_reported_with_the_scale(self) -> None:
        metrics = asset_placer.svg_metrics(self.write("drawn.svg", DRAWN))
        mismatch = asset_placer.svg_viewbox_mismatch(metrics, 36, 18)
        self.assertIsNotNone(mismatch)
        self.assertEqual(mismatch["viewBox"], [18.0, 18.0])
        self.assertEqual(mismatch["box"], [36, 18])
        self.assertEqual(mismatch["scale"], [2.0, 1.0])

    def test_unknown_metrics_never_raise(self) -> None:
        self.assertIsNone(asset_placer.svg_metrics(self.dir / "absent.svg"))
        self.assertIsNone(asset_placer.svg_viewbox_mismatch(None, 10, 10))

    def test_negative_ink_bleed_does_not_clip_the_wrapper(self) -> None:
        # Figma exports a stroke icon with a half-pixel bleed: the bell's path
        # starts at -0.5, so a wrapper clipping to its own bounds eats the
        # left and top of the glyph.
        metrics = asset_placer.svg_metrics(self.write("bell.svg", BLEEDING))
        self.assertLess(metrics["inkBoundsEstimate"]["x"], 0)
        self.assertFalse(asset_placer.wrapper_clip(self.dir / "bell.svg", 12, {"width": 18}))

    def test_rounded_wrapper_still_clips_without_bleed(self) -> None:
        metrics = asset_placer.svg_metrics(self.write("drawn.svg", DRAWN))
        self.assertEqual(metrics["inkBoundsEstimate"],
                         {"x": 9.0, "y": 2.0, "width": 0.0, "height": 9.0})
        self.assertTrue(asset_placer.wrapper_clip(self.dir / "drawn.svg", 9999, {"width": 18}))
        self.assertFalse(asset_placer.wrapper_clip(self.dir / "drawn.svg", None, {"width": 18}))


if __name__ == "__main__":
    unittest.main()
