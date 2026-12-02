#!/usr/bin/env python3
"""Minimal line-delimited JSON-RPC client for `figcraft-cli mcp`.

Defaults to the attached desktop app on port 7979. Override with:

    FIGCRAFT_CLI=/path/to/figcraft-cli
    FIGCRAFT_CONTROL_PORT=7979
"""

import json
import os
import subprocess


class Client:
    def __init__(self, port=None, client_name="figma-to-figcraft"):
        cli = os.environ.get("FIGCRAFT_CLI", "/usr/bin/figcraft-cli")
        port = port or os.environ.get("FIGCRAFT_CONTROL_PORT", "7979")
        self.proc = subprocess.Popen(
            [cli, "mcp", "--attach", str(port)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        self.id = 0
        self.call("initialize", {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": client_name, "version": "1.0"},
        })

    def call(self, method, params):
        self.id += 1
        msg = {"jsonrpc": "2.0", "id": self.id, "method": method, "params": params}
        self.proc.stdin.write(json.dumps(msg) + "\n")
        self.proc.stdin.flush()
        while True:
            line = self.proc.stdout.readline()
            if not line:
                raise RuntimeError("MCP process closed stdout: " + self.proc.stderr.read())
            data = json.loads(line)
            if data.get("id") == self.id:
                if "error" in data:
                    raise RuntimeError(json.dumps(data["error"]))
                return data.get("result")

    def tool(self, name, args):
        result = self.call("tools/call", {"name": name, "arguments": args})
        if result.get("isError"):
            raise RuntimeError(json.dumps(result.get("content")))
        texts = [c.get("text", "") for c in result.get("content", [])
                 if c.get("type") == "text"]
        payload = "\n".join(texts)
        try:
            return json.loads(payload)
        except (TypeError, ValueError):
            return payload

    def close(self):
        self.proc.stdin.close()
        self.proc.terminate()
        self.proc.wait(timeout=5)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
