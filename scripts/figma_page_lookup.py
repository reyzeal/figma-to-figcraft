#!/usr/bin/env python3
"""Resolve the Figma page that owns a node id without manual MCP calls.

Usage:
    python3 scripts/figma_page_lookup.py --workdir DIR --node-id 3262:7117 \
        --file-key W1QyFb4xqAwvtc7oTI5jh7 [--session-id UUID]

The script asks Figma for the top-level page list, then searches each page's
metadata (cached under <workdir>/pages) until the node id is found. It writes
figma-page-lookup.json with pageId, pageName and the searched-page count.
"""

import argparse
import json
import os
import re
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import figma_direct

PAGE_LINE = re.compile(r"^-\s+(\d+[:-]\d+):\s+(.*)$")


def normalize(ref):
    return str(ref).replace("-", ":")


def text_of(payload):
    return "\n".join(item.get("text", "") for item in payload.get("content", [])
                     if item.get("type") == "text")


def metadata(opts, args):
    payload = figma_direct.call("get_metadata", args, opts)
    return text_of(payload)


def pages_from(text):
    pages = []
    for line in text.splitlines():
        match = PAGE_LINE.match(line)
        if match:
            pages.append({"id": normalize(match.group(1)), "name": match.group(2).strip()})
    return pages


def has_node(text, node_id):
    return bool(re.search(r'id=["\']' + re.escape(node_id) + r'["\']', text))


def fetch_page(page, file_key, session_id, opts, cache):
    path = cache / (page["id"].replace(":", "-") + ".txt")
    if path.is_file():
        return page, path.read_text(encoding="utf-8"), path
    text = metadata(opts, {"fileKey": file_key, "sessionId": session_id,
                           "nodeId": page["id"]})
    path.write_text(text, encoding="utf-8")
    return page, text, path


def build(workdir, node_id, file_key, session_id, opts, page_id=None, workers=4):
    node_id = normalize(node_id)
    cache = Path(workdir) / "pages"
    cache.mkdir(parents=True, exist_ok=True)
    root_text = metadata(opts, {"fileKey": file_key, "sessionId": session_id})
    pages = pages_from(root_text)
    if not pages:
        raise ValueError("file metadata did not contain a top-level page list")
    if page_id:
        pages = [page for page in pages if page["id"] == normalize(page_id)]
        if not pages:
            raise ValueError(f"page id not found in file metadata: {page_id}")
    pending = []
    for index, page in enumerate(pages):
        path = cache / (page["id"].replace(":", "-") + ".txt")
        if not path.is_file():
            pending.append(page)
            continue
        page_text = path.read_text(encoding="utf-8")
        if has_node(page_text, node_id):
            return {"status": "pass", "nodeId": node_id, "fileKey": file_key,
                    "pageId": page["id"], "pageName": page["name"],
                    "searchedPages": [item["id"] for item in pages[:index + 1]],
                    "cachedAt": str(path)}

    found_page = None
    found_path = None
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futures = {pool.submit(fetch_page, page, file_key, session_id, opts, cache): page
                   for page in pending}
        for future in as_completed(futures):
            page, page_text, path = future.result()
            if has_node(page_text, node_id):
                found_page = page
                found_path = path
                for other in futures:
                    other.cancel()
                break

    if found_page is not None:
        index = next(index for index, page in enumerate(pages) if page["id"] == found_page["id"])
        return {"status": "pass", "nodeId": node_id, "fileKey": file_key,
                "pageId": found_page["id"], "pageName": found_page["name"],
                "searchedPages": [page["id"] for page in pages[:index + 1]],
                "cachedAt": str(found_path)}
    return {"status": "fail", "nodeId": node_id, "fileKey": file_key,
            "pageId": None, "pageName": None,
            "searchedPages": [page["id"] for page in pages],
            "error": "node id was not found in any searched page"}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workdir", required=True)
    parser.add_argument("--node-id", required=True)
    parser.add_argument("--file-key", required=True)
    parser.add_argument("--session-id", help="defaults to <workdir>/raw/session.txt")
    parser.add_argument("--page-id", help="search only this page")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--auth-path", default=figma_direct.DEFAULT_AUTH_PATH)
    parser.add_argument("--auth-key", default=figma_direct.DEFAULT_AUTH_KEY)
    parser.add_argument("--out", help="report path (default <workdir>/figma-page-lookup.json)")
    args = parser.parse_args(argv)
    session_id = args.session_id
    if not session_id:
        path = Path(args.workdir) / "raw/session.txt"
        if not path.is_file():
            print(json.dumps({"status": "fail", "error": f"missing {path}; pass --session-id"}))
            return 1
        session_id = json.loads(path.read_text(encoding="utf-8"))["sessionId"]
    auth_path = Path(args.auth_path).expanduser()
    figma_direct.access_token(auth_path, args.auth_key)
    opts = argparse.Namespace(auth_path=auth_path, auth_key=args.auth_key)
    try:
        report = build(args.workdir, args.node_id, args.file_key, session_id, opts,
                       args.page_id, args.workers)
    except (OSError, ValueError, SystemExit, RuntimeError) as error:
        print(json.dumps({"status": "fail", "error": str(error)}))
        return 1
    out = args.out or os.path.join(args.workdir, "figma-page-lookup.json")
    Path(out).write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps(report))
    return 0 if report["status"] == "pass" else 1


if __name__ == "__main__":
    sys.exit(main())
