#!/usr/bin/env python3
"""Emit a sibling and containment graph from a saved node context."""

import argparse
import json
from pathlib import Path

from node_parents import box_of, flatten, load, subtree_entries


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--context", required=True,
                        help="saved Figma metadata or FigCraft context JSON")
    parser.add_argument("--root-id",
                        help="emit only the graph centred on this parent node")
    parser.add_argument("--tolerance", type=float, default=1.0)
    parser.add_argument("--max-pairs-per-parent", type=int, default=64)
    parser.add_argument("--out", help="write the graph to a JSON file")
    args = parser.parse_args()

    from measurement.relationships import build_relationships

    entries = flatten(load(args.context))
    if args.root_id is not None:
        entries = subtree_entries(entries, str(args.root_id))
    boxes = [box for entry in entries.values() if (box := box_of(entry)) is not None]
    graph = build_relationships(
        boxes,
        tolerance=args.tolerance,
        source="derived-from-bbox",
        max_pairs_per_parent=args.max_pairs_per_parent,
    )
    result = {"rootId": args.root_id, **graph}
    if args.out:
        Path(args.out).write_text(
            json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
