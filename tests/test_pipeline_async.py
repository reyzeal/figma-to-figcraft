#!/usr/bin/env python3
"""Regression tests for overlapping acquisition, download and scan."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

import pipeline_async  # noqa: E402


class TestPendingAssets(unittest.TestCase):
    def test_pending_asset_map_dedups_urls(self) -> None:
        source = (
            'const imgOne = "https://example.com/a.png";\n'
            'const imgTwo = "https://example.com/a.png";\n'
            'const imgThree = "https://example.com/b.svg";\n'
        )
        result = pipeline_async.pending_asset_map(source)
        self.assertEqual(set(result), {"imgOne", "imgThree"})
        self.assertEqual(result["imgOne"], {
            "url": "https://example.com/a.png", "path": None, "status": "pending",
        })
        self.assertNotIn("imgTwo", result)

    def test_merge_preserves_plan_annotations(self) -> None:
        base = {"version": 1, "assets": {
            "imgArrow": {
                "url": "https://example.com/arrow.svg", "path": None,
                "status": "pending", "nodeRef": "1:5",
                "nodeRefs": ["1:5", "1:6"], "nodeIndices": [3, 4],
            },
        }}
        downloaded = {"assets": {
            "imgArrow": {
                "url": "https://example.com/arrow.svg", "path": "assets/arrow.svg",
                "status": "ok", "bytes": 12,
            },
        }}
        merged = pipeline_async.merge_asset_maps(base, downloaded)
        self.assertEqual(merged["version"], 1)
        self.assertEqual(merged["assets"]["imgArrow"], {
            "url": "https://example.com/arrow.svg", "path": "assets/arrow.svg",
            "status": "ok", "bytes": 12, "nodeRef": "1:5",
            "nodeRefs": ["1:5", "1:6"], "nodeIndices": [3, 4],
        })

    def test_merge_marks_unrecorded_pending_asset_failed(self) -> None:
        base = {"assets": {"imgOne": {
            "url": "https://example.com/a.png", "path": None, "status": "pending",
        }}}
        merged = pipeline_async.merge_asset_maps(base, None)
        self.assertEqual(merged["assets"]["imgOne"]["status"], "failed")
        self.assertEqual(merged["assets"]["imgOne"]["error"],
                         "download map has no record for this asset")


class TestSourceReadiness(unittest.TestCase):
    def test_wait_for_sources_accepts_stable_files(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            paths = [root / "raw/metadata.txt", root / "raw/design-context.txt"]
            for path in paths:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("ready", encoding="utf-8")
            pipeline_async.wait_for_sources(paths, done=lambda: False,
                                            timeout=1.0, interval=0.01)

    def test_wait_for_sources_rejects_finished_acquire_without_sources(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "raw/metadata.txt"
            with self.assertRaisesRegex(RuntimeError, "acquisition finished before sources"):
                pipeline_async.wait_for_sources([path], done=lambda: True,
                                                timeout=1.0, interval=0.01)

    def test_wait_for_sources_times_out(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "metadata.txt"
            with self.assertRaises(TimeoutError):
                pipeline_async.wait_for_sources([path], done=lambda: False,
                                                timeout=0.05, interval=0.01)

    def test_clear_sources_removes_only_generated_files(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            keep = root / "layout-filter.json"
            keep.write_text("[]", encoding="utf-8")
            for name in ("raw/metadata.txt", "raw/design-context.txt",
                         "raw/fetch.json", "reference.png"):
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("stale", encoding="utf-8")
            pipeline_async.clear_sources(root)
            self.assertTrue(keep.is_file())
            self.assertFalse(any((root / name).exists() for name in (
                "raw/metadata.txt", "raw/design-context.txt",
                "raw/fetch.json", "reference.png")))


if __name__ == "__main__":
    unittest.main()
