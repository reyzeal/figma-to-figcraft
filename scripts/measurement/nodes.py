"""Raw node access for measurements that need more than bounding boxes."""

from typing import Any, Dict, Optional

CHILD_KEYS = ("children", "layers", "nodes", "pages")


def nodes_from_tree(data: Any, root_id: Any = None) -> Dict[str, Dict[str, Any]]:
    """Index raw JSON nodes by string id, optionally inside one root subtree."""
    found: Dict[str, Dict[str, Any]] = {}
    wanted = str(root_id) if root_id is not None else None

    def walk(value: Any, inside_root: bool) -> bool:
        if isinstance(value, list):
            child_inside = False
            for item in value:
                if walk(item, inside_root):
                    child_inside = True
            return child_inside
        if not isinstance(value, dict):
            return inside_root

        node_id = value.get("id")
        current_inside = inside_root
        if node_id is not None:
            key = str(node_id)
            current_inside = wanted is None or key == wanted or inside_root
            if current_inside:
                found[key] = value

        for key in CHILD_KEYS:
            nested = value.get(key)
            if nested is not None and walk(nested, current_inside):
                current_inside = True
        return current_inside

    walk(data, wanted is None)
    return found


def get_path(node: Dict[str, Any], *path: str, default: Any = None) -> Any:
    """Walk nested dicts, returning default when any segment is missing."""
    current: Any = node
    for segment in path:
        if not isinstance(current, dict) or segment not in current:
            return default
        current = current[segment]
    return current


def first_value(node: Dict[str, Any], *paths: tuple, default: Any = None) -> Any:
    """Return the first present path, unwrapping MCP number wrappers."""
    for path in paths:
        value = get_path(node, *path)
        if value is None:
            continue
        if isinstance(value, dict) and set(value) == {"value"}:
            value = value["value"]
        if isinstance(value, dict) and "value" in value and "type" in value:
            value = value["value"]
        return value
    return default


def node_kind(node: Dict[str, Any]) -> Optional[str]:
    kind = first_value(
        node,
        ("type",),
        ("nodeType",),
        ("kind",),
        ("style", "type"),
    )
    return str(kind).lower() if kind is not None else None
