---
name: canvas-mcp
description: "Draw on and view a shared Excalidraw canvas: architecture diagrams, flowcharts, mind maps, wireframes. Use it when the task needs spatial layout rather than prose or code. Call through `canvas_call(tool, args_json)`; this document holds the parameter tables for all 26 tools. Use when the task needs canvas capabilities beyond prose or code."
category: integration
generated_by: upstream MCP schema (the generator is not shipped in this repo)
---

# canvas tool parameter tables

These tools come from an upstream MCP server, which defines their schema. **This file is generated from the upstream schema** (the generator is not shipped in this repo). Do not hand-edit it; upstream has renamed tools before, and hand maintenance will drift.

## Call-surface rules (avoid spinning)

- **Never** call an MCP tool name from the tables below directly as a top-level Session function (except those listed in an "independent tools" section). The correct entry point is `canvas_call(tool=…, args_json=…)`.
- **Never** invent variants of a table name (changing the prefix, adding a suffix, splitting into fake `*_` tools) and retry under new names.
- Parameter names follow these tables. `args_json` must be a JSON **object** string.
- If the call returns `Tool … not found`, invalid JSON arguments, `unexpected keyword` / missing required: **stop retrying with renamed tools or tweaked arguments at once**. Recheck this turn's `tools` list and the parameter names in these tables, then call again. After two such failures in a row, the runtime refuses further calls and sends an explanation.

## How to call

```
canvas_call(tool="<tool name from the tables>", args_json='{"param": value}')
```

`args_json` is a JSON **object** string. For tools without parameters, omit it or pass `{}`.
Both the full name (with the `canvas_` prefix) and the bare name are accepted. A wrong name is rejected locally with a list of valid names; no request is sent.

## Tool parameter tables

### `canvas_align_elements`

Align elements to a specific position

| Parameter | Type | Required | Description |
|---|---|---|---|
| `elementIds` | array[string] | yes |  |
| `alignment` | string (left | center | right | top | middle | bottom) | yes |  |

### `canvas_batch_create_elements`

Create multiple Excalidraw elements at once. For arrows, use startElementId/endElementId to bind arrows to shapes — Excalidraw auto-routes to element edges. Assign custom id to shapes so arrows can reference them.

| Parameter | Type | Required | Description |
|---|---|---|---|
| `elements` | array[object] | yes |  |

### `canvas_clear_canvas`

Clear all elements from the canvas

No parameters.

### `canvas_create_element`

Create a new Excalidraw element. For arrows, use startElementId/endElementId to bind to shapes (auto-routes to edges).

| Parameter | Type | Required | Description |
|---|---|---|---|
| `id` | string |  | Custom element ID (optional, auto-generated if omitted). Use with startElementId/endElementId in batch_create_elements. |
| `type` | string (rectangle | ellipse | diamond | arrow | text | freedraw | line | image) | yes |  |
| `x` | number | yes |  |
| `y` | number | yes |  |
| `width` | number |  |  |
| `height` | number |  |  |
| `backgroundColor` | string |  |  |
| `strokeColor` | string |  |  |
| `strokeWidth` | number |  |  |
| `strokeStyle` | string |  | Stroke style: solid, dashed, dotted |
| `roughness` | number |  |  |
| `opacity` | number |  |  |
| `text` | string |  |  |
| `fontSize` | number |  |  |
| `fontFamily` | string/number |  | Font family: virgil/hand/handwritten (1), helvetica/sans/sans-serif (2), cascadia/mono/monospace (3), excalifont (5), nunito (6), lilita/lilita one (7), comic shanns/comic (8), or numeric ID |
| `startElementId` | string |  | For arrows: ID of the element to bind the arrow start to. Arrow auto-routes to element edge. |
| `endElementId` | string |  | For arrows: ID of the element to bind the arrow end to. Arrow auto-routes to element edge. |
| `endArrowhead` | string |  | Arrowhead style at end: arrow, bar, dot, triangle, or null |
| `startArrowhead` | string |  | Arrowhead style at start: arrow, bar, dot, triangle, or null |

### `canvas_create_from_mermaid`

Convert a Mermaid diagram to Excalidraw elements and render them on the canvas

| Parameter | Type | Required | Description |
|---|---|---|---|
| `mermaidDiagram` | string | yes | The Mermaid diagram definition (e.g., "graph TD; A-->B; B-->C;") |
| `config` | object |  | Optional Mermaid configuration |

### `canvas_delete_element`

Delete an Excalidraw element

| Parameter | Type | Required | Description |
|---|---|---|---|
| `id` | string | yes |  |

### `canvas_describe_scene`

Get an AI-readable description of the current canvas: element types, positions, connections, labels, spatial layout, and bounding box. Use this to understand what is on the canvas before making changes.

No parameters.

### `canvas_distribute_elements`

Distribute elements evenly

| Parameter | Type | Required | Description |
|---|---|---|---|
| `elementIds` | array[string] | yes |  |
| `direction` | string (horizontal | vertical) | yes |  |

### `canvas_duplicate_elements`

Duplicate elements with a configurable offset

| Parameter | Type | Required | Description |
|---|---|---|---|
| `elementIds` | array[string] | yes | IDs of elements to duplicate |
| `offsetX` | number |  | Horizontal offset (default: 20) |
| `offsetY` | number |  | Vertical offset (default: 20) |

