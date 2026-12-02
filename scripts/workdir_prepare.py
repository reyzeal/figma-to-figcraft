#!/usr/bin/env python3
"""Prepare a port workdir and run the map/plan steps without manual flags.

Usage:
    python3 scripts/workdir_prepare.py --workdir DIR --file-key KEY \
        --node-id 3262:7117 --page-id 598 --root-id 1094

`port_files.py init` writes placeholder figma-map.json/figcraft-plan.json; the
later prebuild steps therefore need --force. This wrapper supplies it, records
every command in <workdir>/prepare.json, and stops on the first failure.
"""

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent


def run(command, workdir, report):
    print(json.dumps({"step": command[1], "command": " ".join(command)}))
    completed = subprocess.run(command, cwd=workdir, text=True, capture_output=True)
    entry = {
        "command": command,
        "returncode": completed.returncode,
        "stdout": completed.stdout.strip(),
        "stderr": completed.stderr.strip(),
    }
    report["steps"].append(entry)
    if completed.returncode != 0:
        raise RuntimeError(f"{command[1]} failed: {entry['stderr'] or entry['stdout']}")
    return entry["stdout"]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workdir", required=True)
    parser.add_argument("--file-key", required=True)
    parser.add_argument("--node-id", required=True)
    parser.add_argument("--page-id", type=int, default=598)
    parser.add_argument("--root-id", type=int, required=True)
    parser.add_argument("--session-id")
    parser.add_argument("--skip-fetch", action="store_true")
    parser.add_argument("--fonts-from", help="copy installed font files from this directory")
    args = parser.parse_args(argv)

    workdir = Path(args.workdir).expanduser().resolve()
    workdir.mkdir(parents=True, exist_ok=True)
    python = sys.executable
    port_files = str(SCRIPTS / "port_files.py")
    prebuild = str(SCRIPTS / "prebuild.py")
    report = {"status": "pass", "workdir": str(workdir), "steps": []}
    try:
        if args.fonts_from:
            source = Path(args.fonts_from).expanduser().resolve()
            if not source.is_dir():
                raise RuntimeError(f"fonts directory not found: {source}")
            fonts = workdir / "fonts"
            fonts.mkdir(parents=True, exist_ok=True)
            copied = []
            for font in source.iterdir():
                if font.is_file() and font.suffix.lower() in (".ttf", ".otf", ".woff", ".woff2"):
                    shutil.copy2(font, fonts / font.name)
                    copied.append(font.name)
            report["fontsCopied"] = copied
        init = [python, port_files, "--workdir", str(workdir), "init",
                "--file-key", args.file_key, "--node-id", args.node_id,
                "--page-id", str(args.page_id), "--root-id", str(args.root_id),
                "--force"]
        if args.session_id:
            init += ["--session-id", args.session_id]
        run(init, workdir, report)
        if not args.skip_fetch:
            fetch = [python, prebuild, "fetch", "--workdir", str(workdir),
                     "--file-key", args.file_key, "--node-id", args.node_id]
            if args.session_id:
                fetch += ["--session-id", args.session_id]
            run(fetch, workdir, report)
        mapping = [python, prebuild, "map", "--workdir", str(workdir),
                   "--node-id", args.node_id, "--force"]
        run(mapping, workdir, report)
        plan = [python, prebuild, "plan", "--workdir", str(workdir),
                "--page-id", str(args.page_id), "--root-id", str(args.root_id),
                "--force"]
        run(plan, workdir, report)
    except RuntimeError as error:
        report["status"] = "fail"
        report["error"] = str(error)
    out = workdir / "prepare.json"
    out.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps({"status": report["status"], "steps": len(report["steps"]),
                      "out": str(out), "error": report.get("error")}))
    return 0 if report["status"] == "pass" else 1


if __name__ == "__main__":
    sys.exit(main())
