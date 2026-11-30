---
name: browser-mcp
description: "Interact with a real browser: click, fill forms, scroll, read the console and network, handle dialogs, take screenshots. To just get a page's text, fetch is faster. Call through `browser_call(tool, args_json)`; this file has the parameter tables for all 41 tools. Use when the task needs browser capabilities beyond the always-loaded `browser_navigate`, `browser_snapshot`, `browser_click`, `browser_tabs`, `browser_take_screenshot`, `browser_type`."
category: integration
generated_by: upstream MCP schema (the generator is not shipped in this repo)
---

# browser tool parameter tables

These tools come from an upstream MCP server, which defines their schema. **This file is generated from the upstream schema** (the generator is not shipped in this repo). Do not edit it by hand: upstream has renamed tools before, and a hand-maintained copy will drift.

## Call constraints (avoid spinning)

- **Never** call an MCP tool name from the table below as a top-level Session function (except those listed under "Standalone tools"). The correct entry point is `browser_call(tool=…, args_json=…)`.
- **Never** invent variants of a table name (changed prefix, added suffix, split into fake `*_` tools) and retry under new names.
- Parameter names come from this table. `args_json` must be a JSON **object** string.
- If a call returns `Tool … not found`, invalid JSON arguments, `unexpected keyword` / missing required: **stop retrying with renamed tools or tweaked arguments at once.** Check the tool name against this turn's `tools` list and the parameter names against this table, then call again. After two such failures in a row, the runtime refuses further calls and sends an explanation.

## How to call

```
browser_call(tool="<tool name from the table>", args_json='{"param": value}')
```

`args_json` is a JSON **object** string. For tools that take no parameters, omit it or pass `{}`.
A misspelled name is rejected locally with a list of valid names; no request is sent.

## Standalone tools: call these directly, not through `browser_call`

- `browser_navigate`
- `browser_snapshot`
- `browser_click`
- `browser_tabs`
- `browser_take_screenshot`
- `browser_type`

## Tool parameter tables

### `browser_annotate`

Open the Playwright Dashboard in annotation mode for the current page and wait for the user to draw annotations. Returns the annotated screenshot, ARIA snapshot, and the list of annotations.

No parameters.

### `browser_click`  ← standalone tool

Perform click on a web page

| Parameter | Type | Required | Description |
|---|---|---|---|
| `element` | string |  | Human-readable element description used to obtain permission to interact with the element |
| `target` | string | yes | Exact target element reference from the page snapshot, or a unique element selector |
| `doubleClick` | boolean |  | Whether to perform a double click instead of a single click |
| `button` | string (left | right | middle) |  | Button to click, defaults to left |
| `modifiers` | array[string (Alt | Control | ControlOrMeta | Meta | Shift)] |  | Modifier keys to press |

### `browser_close`

Close the page

No parameters.

### `browser_console_messages`

Returns all console messages

| Parameter | Type | Required | Description |
|---|---|---|---|
| `level` | string (error | warning | info | debug) | yes | Level of the console messages to return. Each level includes the messages of more severe levels. Defaults to "info". |
| `all` | boolean |  | Return all console messages since the beginning of the session, not just since the last navigation. Defaults to false. |
| `filename` | string |  | Filename to save the console messages to. If not provided, messages are returned as text. |

### `browser_drag`

Perform drag and drop between two elements

| Parameter | Type | Required | Description |
|---|---|---|---|
| `startElement` | string |  | Human-readable source element description used to obtain the permission to interact with the element |
| `startTarget` | string | yes | Exact target element reference from the page snapshot, or a unique element selector |
| `endElement` | string |  | Human-readable target element description used to obtain the permission to interact with the element |
| `endTarget` | string | yes | Exact target element reference from the page snapshot, or a unique element selector |

### `browser_drop`

Drop files or MIME-typed data onto an element, as if dragged from outside the page. At least one of "paths" or "data" must be provided.