### `canvas_export_scene`

Export the current canvas to .excalidraw JSON format. Optionally write to a file.

| Parameter | Type | Required | Description |
|---|---|---|---|
| `filePath` | string |  | Optional file path to write the .excalidraw JSON file |

### `canvas_export_to_excalidraw_url`

Export the current canvas to a shareable excalidraw.com URL. The diagram is encrypted and uploaded; anyone with the URL can view it. Returns the shareable link.

No parameters.

### `canvas_export_to_image`

Export the current canvas to PNG or SVG image. Requires the canvas frontend to be open in a browser.

| Parameter | Type | Required | Description |
|---|---|---|---|
| `format` | string (png | svg) | yes | Image format |
| `filePath` | string |  | Optional file path to save the image |
| `background` | boolean |  | Include background in export (default: true) |

### `canvas_get_canvas_screenshot`

Take a screenshot of the current canvas and return it as an image. Requires the canvas frontend to be open in a browser. Use this to visually verify what the diagram looks like.

| Parameter | Type | Required | Description |
|---|---|---|---|
| `background` | boolean |  | Include background in screenshot (default: true) |

### `canvas_get_element`

Get a single Excalidraw element by ID

| Parameter | Type | Required | Description |
|---|---|---|---|
| `id` | string | yes | The element ID |

### `canvas_get_resource`

Get an Excalidraw resource

| Parameter | Type | Required | Description |
|---|---|---|---|
| `resource` | string (scene | library | theme | elements) | yes |  |

### `canvas_group_elements`

Group multiple elements together

| Parameter | Type | Required | Description |
|---|---|---|---|
| `elementIds` | array[string] | yes |  |

### `canvas_import_scene`

Import elements from a .excalidraw JSON file or raw JSON data

| Parameter | Type | Required | Description |
|---|---|---|---|
| `filePath` | string |  | Path to a .excalidraw JSON file |
| `data` | string |  | Raw .excalidraw JSON string (alternative to filePath) |
| `mode` | string (replace | merge) | yes | "replace" clears canvas first, "merge" appends to existing elements |

### `canvas_lock_elements`

Lock elements to prevent modification

| Parameter | Type | Required | Description |
|---|---|---|---|
| `elementIds` | array[string] | yes |  |

### `canvas_query_elements`

Query Excalidraw elements with optional filters

| Parameter | Type | Required | Description |
|---|---|---|---|
| `type` | string (rectangle | ellipse | diamond | arrow | text | freedraw | line | image) |  |  |
| `filter` | object |  |  |
| `bbox` | object |  | Bounding box filter — only return elements whose origin (x, y) falls within the given coordinate range |

### `canvas_read_diagram_guide`

Returns a comprehensive design guide for creating beautiful Excalidraw diagrams: color palette, sizing rules, layout patterns, arrow binding best practices, diagram templates, and anti-patterns. Call this before creating diagrams to produce professional results.

No parameters.

### `canvas_restore_snapshot`

Restore the canvas from a previously saved named snapshot

| Parameter | Type | Required | Description |
|---|---|---|---|
| `name` | string | yes | Name of the snapshot to restore |

### `canvas_set_viewport`

Control the canvas viewport (camera). Auto-fit all elements, center on a specific element, or set zoom/scroll directly. Requires the canvas frontend open in a browser.

| Parameter | Type | Required | Description |
|---|---|---|---|
| `scrollToContent` | boolean |  | Auto-fit all elements in view (zoom-to-fit) |
| `scrollToElementId` | string |  | Center the view on a specific element by ID |
| `zoom` | number |  | Zoom level (0.1–10, where 1 = 100%) |
| `offsetX` | number |  | Horizontal scroll offset |
| `offsetY` | number |  | Vertical scroll offset |

### `canvas_snapshot_scene`

Save a named snapshot of the current canvas state for later restoration

| Parameter | Type | Required | Description |
|---|---|---|---|
| `name` | string | yes | Name for this snapshot |

### `canvas_ungroup_elements`

Ungroup a group of elements

| Parameter | Type | Required | Description |
|---|---|---|---|
| `groupId` | string | yes |  |

### `canvas_unlock_elements`

Unlock elements to allow modification

| Parameter | Type | Required | Description |
|---|---|---|---|
| `elementIds` | array[string] | yes |  |

### `canvas_update_element`

Update an existing Excalidraw element

| Parameter | Type | Required | Description |
|---|---|---|---|
| `id` | string | yes |  |
| `type` | string (rectangle | ellipse | diamond | arrow | text | freedraw | line | image) |  |  |
| `x` | number |  |  |
| `y` | number |  |  |
| `width` | number |  |  |
| `height` | number |  |  |
| `backgroundColor` | string |  |  |
| `strokeColor` | string |  |  |
| `strokeWidth` | number |  |  |
| `strokeStyle` | string |  |  |
| `roughness` | number |  |  |
| `opacity` | number |  |  |
| `text` | string |  |  |
| `fontSize` | number |  |  |
| `fontFamily` | string/number |  | Font family: virgil/hand/handwritten (1), helvetica/sans/sans-serif (2), cascadia/mono/monospace (3), excalifont (5), nunito (6), lilita/lilita one (7), comic shanns/comic (8), or numeric ID |
