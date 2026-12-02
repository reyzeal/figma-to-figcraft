#!/usr/bin/env python3
"""DEPRECATED: cache raw Figma MCP payloads in a port workdir.

Use ``prebuild.py fetch --workdir DIR --file-key KEY --node-id NODE`` and keep
the responses in ``DIR/raw/`` instead. This script remains only for ports
created before that workflow; it no longer defines current input handling.

The mapping files are the source of truth for a port, but the raw
`figma_get_metadata` / `figma_get_design_context` responses are needed again
when a later correction targets one node. Save that response once with `put`,
then reuse it with `get` until it is stale or explicitly refreshed.

Every call is keyed by fileKey, nodeId, kind and the exact parameters that
change the response. Nothing is inferred from a previous chat message.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

CACHE_DIR = "figma-cache"
INDEX_NAME = "index.json"
ROOT_NODE = "__root__"


def parse_params(value: Optional[str]) -> Dict[str, Any]:
    if not value:
        return {}
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError as exc:
        raise ValueError(f"--params must be a JSON object: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError("--params must be a JSON object")
    return parsed


def key_for(file_key: str, node_id: Optional[str], kind: str, params: Dict[str, Any]) -> Tuple[str, str]:
    node = node_id or ROOT_NODE
    identity = {"fileKey": file_key, "nodeId": node, "kind": kind, "params": params}
    canonical = json.dumps(identity, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return digest[:16], canonical


def index_path(workdir: Path) -> Path:
    return workdir / CACHE_DIR / INDEX_NAME


def load_index(workdir: Path) -> Dict[str, Any]:
    path = index_path(workdir)
    if not path.exists():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(tmp_name, path)
    except BaseException:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def save_index(workdir: Path, index: Dict[str, Any]) -> None:
    atomic_write(index_path(workdir), json.dumps(index, indent=2, sort_keys=True) + "\n")


def payload_path(workdir: Path, cache_key: str) -> Path:
    return workdir / CACHE_DIR / cache_key[:2] / f"{cache_key}.txt"


def parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def evaluate(entry: Optional[Dict[str, Any]], workdir: Path, ttl_hours: float) -> Dict[str, Any]:
    if not entry:
        return {"status": "missing", "hit": False, "reason": "no cached response for these parameters"}
    path = workdir / str(entry.get("path", ""))
    if not path.exists():
        return {"status": "invalid", "hit": False, "reason": "cached payload is missing", "path": str(path)}
    try:
        payload = path.read_text(encoding="utf-8")
    except OSError as exc:
        return {"status": "invalid", "hit": False, "reason": f"cached payload unreadable: {exc}", "path": str(path)}
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    if digest != entry.get("sha256"):
        return {"status": "invalid", "hit": False, "reason": "cached payload hash changed", "path": str(path)}
    try:
        fetched_at = parse_time(str(entry.get("fetchedAt", "")))
    except ValueError:
        return {"status": "invalid", "hit": False, "reason": "cached fetchedAt is invalid", "path": str(path)}
    age = datetime.now(timezone.utc) - fetched_at
    fresh = age <= timedelta(hours=ttl_hours)
    result = {
        "status": "fresh" if fresh else "stale",
        "hit": fresh,
        "ageSeconds": round(max(0.0, age.total_seconds()), 3),
        "fetchedAt": entry.get("fetchedAt"),
        "path": str(path),
        "sha256": digest,
        "bytes": len(payload.encode("utf-8")),
        "fileKey": entry.get("fileKey"),
        "nodeId": entry.get("nodeId"),
        "kind": entry.get("kind"),
        "params": entry.get("params", {}),
    }
    if not fresh:
        result["reason"] = f"cached response is older than {ttl_hours} hours"
    return result


def cmd_put(args: argparse.Namespace) -> Dict[str, Any]:
    params = parse_params(args.params)
    cache_key, canonical = key_for(args.file_key, args.node_id, args.kind, params)
    workdir = Path(args.workdir).expanduser().resolve()
    index = load_index(workdir)
    existing = index.get(cache_key)
    if existing and not args.force:
        state = evaluate(existing, workdir, args.ttl_hours)
        if state["hit"]:
            return {"status": "cached", "hit": True, "cacheKey": cache_key, **state}

    source = Path(args.input)
    payload = source.read_text(encoding="utf-8")
    destination = payload_path(workdir, cache_key)
    atomic_write(destination, payload)
    fetched_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    entry = {
        "fileKey": args.file_key,
        "nodeId": args.node_id or ROOT_NODE,
        "kind": args.kind,
        "params": params,
        "identity": canonical,
        "fetchedAt": fetched_at,
        "sha256": hashlib.sha256(payload.encode("utf-8")).hexdigest(),
        "bytes": len(payload.encode("utf-8")),
        "path": str(destination.relative_to(workdir)),
    }
    index[cache_key] = entry
    save_index(workdir, index)
    return {"status": "stored", "hit": True, "cacheKey": cache_key, **entry}


def cmd_get(args: argparse.Namespace) -> Dict[str, Any]:
    params = parse_params(args.params)
    cache_key, _ = key_for(args.file_key, args.node_id, args.kind, params)
    workdir = Path(args.workdir).expanduser().resolve()
    index = load_index(workdir)
    state = evaluate(index.get(cache_key), workdir, args.ttl_hours)
    state["cacheKey"] = cache_key
    if not state["hit"]:
        return state
    payload = Path(state["path"]).read_text(encoding="utf-8")
    if args.out:
        destination = Path(args.out).expanduser().resolve()
        atomic_write(destination, payload)
        state["out"] = str(destination)
    else:
        sys.stdout.write(payload)
        state["out"] = "stdout"
    return state


def cmd_status(args: argparse.Namespace) -> Dict[str, Any]:
    params = parse_params(args.params)
    cache_key, _ = key_for(args.file_key, args.node_id, args.kind, params)
    workdir = Path(args.workdir).expanduser().resolve()
    index = load_index(workdir)
    state = evaluate(index.get(cache_key), workdir, args.ttl_hours)
    return {"cacheKey": cache_key, **state}


def cmd_list(args: argparse.Namespace) -> Dict[str, Any]:
    workdir = Path(args.workdir).expanduser().resolve()
    index = load_index(workdir)
    entries = []
    for cache_key, entry in index.items():
        state = evaluate(entry, workdir, args.ttl_hours)
        entries.append({"cacheKey": cache_key, **state})
    entries.sort(key=lambda item: str(item.get("fetchedAt", "")), reverse=True)
    return {"workdir": str(workdir), "count": len(entries), "entries": entries}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workdir", required=True)
    sub = parser.add_subparsers(dest="command", required=True)

    put = sub.add_parser("put", help="store a raw Figma tool response")
    put.add_argument("--file-key", required=True)
    put.add_argument("--node-id", help="omit for file-level metadata")
    put.add_argument("--kind", required=True, choices=["metadata", "design-context", "screenshot-meta"])
    put.add_argument("--input", required=True, help="file containing the raw response")
    put.add_argument("--params", help='JSON object of call parameters, e.g. \'{"skillNames":[...]}\'')
    put.add_argument("--ttl-hours", type=float, default=24.0)
    put.add_argument("--force", action="store_true", help="overwrite a fresh entry")
    put.set_defaults(func=cmd_put)

    get = sub.add_parser("get", help="read a fresh cached response")
    get.add_argument("--file-key", required=True)
    get.add_argument("--node-id", help="omit for file-level metadata")
    get.add_argument("--kind", required=True, choices=["metadata", "design-context", "screenshot-meta"])
    get.add_argument("--params", help="JSON object; must match the original call")
    get.add_argument("--ttl-hours", type=float, default=24.0)
    get.add_argument("--out", help="write payload to this file instead of stdout")
    get.set_defaults(func=cmd_get)

    status = sub.add_parser("status", help="check freshness without printing the payload")
    status.add_argument("--file-key", required=True)
    status.add_argument("--node-id", help="omit for file-level metadata")
    status.add_argument("--kind", required=True, choices=["metadata", "design-context", "screenshot-meta"])
    status.add_argument("--params", help="JSON object; must match the original call")
    status.add_argument("--ttl-hours", type=float, default=24.0)
    status.set_defaults(func=cmd_status)

    listing = sub.add_parser("list", help="list all cached responses")
    listing.add_argument("--ttl-hours", type=float, default=24.0)
    listing.set_defaults(func=cmd_list)
    return parser


DEPRECATION = (
    "figma_cache.py is deprecated: use `prebuild.py fetch --workdir DIR "
    "--file-key KEY --node-id NODE` and keep raw responses in DIR/raw/"
)


def main(argv: Optional[list] = None) -> int:
    print(DEPRECATION, file=sys.stderr)
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        result = args.func(args)
    except (OSError, ValueError) as exc:
        print(json.dumps({"status": "error", "error": str(exc)}, indent=2))
        return 1
    if args.command in ("get", "status") and not result.get("hit"):
        print(json.dumps(result, indent=2))
        return 2
    if args.command == "get" and result.get("out") == "stdout":
        return 0
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