| Parameter | Type | Required | Description |
|---|---|---|---|
| `element` | string |  | Human-readable element description used to obtain permission to interact with the element |
| `target` | string | yes | Exact target element reference from the page snapshot, or a unique element selector |
| `paths` | array[string] |  | Absolute paths to files to drop onto the element. |
| `data` | object |  | Data to drop, as a map of MIME type to string value (e.g. {"text/plain": "hello", "text/uri-list": "https://example.com"}). |

### `browser_evaluate`

Evaluate JavaScript expression on page or element

| Parameter | Type | Required | Description |
|---|---|---|---|
| `element` | string |  | Human-readable element description used to obtain permission to interact with the element |
| `target` | string |  | Exact target element reference from the page snapshot, or a unique element selector |
| `function` | string | yes | () => { /* code */ } or (element) => { /* code */ } when element is provided |
| `filename` | string |  | Filename to save the result to. If not provided, result is returned as text. |

### `browser_file_upload`

Upload one or multiple files

| Parameter | Type | Required | Description |
|---|---|---|---|
| `paths` | array[string] |  | The absolute paths to the files to upload. Can be single file or multiple files. If omitted, file chooser is cancelled. |

### `browser_fill_form`

Fill multiple form fields

| Parameter | Type | Required | Description |
|---|---|---|---|
| `fields` | array[object] | yes | Fields to fill in |

### `browser_find`

Search the accessibility snapshot of the current page for text or a regular expression. Returns matching snapshot nodes with a few lines of surrounding context (like search snippets), each shown under its path from the root of the tree, which is cheaper than capturing the whole snapshot when you only need to locate an element and its ref.

| Parameter | Type | Required | Description |
|---|---|---|---|
| `text` | string |  | Plain text to search for in the page snapshot (case-insensitive substring match). Provide either text or regex, not both. |
| `regex` | string |  | Regular expression to search for in the page snapshot. Matching is case-sensitive by default; wrap the pattern in slashes to add flags, e.g. "/error/i" for case-insensitive. Provide either text or regex, not both. |

### `browser_handle_dialog`

Handle a dialog

| Parameter | Type | Required | Description |
|---|---|---|---|
| `accept` | boolean | yes | Whether to accept the dialog. |
| `promptText` | string |  | The text of the prompt in case of a prompt dialog. |

### `browser_hide_highlight`

Remove a highlight overlay previously added for the element.

| Parameter | Type | Required | Description |
|---|---|---|---|
| `element` | string |  | Human-readable element description used when adding the highlight; must match the value passed to browser_highlight. |
| `target` | string |  | Exact target element reference from the page snapshot, or a unique element selector |

### `browser_highlight`

Show a persistent highlight overlay around the element on the page.

| Parameter | Type | Required | Description |
|---|---|---|---|
| `element` | string |  | Human-readable element description used to obtain permission to interact with the element |
| `target` | string | yes | Exact target element reference from the page snapshot, or a unique element selector |
| `style` | string |  | Additional inline CSS applied to the highlight overlay, e.g. "outline: 2px dashed red". |

### `browser_hover`

Hover over element on page

| Parameter | Type | Required | Description |
|---|---|---|---|
| `element` | string |  | Human-readable element description used to obtain permission to interact with the element |
| `target` | string | yes | Exact target element reference from the page snapshot, or a unique element selector |

### `browser_mouse_click_xy`

Click mouse button at a given position

| Parameter | Type | Required | Description |
|---|---|---|---|
| `x` | number | yes | X coordinate |
| `y` | number | yes | Y coordinate |
| `button` | string (left | right | middle) |  | Button to click, defaults to left |
| `clickCount` | number |  | Number of clicks, defaults to 1 |
| `delay` | number |  | Time to wait between mouse down and mouse up in milliseconds, defaults to 0 |

### `browser_mouse_down`

Press mouse down

| Parameter | Type | Required | Description |
|---|---|---|---|
| `button` | string (left | right | middle) |  | Button to press, defaults to left |

### `browser_mouse_drag_xy`

Drag left mouse button to a given position

