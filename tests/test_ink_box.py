"""Icons keep the box they were drawn in.

`file.import` places a Figma SVG at its ink bounds. An icon drawn 12x12 inside
a 16 viewBox therefore arrives as a 12x12 group at (2,2). Resizing that group
to the node's 16x16 does not scale a picture, it moves each sub-path: the arcs
of a refresh glyph end up in opposite corners and the button that hosts it
wraps its own label around the wreckage. The box has to be kept as imported.
"""
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import asset_placer  # noqa: E402

CENTRED = """<svg width="16" height="16" viewBox="0 0 16 16" fill="none" \
xmlns="http://www.w3.org/2000/svg"><g id="Icon"><path d="M2 8C2 4.686 4.686 2 8 2" \
stroke="#0A0A0A"/><path d="M8 14C11.314 14 14 11.314 14 8" stroke="#0A0A0A"/>\
</g></svg>"""

FULL_BLEED = """<svg width="18" height="18" viewBox="0 0 18 18" fill="none" \
xmlns="http://www.w3.org/2000/svg"><path d="M0 0h18v18H0z" fill="#0A0A0A"/>\
</svg>"""


def write_svg(text):
    handle = tempfile.NamedTemporaryFile("w", suffix=".svg", delete=False)
    handle.write(text)
    handle.close()
    return handle.name


class InkBox(unittest.TestCase):
    def test_a_centred_glyph_keeps_its_inset(self):
        path = write_svg(CENTRED)
        box = asset_placer.ink_box(path, {"width": 16.0, "height": 16.0})
        self.assertEqual((box["x"], box["y"], box["width"], box["height"]),
                         (2.0, 2.0, 12.0, 12.0))

    def test_art_that_fills_its_frame_keeps_the_frame(self):
        path = write_svg(FULL_BLEED)
        box = asset_placer.ink_box(path, {"width": 18.0, "height": 18.0})
        self.assertEqual((box["width"], box["height"]), (18.0, 18.0))

    def test_an_unreadable_svg_falls_back_to_the_frame(self):
        path = write_svg("not an svg")
        box = asset_placer.ink_box(path, {"width": 20.0, "height": 20.0})
        self.assertEqual((box["x"], box["y"], box["width"], box["height"]),
                         (0.0, 0.0, 20.0, 20.0))


if __name__ == "__main__":
    unittest.main()
