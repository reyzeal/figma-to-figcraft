#!/usr/bin/env python3
"""Detect component/instance intent from Figma metadata without inline code.

Usage:
    python3 scripts/component_intent.py --workdir DIR [--metadata FILE]

Writes component-intent.json with a per-node kind (instance, component, frame,
text, vector, ...) and reuse candidates from repeated names/geometry. Figma's
metadata XML is the source of truth for the frame/instance distinction; design
context virtual refs are canonicalized before they are counted.
"""

import argparse
import json
import os
import re
import sys
from collections import Counter, defaultdict

def canonical_ref(ref):
    value = str(ref)
    return value[1:] if re.match(r"^I\d+:\d+;", value) else value


TAG = re.compile(r"<(frame|instance|component|text|vector|group|rectangle|ellipse|polygon|"
                 r"star|boolean|line)\b([^>]*)>", re.IGNORECASE)
ATTR = re.compile(r'([\w:-]+)="([^"]*)"')


def parse_metadata(text):
    nodes = {}
    for match in TAG.finditer(text):
        attrs = {key: value for key, value in ATTR.findall(match.group(2))}
        node_id = canonical_ref(attrs.get("id", ""))
        if not node_id:
            continue
        attrs["id"] = node_id
        nodes[node_id] = {"kind": match.group(1).lower(), "name": attrs.get("name", ""),
                          "geometry": {key: float(attrs[key]) for key in ("x", "y", "width", "height")
                                       if key in attrs and attrs[key] not in ("", "null")},
                          "componentId": attrs.get("component-id") or attrs.get("componentId")}
    return nodes


def detect(nodes, plan=None):
    report = {}
    names = defaultdict(list)
    for ref, entry in nodes.items():
        geometry = entry.get("geometry") or {}
        size = (geometry.get("width"), geometry.get("height"))
        names[(entry.get("name", ""), size)].append(ref)
        report[ref] = {**entry, "reuseCandidates": []}
    for (name, size), refs in names.items():
        if len(refs) >= 3 and name:
            for ref in refs:
                report[ref]["reuseCandidates"] = [other for other in refs if other != ref]
    if plan:
        plan_nodes = plan.get("nodes", {}) if isinstance(plan, dict) else {}
        for ref in plan_nodes:
            canonical = canonical_ref(ref)
            if canonical not in report:
                report[canonical] = {"kind": "unknown", "name": plan_nodes[ref].get("name", ""),
                                     "geometry": plan_nodes[ref].get("geometry", {}),
                                     "componentId": None, "reuseCandidates": []}
    return report


def summary(report):
    counts = Counter(entry["kind"] for entry in report.values())
    return {
        "nodes": len(report),
        "byKind": dict(sorted(counts.items())),
        "instances": [ref for ref, entry in report.items() if entry["kind"] == "instance"],
        "components": [ref for ref, entry in report.items() if entry["kind"] == "component"],
        "reuseCandidates": sum(1 for entry in report.values() if entry["reuseCandidates"]),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workdir", required=True)
    parser.add_argument("--metadata")
    parser.add_argument("--out", help="report path (default <workdir>/component-intent.json)")
    args = parser.parse_args(argv)
    metadata = args.metadata or os.path.join(args.workdir, "raw/metadata.txt")
    plan_path = os.path.join(args.workdir, "figcraft-plan.json")
    try:
        with open(metadata, encoding="utf-8") as handle:
            nodes = parse_metadata(handle.read())
        plan = None
        if os.path.isfile(plan_path):
            with open(plan_path, encoding="utf-8") as handle:
                plan = json.load(handle)
        report = detect(nodes, plan)
        payload = {"status": "pass", "summary": summary(report), "nodes": report}
    except (OSError, ValueError) as error:
        print(json.dumps({"status": "fail", "error": str(error)}))
        return 1
    out = args.out or os.path.join(args.workdir, "component-intent.json")
    with open(out, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2, sort_keys=True)
        handle.write("\n")
    print(json.dumps({"status": "pass", "out": out, **payload["summary"]}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
