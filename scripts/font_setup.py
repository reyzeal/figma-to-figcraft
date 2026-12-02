#!/usr/bin/env python3
"""Install and verify the exact font faces used by a port.

Copying a font into <workdir>/fonts by hand is easy to forget and leaves no
record of which face was used. `install` copies a source file, verifies that it
loads as the declared family/style with `font_metrics`, and records it in
<workdir>/fonts/fonts.json. `check` re-verifies the recorded faces.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
from pathlib import Path
from typing import Any, Dict

try:
    from font_metrics import measure_item
except ImportError:  # package import
    from .font_metrics import measure_item

REGISTRY = "fonts.json"
VERSION = 1


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def registry_path(workdir: Path) -> Path:
    path = workdir / "fonts" / REGISTRY
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def read_registry(workdir: Path) -> Dict[str, Any]:
    path = registry_path(workdir)
    if not path.is_file():
        return {"version": VERSION, "fonts": {}}
    data = json.loads(path.read_text(encoding="utf-8"))
    data.setdefault("version", VERSION)
    data.setdefault("fonts", {})
    return data


def write_registry(workdir: Path, data: Dict[str, Any]) -> None:
    path = registry_path(workdir)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False, sort_keys=True) + "\n",
                    encoding="utf-8")


def verify(workdir: Path, family: str, style: str, path: Path) -> Dict[str, Any]:
    item = measure_item(name=f"{family}:{style}", text="Aa", family=family, style=style,
                        size=14.0, spacing=0.0, workdir=workdir, font_file=str(path))
    reasons = list(item.get("reasons") or [])
    if "no box width supplied; measurement only" in reasons:
        reasons.remove("no box width supplied; measurement only")
    return {
        "verified": item.get("status") != "not-computed",
        "family": item.get("fontFamily"),
        "style": item.get("fontStyle"),
        "variableStyleApplied": item.get("variableStyleApplied"),
        "reasons": reasons,
    }


def install(opts: argparse.Namespace) -> Dict[str, Any]:
    workdir = Path(opts.workdir).expanduser().resolve()
    source = Path(opts.file).expanduser().resolve()
    if not source.is_file():
        raise SystemExit(f"font_setup: no such font file: {source}")
    if source.suffix.lower() not in (".ttf", ".otf", ".ttc"):
        raise SystemExit(f"font_setup: unsupported font file: {source.suffix}")
    destination = workdir / "fonts" / (opts.name or source.name)
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination != source:
        shutil.copy2(source, destination)
    result = verify(workdir, opts.family, opts.style, destination)
    record = {
        "path": destination.name,
        "source": str(source),
        "sha256": sha256(destination),
        "declaredFamily": opts.family,
        "declaredStyle": opts.style,
        **result,
    }
    registry = read_registry(workdir)
    registry["fonts"][opts.family] = record
    write_registry(workdir, registry)
    return {"status": "pass" if result["verified"] else "fail", "font": record,
            "registry": str(registry_path(workdir))}


def install_from(opts: argparse.Namespace) -> Dict[str, Any]:
    source_dir = Path(opts.source).expanduser().resolve()
    if not source_dir.is_dir():
        raise SystemExit(f"font_setup: no such font directory: {source_dir}")
    token = "".join(ch for ch in opts.family.lower() if ch.isalnum())
    matches = sorted(path for path in source_dir.iterdir()
                     if path.is_file() and token in "".join(
                         ch for ch in path.stem.lower() if ch.isalnum()))
    if not matches:
        raise SystemExit(f"font_setup: no {opts.family} face in {source_dir}")
    return install(argparse.Namespace(workdir=opts.workdir, file=str(matches[0]),
                                      name=matches[0].name, family=opts.family,
                                      style=opts.style))


def check(opts: argparse.Namespace) -> Dict[str, Any]:
    workdir = Path(opts.workdir).expanduser().resolve()
    registry = read_registry(workdir)
    fonts: Dict[str, Any] = {}
    failures = []
    for family, record in registry["fonts"].items():
        path = workdir / "fonts" / record["path"]
        if not path.is_file():
            failures.append(family)
            fonts[family] = {"verified": False, "reasons": ["font file is missing"]}
            continue
        result = verify(workdir, family, record.get("declaredStyle", "Regular"), path)
        fonts[family] = result
        if not result["verified"]:
            failures.append(family)
    return {"status": "fail" if failures else "pass", "fonts": fonts,
            "failures": failures}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workdir", required=True, help="port work directory")
    sub = parser.add_subparsers(dest="command", required=True)

    install_parser = sub.add_parser("install", help="copy and verify a font file")
    install_parser.add_argument("--file", required=True)
    install_parser.add_argument("--family", required=True)
    install_parser.add_argument("--style", default="Regular")
    install_parser.add_argument("--name", help="destination filename")
    install_parser.set_defaults(func=install)

    reuse = sub.add_parser("install-from", help="reuse a face from another workdir")
    reuse.add_argument("--source", required=True)
    reuse.add_argument("--family", required=True)
    reuse.add_argument("--style", default="Regular")
    reuse.set_defaults(func=install_from)

    checker = sub.add_parser("check", help="re-verify recorded faces")
    checker.set_defaults(func=check)

    opts = parser.parse_args()
    result = opts.func(opts)
    print(json.dumps(result, indent=2, ensure_ascii=False))
    if result.get("status") == "fail":
        raise SystemExit(1)


if __name__ == "__main__":
    main()
