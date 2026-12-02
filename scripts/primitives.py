"""Allowed primitive vocabulary for the Figma to FigCraft DFS scan.

Only direct FigCraft node types are emitted. A raster asset uses the same
`vector` primitive as a native Figma vector. Unsupported Figma types are kept
in the scan with `primitive: null` and an `unsupported-primitive` gap.
"""

ALLOWED_PRIMITIVES = (
    "frame",
    "section",
    "slice",
    "rectangle",
    "ellipse",
    "polygon",
    "star",
    "line",
    "text",
    "component",
    "vector",
)

# An INSTANCE is created with node.create(type="component"); its resolved
# children are walked by the DFS and emitted as text or vector.
DIRECT_FIGMA_PRIMITIVES = {
    "frame": "frame",
    "section": "section",
    "slice": "slice",
    "rectangle": "rectangle",
    "ellipse": "ellipse",
    "polygon": "polygon",
    "star": "star",
    "line": "line",
    "text": "text",
    "component": "component",
    "instance": "component",
    "vector": "vector",
}

DIRECT_FIGCRAFT_TYPES = {name: name for name in ALLOWED_PRIMITIVES}

RASTER_TAGS = {"img", "image"}
VECTOR_TAGS = {"svg", "path", "circle", "ellipse", "rect", "polygon", "polyline", "line", "g"}
FRAME_TAGS = {
    "div", "section", "main", "header", "footer", "nav", "article", "aside",
    "form", "label", "ul", "ol", "li", "button", "a", "fragment",
}
TEXT_TAGS = {"p", "span", "h1", "h2", "h3", "h4", "h5", "h6", "label", "a", "button"}

UNSUPPORTED_FIGMA_TYPES = {
    "document", "page", "group", "component_set", "slot",
    "boolean_operation", "transform_group", "text_path", "shape_with_text",
    "media", "embed", "link_unfurl", "code_block", "connector", "highlight",
    "interactive_slide_element", "slide", "slide_grid", "slide_row", "stamp",
    "sticky", "table", "table_cell", "washi_tape", "widget",
}
