#!/usr/bin/env python3
"""Regression tests for Figma acquisition retry and bounded parallelism."""
from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import acquire  # noqa: E402
import download_assets  # noqa: E402
import figma_direct  # noqa: E402
import figma_page_lookup  # noqa: E402
import prebuild  # noqa: E402


def dump(path: Path, data: object) -> None:
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


class FakeResponse:
    def __init__(self, payload: bytes, headers: dict[str, str] | None = None) -> None:
        self.payload = payload
        self.headers = headers or {}

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, *args: object) -> bool:
        return False

    def read(self) -> bytes:
        return self.payload


class TestAcquisition(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.workdir = Path(self.temp.name)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_post_retries_malformed_sse(self) -> None:
        malformed = 'event: message\ndata: {"jsonrpc": "2.0", "result": {"content": '
        valid = 'event: message\ndata: {"jsonrpc":"2.0","result":{"ok":true}}\n\n'
        responses = [FakeResponse(malformed.encode()), FakeResponse(valid.encode())]
        with patch.object(figma_direct.urllib.request, "urlopen", side_effect=responses) as mocked:
            payload, session = figma_direct.post(
                "https://example.test/mcp", {"jsonrpc": "2.0"}, "token", backoff=0
            )
        self.assertEqual(payload["result"], {"ok": True})
        self.assertIsNone(session)
        self.assertEqual(mocked.call_count, 2)

    def test_download_assets_keeps_asset_map_order(self) -> None:
        (self.workdir / "raw").mkdir(exist_ok=True)
        (self.workdir / "raw/design-context.txt").write_text(
            'const imgA = "https://example.test/a.svg";\n'
            'const imgB = "https://example.test/b.svg";\n',
            encoding="utf-8",
        )
        (self.workdir / "asset-map.json").write_text('{"assets": {}}', encoding="utf-8")

        def urlopen(request: object, timeout: float = 60) -> FakeResponse:
            if request.full_url.endswith("/a.svg"):
                time.sleep(0.02)
                return FakeResponse(b"<svg>a</svg>")
            return FakeResponse(b"<svg>b</svg>")

        with patch.object(download_assets.urllib.request, "urlopen", side_effect=urlopen):
            with contextlib.redirect_stdout(io.StringIO()):
                code = download_assets.main(["--workdir", str(self.workdir), "--workers", "2"])
        self.assertEqual(code, 0)
        report = json.loads((self.workdir / "asset-map.json").read_text(encoding="utf-8"))
        self.assertEqual(list(report["assets"].keys()), ["imgA", "imgB"])
        self.assertEqual(report["assets"]["imgA"]["status"], "downloaded")
        self.assertEqual(report["assets"]["imgB"]["status"], "downloaded")

    def test_acquire_cache_hit_requires_fresh_matching_report(self) -> None:
        path = self.workdir / "page-report.json"
        fresh = {
            "status": "pass",
            "nodeId": "8575:99232",
            "cachedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        dump(path, fresh)
        self.assertIsNotNone(acquire.load_cached_report(path, "8575-99232", 86400))
        self.assertIsNone(acquire.load_cached_report(path, "8575:99344", 86400))
        stale = dict(fresh, cachedAt=(datetime.now(timezone.utc) - timedelta(days=2)).isoformat())
        dump(path, stale)
        self.assertIsNone(acquire.load_cached_report(path, "8575:99232", 86400))

    def test_acquire_cache_hit_restores_page_report(self) -> None:
        cache_dir = self.workdir / "cache"
        cache_dir.mkdir(exist_ok=True)
        report = {
            "status": "pass", "nodeId": "8575:99232",
            "pageId": "8572:74183",
            "cachedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        with patch.object(acquire, "CACHE_ROOT", cache_dir):
            cache_file = acquire.cached_report_path("key", "8575:99232")
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            dump(cache_file, report)
            with patch.object(acquire, "run") as mocked, \
                    patch.object(acquire, "create_session", return_value="sid"), \
                    contextlib.redirect_stdout(io.StringIO()):
                code = acquire.main([
                    "--workdir", str(self.workdir / "cached"), "--file-key", "key",
                    "--node-id", "8575-99232",
                ])
        self.assertEqual(code, 0)
        self.assertEqual(mocked.call_count, 2)
        restored = json.loads((self.workdir / "cached/figma-page-lookup.json").read_text(
            encoding="utf-8"))
        self.assertEqual(restored["pageId"], "8572:74183")

    def test_acquire_cli_exposes_parallel_and_cache_flags(self) -> None:
        opts = acquire.parser().parse_args([
            "--workdir", str(self.workdir), "--file-key", "key",
            "--node-id", "8575-99232", "--lookup-workers", "12",
            "--refresh-page-cache",
        ])
        self.assertEqual(opts.lookup_workers, 12)
        self.assertTrue(opts.refresh_page_cache)
        self.assertEqual(acquire.DEFAULT_LOOKUP_WORKERS, 8)

    def test_prebuild_fetch_reuses_session_without_create_call(self) -> None:
        opts = SimpleNamespace(
            workdir=str(self.workdir), file_key="key", node_id="8575-99232",
            description="desc", session_id="a48899e5-8929-4f4f-ba28-d97efce0a733",
            density=0.8, target_width=1280,
        )
        with patch.object(prebuild, "figma_call") as figma, \
                patch.object(prebuild, "download_screenshot"):
            with contextlib.redirect_stdout(io.StringIO()):
                prebuild.cmd_fetch(opts)
        tools = [call.args[1] for call in figma.call_args_list]
        self.assertEqual(tools, ["get_metadata", "get_design_context", "get_screenshot"])
        session = json.loads((self.workdir / "raw/session.txt").read_text(encoding="utf-8"))
        self.assertEqual(session["sessionId"], opts.session_id)

    def test_page_lookup_reports_deterministic_searched_pages(self) -> None:
        root = "- 1:1: Page One\n- 2:2: Page Two\n"
        page_one = '<frame id="2:99" name="Nested"></frame>'
        page_two = '<frame id="2:2" name="Page Two"></frame>'

        def metadata(opts: object, args: dict[str, str]) -> str:
            if "nodeId" not in args:
                return root
            if args["nodeId"] == "1:1":
                time.sleep(0.02)
                return page_one
            return page_two

        with patch.object(figma_page_lookup, "metadata", side_effect=metadata):
            report = figma_page_lookup.build(
                self.workdir, "2:99", "file-key", "session-id",
                SimpleNamespace(auth_path="unused", auth_key="unused"), workers=2,
            )
        self.assertEqual(report["status"], "pass")
        self.assertEqual(report["pageId"], "1:1")
        self.assertEqual(report["searchedPages"], ["1:1"])


if __name__ == "__main__":
    unittest.main()
