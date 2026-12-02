#!/usr/bin/env python3
"""Acquire a Figma frame using the proven acquisition flow.

This wrapper uses the bundled scripts in scripts/ instead of re-implementing
MCP calls. It creates the work directory, fetches metadata,
design context and screenshot, then resolves the owning Figma page.

The fetch and page lookup are independent once the Figma session exists, so
they run concurrently. A short-lived report cache lets repeated runs of the
same file/node skip the page search entirely.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCRIPTS = Path(__file__).resolve().parent
CACHE_ROOT = Path(os.environ.get(
    "FIGCRAFT_ACQUIRE_CACHE", "/tmp/figcraft-acquire-cache")).expanduser()
DEFAULT_CACHE_TTL = 86400
DEFAULT_LOOKUP_WORKERS = 8
SESSION_RE = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b")


def run(argv: list[str]) -> None:
    result = subprocess.run(argv, text=True, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT)
    if result.stdout.strip():
        print(result.stdout.strip())
    if result.returncode != 0:
        raise SystemExit(f"command failed ({result.returncode}): {' '.join(argv)}")


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False, sort_keys=True) + "\n",
                    encoding="utf-8")


def normalize(ref: object) -> str:
    return str(ref).replace("-", ":")


def safe_name(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", value)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def session_id_from(text: str) -> str:
    try:
        value = json.loads(text)
        if isinstance(value, dict):
            for key in ("sessionId", "session_id", "id"):
                if value.get(key):
                    return str(value[key])
    except json.JSONDecodeError:
        pass
    match = SESSION_RE.search(text)
    if not match:
        raise SystemExit("could not read Figma session id from create_session response")
    return match.group(0)


def create_session(workdir: Path, file_key: str, description: str,
                   session_id: str | None) -> str:
    session_out = workdir / "raw/session.txt"
    session_out.parent.mkdir(parents=True, exist_ok=True)
    if session_id:
        write_json(session_out, {"sessionId": session_id})
        return session_id
    run([sys.executable, str(SCRIPTS / "figma_direct.py"),
         "--tool", "create_session",
         "--args", json.dumps({"fileKey": file_key, "description": description}),
         "--out", str(session_out)])
    return session_id_from(session_out.read_text(encoding="utf-8"))


def cached_report_path(file_key: str, node_id: str) -> Path:
    return CACHE_ROOT / safe_name(file_key) / (safe_name(normalize(node_id)) + ".json")


def load_cached_report(path: Path, node_id: str, ttl: int) -> dict[str, Any] | None:
    try:
        report = json.loads(path.read_text(encoding="utf-8"))
        cached_at = datetime.fromisoformat(str(report["cachedAt"]).replace("Z", "+00:00"))
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
        return None
    age = time.time() - cached_at.timestamp()
    if report.get("status") != "pass" or normalize(report.get("nodeId")) != normalize(node_id):
        return None
    if age < -60 or age > ttl:
        return None
    return report


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--workdir", required=True)
    p.add_argument("--file-key", required=True)
    p.add_argument("--node-id", required=True)
    p.add_argument("--session-id")
    p.add_argument("--page-id", type=int)
    p.add_argument("--description", default="DFS scan for FigCraft port")
    p.add_argument("--density", type=float, default=0.8)
    p.add_argument("--target-width", type=float, default=1280)
    p.add_argument("--lookup-workers", type=int, default=DEFAULT_LOOKUP_WORKERS)
    p.add_argument("--page-cache-ttl", type=int, default=DEFAULT_CACHE_TTL,
                   help="seconds; 0 disables the page-report cache")
    p.add_argument("--refresh-page-cache", action="store_true")
    return p


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)

    workdir = Path(args.workdir).resolve()
    home = Path.home().resolve()
    if workdir == home or home in workdir.parents:
        raise SystemExit(f"refusing to work inside $HOME: {workdir}")
    for name in ("port_files.py", "prebuild.py", "figma_page_lookup.py"):
        if not (SCRIPTS / name).is_file():
            raise SystemExit(f"missing acquisition script: {SCRIPTS / name}")

    run([sys.executable, str(SCRIPTS / "port_files.py"), "--workdir", str(workdir),
         "init", "--force", "--file-key", args.file_key, "--node-id", args.node_id])

    session = create_session(workdir, args.file_key, args.description, args.session_id)
    node = normalize(args.node_id)
    page_report_path = workdir / "figma-page-lookup.json"
    cache_path = cached_report_path(args.file_key, node)
    cached = None
    if (not args.refresh_page_cache and args.page_id is None and args.page_cache_ttl > 0):
        cached = load_cached_report(cache_path, node, args.page_cache_ttl)

    fetch_argv = [
        sys.executable, str(SCRIPTS / "prebuild.py"), "fetch",
        "--workdir", str(workdir), "--file-key", args.file_key,
        "--node-id", args.node_id, "--description", args.description,
        "--density", str(args.density), "--target-width", str(args.target_width),
        "--session-id", session,
    ]
    cached_at = None
    if cached is not None:
        run(fetch_argv)
        write_json(page_report_path, cached)
        cached_at = str(cached["cachedAt"])
    else:
        lookup_argv = [
            sys.executable, str(SCRIPTS / "figma_page_lookup.py"),
            "--workdir", str(workdir), "--node-id", args.node_id,
            "--file-key", args.file_key, "--session-id", session,
            "--workers", str(max(1, args.lookup_workers)),
        ]
        if args.page_id is not None:
            lookup_argv += ["--page-id", str(args.page_id)]
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(run, fetch_argv), pool.submit(run, lookup_argv)]
            failures = []
            for future in futures:
                try:
                    future.result()
                except BaseException as error:  # SystemExit from run()
                    failures.append(error)
            if failures:
                raise SystemExit(str(failures[0]))
        cached_at = now_iso()

    page_report = json.loads(page_report_path.read_text(encoding="utf-8"))
    if page_report.get("status") != "pass":
        raise SystemExit(f"page lookup failed: {page_report}")
    page_report["cachedAt"] = cached_at
    write_json(page_report_path, page_report)
    if cached is None and args.page_cache_ttl > 0:
        write_json(cache_path, page_report)

    report: dict[str, Any] = {
        "workdir": str(workdir),
        "fileKey": args.file_key,
        "nodeId": node,
        "raw": str(workdir / "raw"),
        "reference": str(workdir / "reference.png"),
        "pageReport": str(page_report_path),
        "pageCacheHit": cached is not None,
        "next": f"python3 {Path(__file__).resolve().parent / 'download_assets.py'} --workdir {workdir}",
    }
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