| Parameter | Type | Required | Description |
|---|---|---|---|
| `startX` | number | yes | Start X coordinate |
| `startY` | number | yes | Start Y coordinate |
| `endX` | number | yes | End X coordinate |
| `endY` | number | yes | End Y coordinate |

### `browser_mouse_move_xy`

Move mouse to a given position

| Parameter | Type | Required | Description |
|---|---|---|---|
| `x` | number | yes | X coordinate |
| `y` | number | yes | Y coordinate |

### `browser_mouse_up`

Press mouse up

| Parameter | Type | Required | Description |
|---|---|---|---|
| `button` | string (left | right | middle) |  | Button to press, defaults to left |

### `browser_mouse_wheel`

Scroll mouse wheel

| Parameter | Type | Required | Description |
|---|---|---|---|
| `deltaX` | number | yes | X delta |
| `deltaY` | number | yes | Y delta |

### `browser_navigate`  ← standalone tool

Navigate to a URL

| Parameter | Type | Required | Description |
|---|---|---|---|
| `url` | string | yes | The URL to navigate to |

### `browser_navigate_back`

Go back to the previous page in the history

No parameters.

### `browser_network_request`

Returns full details (headers and body) of a single network request, or a single part if `part` is set. Use the number from browser_network_requests.

| Parameter | Type | Required | Description |
|---|---|---|---|
| `index` | integer | yes | 1-based index of the request, as printed by browser_network_requests. |
| `part` | string (request-headers | request-body | response-headers | response-body) |  | Return only this part of the request. Omit to return full details. |
| `filename` | string |  | Filename to save the result to. If not provided, output is returned as text. |

### `browser_network_requests`

Returns a numbered list of network requests since loading the page. Use browser_network_request with the number to get full details.

| Parameter | Type | Required | Description |
|---|---|---|---|
| `static` | boolean | yes | Whether to include successful static resources like images, fonts, scripts, etc. Defaults to false. |
| `filter` | string |  | Only return requests whose URL matches this regexp (e.g. "/api/.*user"). |
| `filename` | string |  | Filename to save the network requests to. If not provided, requests are returned as text. |

### `browser_press_key`

Press a key on the keyboard

| Parameter | Type | Required | Description |
|---|---|---|---|
| `key` | string | yes | Name of the key to press or a character to generate, such as `ArrowLeft` or `a` |

### `browser_resize`

Resize the browser window

| Parameter | Type | Required | Description |
|---|---|---|---|
| `width` | number | yes | Width of the browser window |
| `height` | number | yes | Height of the browser window |

### `browser_resume`

Resume script execution after it was paused. When called with step set to true, execution will pause again before the next action.

| Parameter | Type | Required | Description |
|---|---|---|---|
| `step` | boolean |  | When true, execution will pause again before the next action, allowing step-by-step debugging. |
| `location` | string |  | Pause execution at a specific <file>:<line>, e.g. "example.spec.ts:42". |

### `browser_run_code_unsafe`

Run a Playwright code snippet. Unsafe: executes arbitrary JavaScript in the Playwright server process and is RCE-equivalent.

| Parameter | Type | Required | Description |
|---|---|---|---|
| `code` | string |  | A JavaScript function containing Playwright code to execute. It will be invoked with a single argument, page, which you can use for any page interaction. For example: `async (page) => { await page.getByRole('button', { name: 'Submit' }).click(); return await page.title(); }` |
| `filename` | string |  | Load code from the specified file. If both code and filename are provided, code will be ignored. |

### `browser_select_option`

Select an option in a dropdown

| Parameter | Type | Required | Description |
|---|---|---|---|
| `element` | string |  | Human-readable element description used to obtain permission to interact with the element |
| `target` | string | yes | Exact target element reference from the page snapshot, or a unique element selector |
| `values` | array[string] | yes | Array of values to select in the dropdown. This can be a single value or multiple values. |

### `browser_snapshot`  ← standalone tool

Capture accessibility snapshot of the current page, this is better than screenshot

