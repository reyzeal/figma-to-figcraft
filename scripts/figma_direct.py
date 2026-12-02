#!/usr/bin/env python3
"""Call Figma MCP directly, without the raw-response cache.

The attached Figma MCP endpoint handles its own OAuth token refresh. A local
cache adds a second token/auth path and stale entries, so this script fetches
once per call and writes the payload straight to the work directory.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, Tuple

DEFAULT_URL = "https://mcp.figma.com/mcp"
DEFAULT_AUTH_KEY = "mcp__figma|https://mcp.figma.com/mcp"
DEFAULT_AUTH_PATH = Path.home() / ".pi/agent/mcp-auth.json"
PROTOCOL = "2024-11-05"


def load_entry(auth_path: Path, key: str) -> Dict[str, Any]:
    data = json.loads(auth_path.read_text(encoding="utf-8"))
    entry = data.get(key)
    if not entry:
        raise SystemExit(f"no OAuth entry {key!r} in {auth_path}")
    return entry


def refresh_token(entry: Dict[str, Any], auth_path: Path, key: str) -> None:
    meta = entry.get("discovery", {}).get("authorizationServerMetadata", {})
    endpoint = meta.get("token_endpoint")
    if not endpoint:
        raise SystemExit("Figma OAuth token expired and no token_endpoint is available")
    client = entry.get("clientInformation", {})
    body: Dict[str, Any] = {
        "grant_type": "refresh_token",
        "refresh_token": entry["tokens"]["refresh_token"],
        "client_id": client.get("client_id", ""),
    }
    if client.get("client_secret"):
        body["client_secret"] = client["client_secret"]
    request = urllib.request.Request(
        endpoint,
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        tokens = json.loads(response.read().decode())
    entry["tokens"].update(tokens)
    entry["tokensExpireAt"] = int(time.time() * 1000) + int(tokens.get("expires_in", 3600)) * 1000
    data = json.loads(auth_path.read_text(encoding="utf-8"))
    data[key] = entry
    auth_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def access_token(auth_path: Path, key: str) -> str:
    entry = load_entry(auth_path, key)
    if time.time() * 1000 > entry.get("tokensExpireAt", 0) - 60_000:
        refresh_token(entry, auth_path, key)
    return entry["tokens"]["access_token"]


def parse_response(raw: str) -> Dict[str, Any]:
    text = raw.strip()
    lines = text.splitlines()
    start = next((index for index, line in enumerate(lines) if line.startswith("data:")), None)
    if start is not None:
        # Figma's SSE stream continues a data event on following non-prefixed
        # lines; joining only `data:` lines breaks JSON strings split that way.
        chunks = []
        for line in lines[start:]:
            if not line.strip():
                break
            chunks.append(line[5:].lstrip(" ") if line.startswith("data:") else line)
        return json.loads("".join(chunks))
    return json.loads(text)


def post(
    url: str,
    body: Dict[str, Any],
    token: str,
    session: str | None = None,
    retries: int = 3,
    backoff: float = 0.5,
) -> Tuple[Dict[str, Any], str | None]:
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": PROTOCOL,
    }
    if session:
        headers["Mcp-Session-Id"] = session
    request = urllib.request.Request(
        url,
        data=json.dumps(body).encode(),
        headers=headers,
        method="POST",
    )
    last_error: Exception | None = None
    for attempt in range(max(1, retries)):
        try:
            with urllib.request.urlopen(request, timeout=180) as response:
                raw = response.read().decode()
                new_session = response.headers.get("Mcp-Session-Id")
            return parse_response(raw), new_session
        except (json.JSONDecodeError, urllib.error.URLError, OSError) as error:
            last_error = error
            if attempt + 1 < max(1, retries) and backoff > 0:
                time.sleep(backoff * (2 ** attempt))
    raise RuntimeError(f"Figma MCP request failed after {max(1, retries)} attempts: {last_error}")


def call(tool: str, arguments: Dict[str, Any], opts: argparse.Namespace) -> Dict[str, Any]:
    url = os.environ.get("FIGMA_MCP_URL", DEFAULT_URL)
    token = access_token(Path(opts.auth_path).expanduser(), opts.auth_key)
    init, session = post(url, {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": PROTOCOL,
            "capabilities": {},
            "clientInfo": {"name": "figma-to-figcraft", "version": "1.0"},
        },
    }, token)
    if "error" in init:
        raise SystemExit(json.dumps(init["error"]))
    result, _ = post(url, {
        "jsonrpc": "2.0",
        "id": 2,
        "method": "tools/call",
        "params": {
            "name": tool.removeprefix("figma_"),
            "arguments": arguments,
        },
    }, token, session)
    if "error" in result:
        raise SystemExit(json.dumps(result["error"]))
    payload = result["result"]
    if payload.get("isError"):
        raise SystemExit(json.dumps(payload.get("content"), ensure_ascii=False))
    return payload


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tool", required=True, help="MCP tool name, with or without figma_ prefix")
    parser.add_argument("--args", required=True, help="JSON object of tool arguments")
    parser.add_argument("--out", required=True, help="file for concatenated text content")
    parser.add_argument("--image-out", help="optional file for the first image content item")
    parser.add_argument("--auth-path", default=str(DEFAULT_AUTH_PATH))
    parser.add_argument("--auth-key", default=DEFAULT_AUTH_KEY)
    opts = parser.parse_args()

    payload = call(opts.tool, json.loads(opts.args), opts)
    texts = [item.get("text", "") for item in payload.get("content", []) if item.get("type") == "text"]
    out = Path(opts.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(texts), encoding="utf-8")
    images = [item for item in payload.get("content", []) if item.get("type") == "image"]
    if opts.image_out and images:
        data = images[0].get("data") or images[0].get("base64") or ""
        if data:
            image = Path(opts.image_out)
            image.parent.mkdir(parents=True, exist_ok=True)
            image.write_bytes(base64.b64decode(data))
    print(json.dumps({
        "tool": opts.tool,
        "out": str(out),
        "textBytes": len(out.read_bytes()),
        "images": len(images),
        "imageOut": opts.image_out if images else None,
    }, indent=2))


if __name__ == "__main__":
    main()
