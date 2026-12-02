#!/usr/bin/env python3
"""Aggregate correction-plan metrics to measure iteration cost."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence


def load(path: Path) -> Dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{path}: expected a JSON object")
    return data


def summarize(paths: Iterable[Path]) -> Dict[str, Any]:
    rows: List[Dict[str, Any]] = []
    for path in paths:
        data = load(path)
        metrics = data.get("metrics") or {}
        rows.append({
            "path": str(path),
            "status": data.get("status"),
            "issues": int(metrics.get("issues") or 0),
            "blocked": int(metrics.get("blocked") or 0),
            "iterationsUsed": int(metrics.get("iterationsUsed") or 0),
            "elapsedSeconds": metrics.get("elapsedSeconds"),
        })
    elapsed = [float(row["elapsedSeconds"]) for row in rows
               if row["elapsedSeconds"] is not None]
    return {
        "runs": len(rows),
        "issues": sum(row["issues"] for row in rows),
        "blocked": sum(row["blocked"] for row in rows),
        "iterationsUsed": sum(row["iterationsUsed"] for row in rows),
        "elapsedSeconds": sum(elapsed) if elapsed else None,
        "meanIterationsPerIssue": (
            round(sum(row["iterationsUsed"] for row in rows) /
                  sum(row["issues"] for row in rows), 3)
            if any(row["issues"] for row in rows) else None
        ),
        "rows": rows,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("plans", nargs="+", type=Path,
                        help="correction_plan.py JSON reports")
    parser.add_argument("--out", type=Path)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    result = summarize(args.plans)
    body = json.dumps(result, indent=2) + "\n"
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(body, encoding="utf-8")
    else:
        print(body, end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