| Parameter | Type | Required | Description |
|---|---|---|---|
| `target` | string |  | Exact target element reference from the page snapshot, or a unique element selector |
| `filename` | string |  | Save snapshot to markdown file instead of returning it in the response. |
| `depth` | number |  | Limit the depth of the snapshot tree |
| `boxes` | boolean |  | Include each element's bounding box as [box=x,y,width,height] in the snapshot. Coordinates are viewport-relative, in CSS pixels (Element.getBoundingClientRect) |

### `browser_start_tracing`

Start trace recording

No parameters.

### `browser_start_video`

Start video recording

| Parameter | Type | Required | Description |
|---|---|---|---|
| `filename` | string |  | Filename to save the video. |
| `size` | object |  | Video size |

### `browser_stop_tracing`

Stop trace recording

No parameters.

### `browser_stop_video`

Stop video recording

No parameters.

### `browser_tabs`  ← standalone tool

List, create, close, or select a browser tab.

| Parameter | Type | Required | Description |
|---|---|---|---|
| `action` | string (list | new | close | select) | yes | Operation to perform |
| `index` | number |  | Tab index, used for close/select. If omitted for close, current tab is closed. |
| `url` | string |  | URL to navigate to in the new tab, used for new. |

### `browser_take_screenshot`  ← standalone tool

Take a screenshot of the current page. You can't perform actions based on the screenshot, use browser_snapshot for actions.

| Parameter | Type | Required | Description |
|---|---|---|---|
| `element` | string |  | Human-readable element description used to obtain permission to interact with the element |
| `target` | string |  | Exact target element reference from the page snapshot, or a unique element selector |
| `type` | string (png | jpeg) | yes | Image format for the screenshot. Default is png. |
| `filename` | string |  | File name to save the screenshot to. Defaults to `page-{timestamp}.{png\|jpeg}` if not specified. Prefer relative file names to stay within the output directory. |
| `fullPage` | boolean |  | When true, takes a screenshot of the full scrollable page, instead of the currently visible viewport. Cannot be used with element screenshots. |
| `scale` | string (css | device) | yes | Image resolution scale. "css" produces a screenshot sized in CSS pixels (smaller, consistent across devices). "device" produces a high-resolution screenshot using device pixels (larger, accounts for the device pixel ratio). Default is css. |

### `browser_type`  ← standalone tool

Type text into editable element

| Parameter | Type | Required | Description |
|---|---|---|---|
| `element` | string |  | Human-readable element description used to obtain permission to interact with the element |
| `target` | string | yes | Exact target element reference from the page snapshot, or a unique element selector |
| `text` | string | yes | Text to type into the element |
| `submit` | boolean |  | Whether to submit entered text (press Enter after) |
| `slowly` | boolean |  | Whether to type one character at a time. Useful for triggering key handlers in the page. By default entire text is filled in at once. |

### `browser_video_chapter`

Add a chapter marker to the video recording. Shows a full-screen chapter card with blurred backdrop.

| Parameter | Type | Required | Description |
|---|---|---|---|
| `title` | string | yes | Chapter title |
| `description` | string |  | Chapter description |
| `duration` | number |  | Duration in milliseconds to show the chapter card |

### `browser_video_hide_actions`

Stop annotating actions performed on the page.

No parameters.

### `browser_video_show_actions`

Annotate subsequent actions performed on the page with a callout that names the action and highlights the target element. Useful while video recording or screencasting.

| Parameter | Type | Required | Description |
|---|---|---|---|
| `duration` | number |  | How long each action annotation stays on screen, in milliseconds. Defaults to 500. |
| `position` | string (top-left | top | top-right | bottom-left | bottom | bottom-right) |  | Where to place the action title relative to the page. Defaults to top-right. |
| `cursor` | string (none | pointer) |  | Cursor decoration for pointer actions. "pointer" (default) animates a mouse pointer from the previous action point to the next one; "none" disables the cursor decoration. |

### `browser_wait_for`

Wait for text to appear or disappear or a specified time to pass

| Parameter | Type | Required | Description |
|---|---|---|---|
| `time` | number |  | The time to wait in seconds |
| `text` | string |  | The text to wait for |
| `textGone` | string |  | The text to wait for to disappear |
