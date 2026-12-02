#!/usr/bin/env python3
"""Command-line entry point for the figma-to-figcraft helpers.

The behaviour lives in `figcraft_wiring.py`; this module only parses arguments,
dispatches to the matching handler and turns known failures into exit 1.

Subcommands:
    prepare  write the offset spec + layout-offset.json, dry-run the build
    build    apply the precomputed spec
    plan     turn the dry-run asset report into a ready-to-execute JSON plan
    assets   execute that plan through the FigCraft MCP client (no open_file)
    verify   check the generated JSON and optionally compare captures
    geometry measure built sizes and report aspect-ratio distortions
    run      one-shot port: acquire, scan, emit, build, place, export, verify

Example:
    python3 figcraft.py run --workdir /tmp/port --file-key KEY --node-id 1:2
    python3 figcraft.py prepare --workdir /tmp/port --offset-x 400
    python3 figcraft.py build --workdir /tmp/port --root-id 12463
    python3 figcraft.py plan --workdir /tmp/port --offset-x 400
    python3 figcraft.py assets --workdir /tmp/port
    python3 figcraft.py verify --workdir /tmp/port --root-id 12563 \
        --compare-image /tmp/port/figcraft-built.png
    python3 figcraft.py geometry --workdir /tmp/port --root-id 12563 --strict
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))

import figcraft_wiring as wiring  # noqa: E402


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="command", required=True)

    def common(subparser: argparse.ArgumentParser, offset: bool = False) -> None:
        subparser.add_argument("--workdir", required=True)
        if offset:
            subparser.add_argument("--offset-x", type=float, default=0.0)
            subparser.add_argument("--offset-y", type=float, default=0.0)
        subparser.add_argument("--source-spec", default=wiring.DEFAULT_SOURCE_SPEC)
        subparser.add_argument("--spec-out", default="build-spec.json")
        subparser.add_argument("--layout-filter", default="layout-filter.json")

    prep = sub.add_parser("prepare", help="write offset spec and dry-run the build")
    common(prep, offset=True)
    prep.add_argument("--layout-offset", default="layout-offset.json")
    prep.set_defaults(func=wiring.cmd_prepare)

    build = sub.add_parser("build", help="apply the precomputed spec")
    common(build)
    build.add_argument("--root-id", required=True, type=int)
    build.add_argument("--use-repair", action="store_true",
                       help="build build-spec-repaired.json when a repair plan wrote it")
    build.add_argument("--result", default="build-direct-result.json",
                       help="where build_direct writes the created ids")
    build.set_defaults(func=wiring.cmd_build)

    plan = sub.add_parser("plan", help="precompute asset placement JSON")
    common(plan, offset=True)
    plan.add_argument("--plan", default="figcraft-plan.json")
    plan.add_argument("--build-result", default="build-direct-result.json")
    plan.add_argument("--asset-map", default="asset-map.json")
    plan.add_argument("--layout-offset", default="layout-offset.json")
    plan.add_argument("--mode", choices=("fill", "fit", "crop", "tile"), default="fit")
    plan.add_argument("--plan-out", default="asset-placement-ready.json")
    plan.add_argument("--exec-out", default="asset-execution-plan.json")
    plan.add_argument("--allow-unreferenced-skips", action="store_true",
                      help="treat failed assets unused by the emitted plan as warnings")
    plan.set_defaults(func=wiring.cmd_plan)

    assets = sub.add_parser("assets", help="execute the precomputed JSON plan")
    assets.add_argument("--workdir", required=True)
    assets.add_argument("--exec-file", default="asset-execution-plan.json")
    assets.add_argument("--result", default="asset-execution-result.json")
    assets.add_argument("--journal", default="asset-execution-journal.json",
                        help="transaction journal, checkpointed after every asset")
    assets.add_argument("--dry-run", action="store_true")
    assets.set_defaults(func=wiring.cmd_assets)

    verify = sub.add_parser("verify", help="check JSON arithmetic and compare captures")
    common(verify, offset=True)
    verify.add_argument("--exec-file", default="asset-execution-plan.json")
    verify.add_argument("--layout-offset", default="layout-offset.json")
    verify.add_argument("--build-result", default="build-direct-result.json")
    verify.add_argument("--compare-image", action="append")
    verify.add_argument("--root-id", type=int)
    verify.add_argument("--tolerance", type=float, default=24)
    verify.add_argument("--verify-out", default="verify-wiring.json")
    verify.set_defaults(func=wiring.cmd_verify)

    geometry = sub.add_parser("geometry",
                              help="scan aspect ratios and report built distortions")
    geometry.add_argument("--workdir", required=True)
    geometry.add_argument("--scan", default="dfs-scan.json")
    geometry.add_argument("--figma-map", default="figma-map.json")
    geometry.add_argument("--assets", default="assets")
    geometry.add_argument("--metadata-out", default="geometry-metadata.json")
    geometry.add_argument("--figcraft-context", default="figcraft-context.json")
    geometry.add_argument("--build-spec", default="build-spec.json",
                          help="spec used as a size fallback only")
    geometry.add_argument("--build-result", default="build-direct-result.json")
    geometry.add_argument("--report-out", default="distortion-report.json")
    geometry.add_argument("--geometry-out", default="geometry-validation.json")
    geometry.add_argument("--root-id", type=int)
    geometry.add_argument("--ids", type=int, nargs="+",
                          help="measure these FigCraft layers instead of --root-id")
    geometry.add_argument("--refresh", action="store_true",
                          help="re-read geometry from FigCraft instead of the cached tree")
    geometry.add_argument("--no-document", action="store_true",
                          help="skip FigCraft and compare against the build spec")
    geometry.add_argument("--fixture", type=Path,
                          help="JSON mapping Figma ref -> FigCraft layer id, for a "
                               "document built before codeLinks existed "
                               "({\"1:2\": 13735} or {\"nodes\": {...}})")
    geometry.add_argument("--layout-out", default="layout-report.json",
                          help="where the position report goes (default layout-report.json)")
    geometry.add_argument("--no-layout", action="store_true",
                          help="skip the position pass and check aspect ratio only")
    geometry.add_argument("--top", type=int, default=10)
    geometry.add_argument("--strict", action="store_true",
                          help="exit 1 when a preserved-aspect node is distorted")
    geometry.add_argument("--repair", action="store_true",
                          help="write safe size corrections into the build spec "
                               "(never into the FigCraft document)")
    geometry.add_argument("--repair-dry-run", action="store_true",
                          help="write repair-plan.json without touching the spec")
    geometry.add_argument("--repair-plan", default="repair-plan.json")
    geometry.add_argument("--repair-journal", default="repair-journal.json")
    geometry.add_argument("--repair-spec-out", default="build-spec-repaired.json",
                          help="corrected spec, kept separate so `prepare` cannot "
                               "overwrite the repair (default build-spec-repaired.json)")
    geometry.add_argument("--repair-tolerance", type=float, default=5e-4,
                          help="aspect error treated as already correct (default 5e-4)")
    geometry.add_argument("--repair-headroom", type=float, default=0.02,
                          help="growth allowed on the anchor axis (default 0.02)")
    geometry.set_defaults(func=wiring.cmd_geometry)

    run = sub.add_parser(
        "run",
        help="one-shot port: acquire, scan, emit, build, place, export and verify",
        description="Run the complete compact port flow. Every coordinate is "
                    "precomputed into JSON before any FigCraft mutation.",
    )
    run.add_argument("--workdir", required=True)
    run.add_argument("--file-key", required=True)
    run.add_argument("--node-id", required=True)
    run.add_argument("--figcraft-page-id", type=int,
                     help="default: current FigCraft page from inspect_document")
    run.add_argument("--offset-x", type=float, default=0.0,
                     help="page x of the ported frame (default 0; a rerun puts the "
                          "frame back here, it never piles a new one beside it)")
    run.add_argument("--offset-y", type=float, default=0.0)
    run.add_argument("--fresh-frame", action="store_true",
                     help="build a new frame instead of rebuilding into the one a "
                          "previous run left on the page")
    run.add_argument("--session-id",
                     help="optional Figma session; retried fresh if acquisition fails")
    run.add_argument("--page-id", type=int,
                     help="known Figma page id, skips the page search")
    run.add_argument("--lookup-workers", type=int, default=8,
                     help="parallel Figma page metadata lookups (default 8)")
    run.add_argument("--refresh-page-cache", action="store_true",
                     help="ignore cached page lookup report")
    run.add_argument("--layout-refs", default="",
                     help="comma-separated Figma ref prefixes allowed to keep auto layout")
    run.add_argument("--description", default="DFS scan for FigCraft port")
    run.add_argument("--density", type=float, default=0.8)
    run.add_argument("--target-width", type=float, default=1280)
    run.set_defaults(func=wiring.cmd_run)
    return p


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        return args.func(args)
    except (FileNotFoundError, ValueError, RuntimeError, subprocess.CalledProcessError) as error:
        print(json.dumps({"status": "fail", "error": str(error)}, indent=2))
        return 1


if __name__ == "__main__":
    sys.exit(main())
