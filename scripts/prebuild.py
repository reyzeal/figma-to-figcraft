#!/usr/bin/env python3
"""Deterministic prebuild steps for a Figma-to-FigCraft port.

The LLM supplies the source URL and target ids; this script performs the
repeatable data preparation that used to be re-invented per port:

  fetch            direct Figma MCP calls, no raw-response cache
  map              metadata + design context -> figma-map.json
  plan             figma-map.json -> figcraft-plan.json, text-fit repair
  link             duplicate map / state -> plan ids and validation id map
  validate-inputs  scoped contexts, component id map, spec and golden case

Run `prebuild.py <subcommand> --help` for the exact arguments.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import subprocess
import sys
import urllib.request
from pathlib import Path
from typing import Any, Dict, Iterable, List, Tuple
from xml.etree import ElementTree as ET

SCRIPTS = Path(__file__).resolve().parent


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")


def run(argv: List[str], cwd: Path | None = None, check: bool = True) -> str:
    result = subprocess.run(argv, cwd=str(cwd) if cwd else None, text=True,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    if check and result.returncode != 0:
        raise SystemExit(f"command failed ({result.returncode}): {' '.join(argv)}\n{result.stdout}")
    return result.stdout


def python_script(name: str, *args: str) -> List[str]:
    return [sys.executable, str(SCRIPTS / name), *args]


# ---------------------------------------------------------------------------
# fetch — direct Figma MCP calls, no cache
# ---------------------------------------------------------------------------

def figma_call(workdir: Path, tool: str, arguments: Dict[str, Any], out: Path,
               image_out: Path | None = None) -> None:
    argv = python_script("figma_direct.py", "--tool", tool, "--args", json.dumps(arguments),
                         "--out", str(out))
    if image_out:
        argv += ["--image-out", str(image_out)]
    run(argv, workdir)


def download_screenshot(screenshot_text: Path, destination: Path) -> None:
    """Figma returns a short-lived image_url; fetch it immediately."""
    for line in screenshot_text.read_text(encoding="utf-8").splitlines():
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            continue
        url = value.get("image_url") if isinstance(value, dict) else None
        if url:
            # The asset endpoint returns 202 with an empty body unless the
            # caller looks like the documented curl client.
            request = urllib.request.Request(url, headers={"User-Agent": "curl/8.0"})
            with urllib.request.urlopen(request, timeout=60) as response:
                payload = response.read()
            if not payload:
                raise SystemExit(f"empty screenshot bytes from {url}")
            destination.write_bytes(payload)
            return
    raise SystemExit(f"no image_url in {screenshot_text}")


def screenshot_request(node: str, session: str, file_key: str,
                       target_width: float | None) -> dict:
    """Ask for a screenshot wide enough to compare 1:1 with the export.

    Without `maxDimension`, Figma caps the image at 1024 px on its long edge.
    The FigCraft export always uses the design's own width, so a 1280 px frame
    came back as a 1024 px reference and every verify step compared two
    different scales. `maxDimension` is the longest edge, so a taller-than-wide
    frame needs the frame height for the comparison to stay 1:1.
    """
    request = {"nodeId": node, "sessionId": session, "fileKey": file_key}
    if target_width:
        request["maxDimension"] = int(round(float(target_width)))
    return request


def session_id_from(text: str) -> str:
    try:
        value = json.loads(text)
        if isinstance(value, dict):
            for key in ("sessionId", "session_id", "id"):
                if value.get(key):
                    return str(value[key])
    except json.JSONDecodeError:
        pass
    match = re.search(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", text)
    if not match:
        raise SystemExit("could not read Figma session id from create_session response")
    return match.group(0)


def cmd_fetch(opts: argparse.Namespace) -> None:
    workdir = Path(opts.workdir).resolve()
    raw = workdir / "raw"
    raw.mkdir(parents=True, exist_ok=True)
    session_out = raw / "session.txt"
    if opts.session_id:
        session = opts.session_id
        write_json(session_out, {"sessionId": session})
    else:
        figma_call(workdir, "create_session", {
            "fileKey": opts.file_key,
            "description": opts.description,
        }, session_out)
        session = session_id_from(session_out.read_text(encoding="utf-8"))
    node = opts.node_id.replace("-", ":")
    figma_call(workdir, "get_metadata", {"nodeId": node, "sessionId": session,
                                          "fileKey": opts.file_key},
               raw / "metadata.txt")
    context_args = {
        "nodeId": node,
        "sessionId": session,
        "fileKey": opts.file_key,
        "skillNames": "resource:figma-design-to-code",
        "clientLanguages": "typescript",
        "clientFrameworks": "react",
    }
    figma_call(workdir, "get_design_context", context_args, raw / "design-context.txt")
    figma_call(workdir, "get_screenshot",
               screenshot_request(node, session, opts.file_key, opts.target_width),
               raw / "screenshot.txt")
    download_screenshot(raw / "screenshot.txt", workdir / "reference.png")
    write_json(raw / "fetch.json", {
        "fileKey": opts.file_key, "nodeId": node, "sessionId": session,
        "density": opts.density, "targetWidth": opts.target_width,
    })
    print(json.dumps({"sessionId": session, "raw": str(raw)}, indent=2))


# ---------------------------------------------------------------------------
# map — metadata + design context -> figma-map.json
# ---------------------------------------------------------------------------

def unescape(text: str) -> str:
    return text.replace("&gt;", ">").replace("&lt;", "<").replace("&quot;", '"').replace("&#39;", "'").replace("&amp;", "&")


def number(value: str | None) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except ValueError:
        return None


_VIRTUAL_INSTANCE_ID = re.compile(r"^I(\d+:\d+;.*)$")


def canonical_ref(value: object) -> str:
    """Use one id for a virtual instance child in both map and plan.

    Figma's design context prefixes instance sublayers with ``I`` while the
    hand-checked plan uses the bare ``node:child`` ref. Keeping both spellings
    makes every instance text node look missing to recheck.
    """
    text = str(value)
    match = _VIRTUAL_INSTANCE_ID.match(text)
    return match.group(1) if match else text


def class_props(class_name: str) -> Dict[str, Any]:
    props: Dict[str, Any] = {}
    family = re.search(r"font-\[family-name:var\(--family\\?/[^,]+,'([^']+)'\)\]", class_name)
    if family:
        name, _, style = family.group(1).partition(":")
        props["fontFamily"] = name.replace("_", " ")
        props["fontStyle"] = style.replace("_", " ") or "Regular"
    weight = re.search(r"font-\[var\(--weight\\?/[^,]+,(\d+)\)\]", class_name)
    if weight:
        props["fontWeight"] = int(weight.group(1))
    size = re.search(r"text-\[length:var\(--size\\?/[^,]+,(\d+(?:\.\d+)?)px\)\]", class_name)
    size = size or re.search(r"text-\[(\d+(?:\.\d+)?)px\]", class_name)
    if size:
        props["fontSize"] = float(size.group(1))
    leading = re.search(r"leading-\[var\(--leading\\?/[^,]+,(\d+(?:\.\d+)?)px\)\]", class_name)
    leading = leading or re.search(r"leading-\[(\d+(?:\.\d+)?)px\]", class_name)
    if leading:
        props["lineHeight"] = leading.group(1)
    tracking = re.search(r"tracking-\[var\(--tracking\\?/[^,]+,(-?\d+(?:\.\d+)?)px\)\]", class_name)
    if tracking:
        props["letterSpacing"] = tracking.group(1)
    fg = re.search(r"text-\[color:var\(--[^,]+,([^)]+)\)\]", class_name)
    fg = fg or re.search(r"text-\[#([0-9a-fA-F]{3,8})\]", class_name)
    bg = re.search(r"bg-\[var\(--[^,]+,([^)]+)\)\]", class_name)
    bg = bg or re.search(r"bg-\[#([0-9a-fA-F]{3,8})\]", class_name)
    color_value = (fg or bg).group(1).lstrip("#") if fg or bg else ""
    named = {"white": "#FFFFFF", "black": "#000000", "transparent": None}
    color = named.get(color_value.lower(), None)
    if color is None and re.fullmatch(r"[0-9a-fA-F]{3,8}", color_value):
        color = "#" + color_value.upper()
    if color:
        props["fills"] = [{"type": "solid", "color": color}]
        if fg:
            props["_inheritedTextColor"] = True
    width = re.search(r"(?:^|\s)w-\[(\d+(?:\.\d+)?)px\]", class_name)
    height = re.search(r"(?:^|\s)h-\[(\d+(?:\.\d+)?)px\]", class_name)
    box = re.search(r"(?:^|\s)size-\[(\d+(?:\.\d+)?)px\]", class_name)
    geometry: Dict[str, float] = {}
    if width:
        geometry["width"] = float(width.group(1))
    if height:
        geometry["height"] = float(height.group(1))
    if box:
        geometry.setdefault("width", float(box.group(1)))
        geometry.setdefault("height", float(box.group(1)))
    if re.search(r"\binset-0\b", class_name):
        props["_insetFull"] = True
        geometry.setdefault("x", 0.0)
        geometry.setdefault("y", 0.0)
    if geometry:
        props["_geometry"] = geometry
    radius = re.search(r"rounded-\[var\(--rounded\\?full,(\d+)px\)\]", class_name)
    radius = radius or re.search(r"rounded-\[(\d+)px\]", class_name)
    if radius:
        props["cornerRadius"] = float(radius.group(1))
    elif "rounded-full" in class_name:
        props["cornerRadius"] = 9999
    border = re.search(r"border-\[var\(--[^,]+,#([0-9a-fA-F]{3,8})\)\]", class_name)
    border = border or re.search(r"border-\[#([0-9a-fA-F]{3,8})\]", class_name)
    if border or "border" in class_name.split():
        color = "#" + border.group(1).upper() if border else "#E5E5E5"
        props["strokes"] = [{"type": "solid", "color": color}]
        props["strokeWeight"] = 1
    opacity = re.search(r"opacity-(\d+)", class_name)
    if opacity:
        props["opacity"] = int(opacity.group(1)) / 100.0
    return props


def parse_metadata(text: str, node_id: str) -> Tuple[Dict[str, Any], str]:
    start = text.find(f'<frame id="{node_id}"')
    if start < 0:
        start = text.find(f'<instance id="{node_id}"')
    if start < 0:
        raise SystemExit(f"metadata does not contain node {node_id}")
    end = text.find("IMPORTANT:", start)
    xml = unescape(text[start:end if end > 0 else None]).strip()
    tree = ET.fromstring(xml)
    nodes: Dict[str, Dict[str, Any]] = {}

    def walk(element: ET.Element, parent: str | None) -> None:
        raw_id = element.attrib.get("id")
        if not raw_id or element.attrib.get("hidden") == "true":
            return
        nid = canonical_ref(raw_id)
        geometry = {key: float(element.attrib[key]) for key in ("x", "y", "width", "height")
                    if key in element.attrib}
        parent_geometry = nodes[parent]["geometry"] if parent and parent in nodes else {}
        entry = {
            "name": element.attrib.get("name", ""),
            "parent": parent,
            "geometry": geometry,
            "offset": {
                "x": geometry.get("x", 0) - parent_geometry.get("x", 0),
                "y": geometry.get("y", 0) - parent_geometry.get("y", 0),
            },
            "properties": {},
            "text": None,
            "assets": [],
        }
        nodes[nid] = entry
        for child in element:
            walk(child, nid)

    walk(tree, None)
    return nodes, tree.attrib.get("name", "")


def parse_component_definitions(source: str) -> Dict[str, Dict[str, Any]]:
    exported = re.search(r"export\s+default\s+function|export\s+default\s+", source)
    prefix = source[:exported.start()] if exported else source
    definitions: Dict[str, Dict[str, Any]] = {}

    for match in re.finditer(r"\bfunction\s+([A-Z]\w*)\s*\([^)]*\)\s*\{", prefix):
        name = match.group(1)
        depth = 1
        index = match.end()
        while index < len(prefix) and depth:
            if prefix[index] == "{":
                depth += 1
            elif prefix[index] == "}":
                depth -= 1
            index += 1
        body = prefix[match.end():index - 1]
        body = re.sub(r"\{showBadge\s*&&\s*\(.*?\)\}", "", body, flags=re.S)
        nodes: Dict[str, Dict[str, Any]] = {}
        stack: List[Tuple[str, str]] = []

        def parent_id() -> str | None:
            for _, value in reversed(stack):
                if not value.startswith("__"):
                    return value
            return None

        for tag_index, tag_match in enumerate(
                re.finditer(r"<(/?)([A-Za-z][\w.-]*)([^>]*?)(/?)>", body)):
            closing, tag, attrs, self_closing = tag_match.groups()
            nid = re.search(r'data-node-id="([^"]+)"', attrs)
            data_name = re.search(r'data-name="([^"]*)"', attrs)
            class_name = re.search(r'className="([^"]*)"', attrs)
            props = class_props(class_name.group(1)) if class_name else {}
            if closing:
                explicit = canonical_ref(unescape(nid.group(1))) if nid else None
                for stack_index in range(len(stack) - 1, -1, -1):
                    stack_tag, stack_id = stack[stack_index]
                    if (explicit and stack_id == explicit) or (not explicit and stack_tag == tag):
                        del stack[stack_index:]
                        break
                else:
                    if stack:
                        stack.pop()
                continue
            local_id = canonical_ref(unescape(nid.group(1))) if nid else f"__def_{name}_{tag_index}"
            geometry = props.pop("_geometry", {})
            inherited = props.pop("_inheritedTextColor", False)
            parent = parent_id() or None
            entry = nodes.setdefault(local_id, {
                "name": unescape(data_name.group(1)) if data_name else "",
                "parent": parent,
                "geometry": dict(geometry),
                "offset": {},
                "properties": dict(props),
                "text": None,
                "assets": [],
            })
            entry["geometry"].update(geometry)
            entry["properties"].update(props)
            if inherited:
                entry["properties"]["_inheritedTextColor"] = True
            entry["assets"].extend(re.findall(r"src=\{(img\w+)\}", attrs))
            if not self_closing and (nid or data_name):
                stack.append((tag, local_id))
        root = next((ref for ref, node in nodes.items() if not node["parent"]), None)
        if root:
            definitions[name] = {"name": name, "nodes": nodes, "root": root}
    return definitions


def parse_design_context(text: str, metadata: Dict[str, Dict[str, Any]] | None = None) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, str], Dict[str, List[str]]]:
    """Return rendered instance children, asset constants and node->asset refs.

    Component functions at the top of a design context describe library
    definitions. Their instances in the exported tree are expanded with
    instance-specific refs so nested assets such as avatars are mapped.
    """
    assets = {name: url for name, url in re.findall(r'const (img\w+)\s*=\s*"([^"]+)"', text)}
    exported = re.search(r"export\s+default\s+function|export\s+default\s+", text)
    if not exported:
        raise SystemExit("design context has no rendered export default tree; cannot map instance children")
    definitions = parse_component_definitions(text)
    metadata = metadata or {}
    text = text[exported.start():]
    nodes: Dict[str, Dict[str, Any]] = {}
    parent_stack: Dict[str, str] = {}
    stack: List[Tuple[str, str]] = []
    asset_refs: Dict[str, List[str]] = {}

    def parent_id() -> str | None:
        for _, value in reversed(stack):
            if not value.startswith("__"):
                return value
        return None

    def component_id(parent: str | None, tag: str, start: int) -> str:
        return f"{parent or 'root'}__{tag}__{start}"

    def normalize_name(value: str) -> str:
        return re.sub(r"[^a-z0-9]", "", value.lower())

    def metadata_geometry(parent: str | None, tag: str, definition_name: str) -> Dict[str, float]:
        names = {normalize_name(tag), normalize_name(definition_name)}
        for ref, entry in metadata.items():
            if entry.get("parent") != parent:
                continue
            if normalize_name(entry.get("name", "")) in names and entry.get("geometry"):
                return dict(entry["geometry"])
        return {}

    def add_component_instance(tag: str, attrs: str, start: int) -> str | None:
        definition = definitions.get(tag)
        if not definition:
            return None
        parent = parent_id() or ""
        ref = component_id(parent or None, tag, start)
        class_name = re.search(r'className="([^"]*)"', attrs)
        instance_props = class_props(class_name.group(1)) if class_name else {}
        geometry = metadata_geometry(parent, tag, definition.get("name", tag))
        if not geometry:
            geometry = instance_props.pop("_geometry", {})
        inherited = instance_props.pop("_inheritedTextColor", False)
        nodes[ref] = {
            "name": definition.get("name", tag),
            "parent": parent or None,
            "geometry": dict(geometry),
            "offset": {},
            "properties": instance_props,
            "text": None,
            "assets": [],
        }
        if inherited:
            nodes[ref]["properties"]["_inheritedTextColor"] = True
        for template_ref, template in definition["nodes"].items():
            clone_ref = ref if template_ref == definition["root"] else f"{ref}__{template_ref}"
            clone_parent = parent if template_ref == definition["root"] else (
                ref if template.get("parent") == definition["root"]
                else f"{ref}__{template.get('parent')}")
            clone = {
                "name": template.get("name", ""),
                "parent": clone_parent,
                "geometry": dict(template.get("geometry") or {}),
                "offset": dict(template.get("offset") or {}),
                "properties": dict(template.get("properties") or {}),
                "text": template.get("text"),
                "assets": list(template.get("assets") or []),
            }
            if template_ref == definition["root"]:
                instance = nodes[ref]
                for key, value in (instance.get("geometry") or {}).items():
                    clone["geometry"].setdefault(key, value)
                clone["properties"] = {**instance.get("properties", {}), **clone["properties"]}
            nodes[clone_ref] = clone
            for asset_name in template.get("assets") or []:
                refs = asset_refs.setdefault(asset_name, [])
                if clone_ref not in refs:
                    refs.append(clone_ref)
        return ref

    for match in re.finditer(r"<(/?)([A-Za-z][\w.-]*)([^>]*?)(/?)>", text):
        closing, tag, attrs, self_closing = match.groups()
        nid = re.search(r'data-node-id="([^"]+)"', attrs)
        class_name = re.search(r'className="([^"]*)"', attrs)
        props = class_props(class_name.group(1)) if class_name else {}
        if tag in definitions and not closing and not nid:
            add_component_instance(tag, attrs, match.start())
            continue
        if closing:
            explicit = canonical_ref(unescape(nid.group(1))) if nid else None
            for index in range(len(stack) - 1, -1, -1):
                stack_tag, stack_id = stack[index]
                if (explicit and stack_id == explicit) or (not explicit and stack_tag == tag):
                    del stack[index:]
                    break
            else:
                if stack:
                    stack.pop()
            continue
        if nid:
            node_id = canonical_ref(unescape(nid.group(1)))
            parent_stack[node_id] = parent_id() or ""
            geometry = props.pop("_geometry", {})
            entry = nodes.setdefault(node_id, {
                "name": "",
                "parent": parent_stack[node_id] or None,
                "geometry": geometry,
                "offset": {},
                "properties": props,
                "text": None,
                "assets": [],
            })
            entry["geometry"].update(geometry)
            entry["properties"].update(props)
        if not self_closing and (nid or re.search(r'data-name="', attrs)):
            stack.append((tag, canonical_ref(unescape(nid.group(1))) if nid
                          else f"__{tag}_{match.start()}"))

    for match in re.finditer(r'src=\{(img\w+)\}', text):
        prefix = text[:match.start()]
        ids = re.findall(r'data-node-id="([^"]+)"', prefix)
        if ids:
            refs = asset_refs.setdefault(match.group(1), [])
            ref = canonical_ref(ids[-1])
            if ref not in refs:
                refs.append(ref)

    text_pattern = re.compile(
        r"<(p|span|div)([^>]*data-node-id=\"([^\"]+)\"[^>]*)>([^<>]+)</\1>")
    for _tag, attrs, node_id, inner in text_pattern.findall(text):
        chars = unescape(inner).strip()
        if not chars:
            continue
        ref = canonical_ref(node_id)
        props = class_props(re.search(r'className="([^"]*)"', attrs).group(1)
                            if re.search(r'className="([^"]*)"', attrs) else "")
        geometry = props.pop("_geometry", {})
        entry = nodes.setdefault(ref, {
            "name": chars[:40],
            "parent": parent_stack.get(ref) or None,
            "geometry": geometry,
            "offset": {},
            "properties": {},
            "text": None,
            "assets": [],
        })
        entry["text"] = chars
        entry["name"] = entry["name"] or chars[:40]
        entry["properties"].update(props)
        entry["properties"]["characters"] = chars
        entry["properties"].setdefault("fontFamily", "Inter")
        entry["properties"].setdefault("fontSize", 14)
        entry["properties"].setdefault("fontStyle", "Regular")
        entry["properties"].setdefault("lineHeight", "20")
        entry["properties"].setdefault("letterSpacing", "0")
        entry["properties"]["textAutoResize"] = "none"
        if geometry:
            entry["geometry"].update(geometry)
    assets = {name: url for name, url in assets.items() if name in asset_refs}
    return nodes, assets, asset_refs


def cmd_map(opts: argparse.Namespace) -> None:
    workdir = Path(opts.workdir).resolve()
    target = workdir / "figma-map.json"
    if target.exists() and not opts.force:
        raise SystemExit(
            f"{opts.command}: {target} already exists; "
            "review it or pass --force to regenerate"
        )
    info_path = workdir / "raw/fetch.json"
    info = read_json(info_path) if info_path.exists() else {}
    node_id = opts.node_id or info.get("nodeId") or ""
    if not node_id:
        raise SystemExit("map: pass --node-id or run fetch first")
    node_id = node_id.replace("-", ":")
    metadata_path = Path(opts.metadata) if opts.metadata else workdir / "raw/metadata.txt"
    context_path = Path(opts.design_context) if opts.design_context else workdir / "raw/design-context.txt"
    nodes, root_name = parse_metadata(metadata_path.read_text(encoding="utf-8"), node_id)
    virtual, assets, asset_refs = parse_design_context(
        context_path.read_text(encoding="utf-8"), nodes)
    for nid, entry in virtual.items():
        if nid in nodes:
            existing = nodes[nid]
            existing["properties"].update({k: v for k, v in entry["properties"].items()
                                           if k not in existing["properties"]})
            if entry.get("text"):
                existing["text"] = entry["text"]
            # Metadata is authoritative: design-context classes and measure_text()
            # may add missing fields but must not replace Figma's explicit box.
            for key, value in (entry.get("geometry") or {}).items():
                existing["geometry"].setdefault(key, value)
        else:
            parent = entry.get("parent")
            nodes[nid] = {
                "name": entry.get("name") or "Text",
                "parent": parent if parent and parent in nodes else None,
                "geometry": entry.get("geometry") or {},
                "offset": {"x": 0.0, "y": 0.0},
                "properties": entry.get("properties") or {},
                "text": entry.get("text"),
                "assets": [],
            }
    for name, refs in asset_refs.items():
        if name not in assets:
            continue
        for ref in refs:
            if ref in nodes and name not in nodes[ref]["assets"]:
                nodes[ref]["assets"].append(name)
    # Instance sublayer text has no explicit box in get_metadata. Derive a
    # conservative box from the resolved font advance so text_fit can check it.
    for entry in nodes.values():
        if not entry.get("text") or entry.get("geometry", {}).get("width"):
            continue
        props = entry.get("properties") or {}
        if props.get("fontSize") is None:
            continue
        advance = measure_text(workdir, entry["text"], props)
        entry.setdefault("geometry", {})["width"] = math.ceil(advance + 4)
        entry["geometry"].setdefault("height", float(props.get("lineHeight") or 20))
    asset_records = {}
    for name, url in assets.items():
        filename = url.rsplit("/", 1)[-1]
        for ref in asset_refs.get(name, []):
            asset_records[f"{name}@{ref}"] = {
                "url": url,
                "nodeRef": ref,
                "filename": filename,
                "mediaType": "image/png" if filename.lower().endswith(".png") else "image/svg+xml",
            }
    for nid, node in nodes.items():
        props = node.get("properties") or {}
        if not props.get("_insetFull"):
            continue
        parent_geometry = nodes.get(str(node.get("parentRef") or ""), {}).get("geometry") or {}
        geometry = node.setdefault("geometry", {})
        geometry.setdefault("x", 0.0)
        geometry.setdefault("y", 0.0)
        resolved = True
        for axis in ("width", "height"):
            if geometry.get(axis) is None and parent_geometry.get(axis) is not None:
                geometry[axis] = float(parent_geometry[axis])
            if geometry.get(axis) is None:
                resolved = False
        if resolved:
            props.pop("_insetFull", None)
    # The metadata root carries its page offset; children are already relative
    # to their parent. Normalize only the root, never subtract its y from all
    # descendants.
    root_geometry = nodes[node_id].setdefault("geometry", {})
    root_geometry["y"] = 0
    root_geometry.setdefault("x", 0)
    for entry in nodes.values():
        parent = entry.get("parent")
        parent_geometry = nodes.get(parent, {}).get("geometry", {}) if parent else {}
        geometry = entry.get("geometry") or {}
        entry["offset"] = {
            "x": float(geometry.get("x", 0)) - float(parent_geometry.get("x", 0)),
            "y": float(geometry.get("y", 0)) - float(parent_geometry.get("y", 0)),
        }
        entry["properties"].pop("_geometry", None)
    mapping = read_json(target) if target.exists() else {}
    if not isinstance(mapping, dict):
        mapping = {}
    for key in ("source", "files", "nodes", "assets"):
        if not isinstance(mapping.get(key), dict):
            mapping[key] = {}
    mapping["version"] = 1
    mapping["source"].update({
        "fileKey": opts.file_key or info.get("fileKey", ""),
        "nodeId": node_id,
        "sessionId": opts.session_id or info.get("sessionId", ""),
        "name": root_name,
    })
    mapping["files"] = {"reference": "reference.png", "assetMap": "asset-map.json"}
    mapping["nodes"] = nodes
    mapping["assets"] = asset_records
    mapping["density"] = opts.density
    mapping["targetWidth"] = opts.target_width
    mapping["mode"] = opts.mode
    write_json(workdir / "figma-map.json", mapping)
    run(python_script("port_files.py", "--workdir", str(workdir), "download"), workdir)
    print(json.dumps({"nodes": len(nodes), "assets": len(asset_records),
                      "textNodes": sum(1 for n in nodes.values() if n.get("text"))}, indent=2))


# ---------------------------------------------------------------------------
# plan — figma-map.json -> figcraft-plan.json with generic text-fit repair
# ---------------------------------------------------------------------------

def measure_text(workdir: Path, text: str, props: Dict[str, Any]) -> float:
    item = {
        "text": text,
        "family": props.get("fontFamily", "Inter"),
        "style": props.get("fontStyle", "Regular"),
        "size": props.get("fontSize", 14),
        "spacing": props.get("letterSpacing", "0"),
    }
    output = run(python_script("font_metrics.py", "--workdir", str(workdir),
                               "--item", json.dumps(item)), workdir)
    report = json.loads(output)
    item_report = report["items"][0]
    return float(item_report.get("width") or 0.0)


def fit_text_nodes(workdir: Path, mapping: Dict[str, Any], plan: Dict[str, Any]) -> Dict[str, Any]:
    widened: List[str] = []
    report_path = workdir / "tmp/prebuild-text-fit.json"
    output = run(python_script("text_fit.py",
                               "--figma-map", str(workdir / "figma-map.json"),
                               "--plan", str(workdir / "figcraft-plan.json"),
                               "--workdir", str(workdir),
                               "--out", str(report_path)), workdir, check=False)
    report = json.loads(report_path.read_text(encoding="utf-8")) if report_path.exists() else json.loads(output)
    entries = plan["nodes"]
    for _ in range(3):
        risks = report.get("risks") or []
        if not risks:
            break
        for risk in risks:
            ref = str(risk.get("figmaRef") or risk.get("ref") or risk.get("id") or "")
            entry = entries.get(ref)
            node = mapping["nodes"].get(ref)
            if not entry or not node or not node.get("text"):
                continue
            props = node.get("properties") or {}
            advance = measure_text(workdir, node["text"], props)
            width = math.ceil(advance + 4)
            entry["geometry"]["width"] = width
            node["geometry"]["width"] = width
            entry["widenedByTextFit"] = True
            node["widenedByTextFit"] = True
            if ref not in widened:
                widened.append(ref)
            # A text node can be wider than the box it was measured in. Widen
            # the nearest ancestors that would clip it, but mark every layout
            # change so a reviewer can compare it with the Figma metadata.
            parent_id = node.get("parent")
            for _ in range(3):
                parent_node = mapping["nodes"].get(parent_id)
                parent_entry = entries.get(parent_id)
                if not parent_node or not parent_entry:
                    break
                parent_width = (parent_node.get("geometry") or {}).get("width")
                if parent_width is None or width <= parent_width - 2:
                    break
                parent_entry.setdefault("geometry", {})["width"] = width
                parent_node.setdefault("geometry", {})["width"] = width
                parent_entry["widenedByTextFit"] = True
                parent_node["widenedByTextFit"] = True
                if parent_id not in widened:
                    widened.append(parent_id)
                parent_id = parent_node.get("parent")
        write_json(workdir / "figcraft-plan.json", plan)
        write_json(workdir / "figma-map.json", mapping)
        run(python_script("text_fit.py",
                          "--figma-map", str(workdir / "figma-map.json"),
                          "--plan", str(workdir / "figcraft-plan.json"),
                          "--workdir", str(workdir),
                          "--out", str(report_path)), workdir, check=False)
        report = json.loads(report_path.read_text(encoding="utf-8"))
    if widened:
        report["widenedByTextFit"] = widened
        report.setdefault("notes", []).append(
            "Text-fit widened the listed map/plan nodes; verify each against the "
            "authoritative metadata geometry before accepting the port."
        )
    return report


def validate_plan_refs(entries: Dict[str, Any], nodes: Dict[str, Any]) -> None:
    missing = [
        ref for ref in entries
        if canonical_ref(str(ref).split("#", 1)[0]) not in nodes
    ]
    if missing:
        raise SystemExit(
            "plan: figmaRef absent from figma-map.json: " + str(missing[:5])
        )


def cmd_plan(opts: argparse.Namespace) -> None:
    workdir = Path(opts.workdir).resolve()
    target = workdir / "figcraft-plan.json"
    if target.exists() and not opts.force:
        raise SystemExit(
            f"{opts.command}: {target} already exists; "
            "review it or pass --force to regenerate"
        )
    mapping = read_json(workdir / "figma-map.json")
    root_id = opts.root_id or mapping["source"]["nodeId"]
    entries: Dict[str, Any] = {}
    for ref, node in mapping["nodes"].items():
        entry = {
            "figmaRef": ref,
            "name": node.get("name", ""),
            "parentRef": node.get("parent"),
            "geometry": dict(node.get("geometry") or {}),
            "properties": dict(node.get("properties") or {}),
            "assets": list(node.get("assets") or []),
        }
        if node.get("text"):
            entry["text"] = node["text"]
        entries[ref] = entry
    validate_plan_refs(entries, mapping["nodes"])
    plan = {
        "version": 1,
        "figmaMap": "figma-map.json",
        "target": {"pageId": opts.page_id, "rootId": root_id},
        "nodes": entries,
        "assets": dict(mapping.get("assets") or {}),
    }
    write_json(workdir / "figcraft-plan.json", plan)
    report = fit_text_nodes(workdir, mapping, plan)
    print(json.dumps({"planned": len(entries), "textFit": report.get("status"),
                      "risks": len(report.get("risks") or [])}, indent=2))


# ---------------------------------------------------------------------------
# link — explicit ids from duplicate map / port state
# ---------------------------------------------------------------------------

def cmd_link(opts: argparse.Namespace) -> None:
    workdir = Path(opts.workdir).resolve()
    plan = read_json(workdir / "figcraft-plan.json")
    duplicate = read_json(Path(opts.duplicate_map)) if opts.duplicate_map else {}
    source_aliases = read_json(Path(opts.source_aliases)) if opts.source_aliases else {}
    id_map: Dict[str, str] = {}
    copied = duplicate.get("map", {}) if isinstance(duplicate, dict) and "map" in duplicate else duplicate
    if isinstance(copied, dict):
        for original, copy in copied.items():
            # A duplicate map is FigCraft-original -> FigCraft-copy. It only
            # becomes a validation id map when the reused source layer has a
            # recorded Figma ref.
            ref = source_aliases.get(str(original))
            if ref:
                id_map[str(copy)] = str(ref)
    state_path = workdir / "port-state.json"
    if state_path.exists():
        state = read_json(state_path)
        aliases = state.get("aliases") or state.get("nodes") or {}
        if isinstance(aliases, dict):
            for ref, record in aliases.items():
                actual = record.get("id") if isinstance(record, dict) else record
                source_ref = record.get("figmaRef") or record.get("source") if isinstance(record, dict) else ref
                source_ref = source_ref or ref
                if actual and source_ref:
                    id_map[str(actual)] = str(source_ref)
    linked = 0
    for ref, entry in plan["nodes"].items():
        for actual, mapped_ref in id_map.items():
            if mapped_ref == ref or mapped_ref.startswith(ref + "#"):
                entry["figcraftId"] = actual
                linked += 1
                break
    write_json(workdir / "figcraft-plan.json", plan)
    validation = workdir / "validation"
    write_json(validation / "id-map.json", id_map)
    print(json.dumps({"idMap": len(id_map), "linked": linked}, indent=2))


# ---------------------------------------------------------------------------
# validate-inputs — scoped contexts and specs for L2/L3
# ---------------------------------------------------------------------------

def load_context(path: Path) -> List[Dict[str, Any]]:
    data = read_json(path)
    if isinstance(data, list):
        roots = data
    else:
        roots = next((data[key] for key in ("nodes", "components", "children")
                      if isinstance(data.get(key), list)), None)
        if roots is None:
            roots = [data] if isinstance(data.get("id"), (str, int)) else []
    if not roots:
        raise SystemExit(f"no node list in {path}")

    def flatten(node: Dict[str, Any]) -> Iterable[Dict[str, Any]]:
        yield node
        for child in node.get("children") or []:
            yield from flatten(child)

    return [node for root in roots for node in flatten(root)]


def scope_tree(nodes: List[Dict[str, Any]], keep: set[str]) -> List[Dict[str, Any]]:
    by_parent: Dict[str, List[Dict[str, Any]]] = {}
    for node in nodes:
        by_parent.setdefault(str(node.get("parent") or ""), []).append(node)
    roots = [n for n in nodes if not str(n.get("parent") or "")]
    ids = {str(n["id"]) for n in nodes}

    def build(node: Dict[str, Any]) -> Dict[str, Any] | None:
        nid = str(node.get("id") or "")
        out = dict(node)
        children = []
        for child in by_parent.get(nid, []):
            scoped = build(child)
            if scoped:
                children.append(scoped)
        if nid not in keep and not children:
            return None
        if children:
            out["children"] = children
        return out

    scoped = [item for root in roots if (item := build(root))]
    if not scoped:
        scoped = [item for node in nodes if str(node.get("id")) in keep and (item := build(node))]
    return scoped


def cmd_validate_inputs(opts: argparse.Namespace) -> None:
    workdir = Path(opts.workdir).resolve()
    validation = workdir / "validation"
    validation.mkdir(parents=True, exist_ok=True)
    id_map = read_json(Path(opts.id_map)) if opts.id_map else read_json(validation / "id-map.json")
    reference = load_context(Path(opts.reference_context))
    actual = load_context(Path(opts.actual_context))
    ref_ids = {str(n["id"]) for n in reference}
    act_ids = {str(n["id"]) for n in actual}
    filtered = {a: r for a, r in id_map.items() if a in act_ids and r in ref_ids}
    ref_keep = set(filtered.values())
    act_keep = set(filtered)
    for node in reference:
        if str(node["id"]) in ref_keep:
            parent = str(node.get("parent") or "")
            while parent:
                ref_keep.add(parent)
                parent = str(next((n.get("parent") for n in reference if str(n.get("id")) == parent), "") or "")
    for node in actual:
        if str(node["id"]) in act_keep:
            parent = str(node.get("parent") or "")
            while parent:
                act_keep.add(parent)
                parent = str(next((n.get("parent") for n in actual if str(n.get("id")) == parent), "") or "")
    write_json(validation / "figma-context-scoped.json", scope_tree(reference, ref_keep))
    write_json(validation / "figcraft-context-scoped.json", scope_tree(actual, act_keep))
    write_json(validation / "id-map-scoped.json", filtered)
    spec = {
        "referenceContext": "validation/figma-context-scoped.json",
        "actualContext": "validation/figcraft-context-scoped.json",
        "referenceImage": opts.reference_image,
        "actualImage": opts.actual_image,
        "referenceRootId": opts.reference_root_id,
        "actualRootId": str(opts.actual_root_id),
        "density": opts.density,
        "referenceCoords": "nested",
        "actualCoords": "nested",
        "idMap": "validation/id-map-scoped.json",
        "minCoverage": opts.min_coverage,
        "thresholds": {"threshold": 8.0, "positionTolerance": 24.0,
                       "sizeTolerance": 24.0, "maxChangedPercent": 20.0,
                       "reviewChangedPercent": 5.0},
    }
    write_json(validation / "hierarchical-spec.json", spec)
    run(python_script("golden_fixtures.py", "generate", "--workdir",
                      str(workdir / "auto-diff/golden")), workdir)
    print(json.dumps({"reference": len(ref_keep), "actual": len(act_keep),
                      "idMap": len(filtered), "spec": str(validation / "hierarchical-spec.json")}, indent=2))


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    fetch = sub.add_parser("fetch", help="fetch Figma context directly, no cache")
    fetch.add_argument("--workdir", required=True)
    fetch.add_argument("--file-key", required=True)
    fetch.add_argument("--node-id", required=True)
    fetch.add_argument("--session-id")
    fetch.add_argument("--description", default="Port the selected frame into FigCraft.")
    fetch.add_argument("--density", type=float, default=0.8)
    fetch.add_argument("--target-width", type=float, default=1280)
    fetch.set_defaults(func=cmd_fetch)

    mapping = sub.add_parser("map", help="build figma-map.json and download assets")
    mapping.add_argument("--workdir", required=True)
    mapping.add_argument("--node-id")
    mapping.add_argument("--file-key")
    mapping.add_argument("--session-id")
    mapping.add_argument("--metadata")
    mapping.add_argument("--design-context")
    mapping.add_argument("--density", type=float, default=0.8)
    mapping.add_argument("--target-width", type=float, default=1280)
    mapping.add_argument("--mode", default="metrics")
    mapping.add_argument(
        "--force", action="store_true",
        help="overwrite an existing figma-map.json",
    )
    mapping.set_defaults(func=cmd_map)

    plan = sub.add_parser("plan", help="build figcraft-plan.json and repair text fit")
    plan.add_argument("--workdir", required=True)
    plan.add_argument("--page-id", default="")
    plan.add_argument("--root-id")
    plan.add_argument(
        "--force", action="store_true",
        help="overwrite an existing figcraft-plan.json",
    )
    plan.set_defaults(func=cmd_plan)

    link = sub.add_parser("link", help="attach FigCraft ids and write validation id map")
    link.add_argument("--workdir", required=True)
    link.add_argument("--duplicate-map")
    link.add_argument("--source-aliases", help="JSON map of reused FigCraft layer id -> Figma ref")
    link.set_defaults(func=cmd_link)

    validate = sub.add_parser("validate-inputs", help="build scoped L2/L3 inputs")
    validate.add_argument("--workdir", required=True)
    validate.add_argument("--reference-context", required=True)
    validate.add_argument("--actual-context", required=True)
    validate.add_argument("--reference-image", default="reference.png")
    validate.add_argument("--actual-image", default="figcraft.png")
    validate.add_argument("--reference-root-id", required=True)
    validate.add_argument("--actual-root-id", required=True)
    validate.add_argument("--id-map")
    validate.add_argument("--density", type=float, default=0.8)
    validate.add_argument("--min-coverage", type=float, default=0.5)
    validate.set_defaults(func=cmd_validate_inputs)

    return parser


def main() -> None:
    opts = build_parser().parse_args()
    opts.func(opts)


if __name__ == "__main__":
    main()
