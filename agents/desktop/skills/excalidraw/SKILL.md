---
name: excalidraw
description: "Generate hand-drawn Excalidraw diagrams: architecture (arch), flowcharts (flow), and sequence diagrams (seq). The output is a standard `.excalidraw` scene file (plain JSON, type=excalidraw, version=2) that the user opens in excalidraw.com or the VS Code Excalidraw extension and keeps editing by hand. Elements (rectangle/diamond/ellipse/text/arrow/line) are assembled with the Python standard library `json`; the hand-drawn look comes from roughness=1 plus the Excalifont font. Text is bound into containers (containerId/boundElements) and arrows are bound to both end nodes (startBinding/endBinding + focus/gap). Deliver the .excalidraw file with [SEND:<absolute-path>]. LOAD when the user wants an editable hand-drawn diagram: system architecture, service/component relationships, business or code flowcharts, sequence/interaction diagrams, mind-map style block diagrams, or turning a description into an Excalidraw canvas (e.g. \"把这段描述画成 Excalidraw\" / \"draw this as Excalidraw\"). NOT for a finished bitmap/poster (use image-generation), a dark vector architecture diagram as HTML (use architecture-diagram), a live collaborative canvas the agent watches while drawing (use the canvas tool with Excalidraw MCP), Mermaid/PlantUML text diagrams, or running local ComfyUI (comfyui)."
category: creative
---

# Excalidraw (hand-drawn diagrams: arch / flow / seq)

Generate **Excalidraw scene files** (`.excalidraw`, plain JSON) for architecture diagrams, flowcharts, and sequence diagrams, always in **hand-drawn style**. Write the output to the workspace and deliver it with `[SEND:<absolute-path>]`. The user opens it in **excalidraw.com**, the desktop app, or the **VS Code Excalidraw extension** and can keep dragging, recoloring, and adding nodes. That is this skill's core value over "a static picture": **the output is an editable canvas, not a bitmap**.

This skill builds JSON **with the Python standard library `json` only**. It **adds no dependency, wraps no resident tool, and writes no frontend**. All file IO goes through workspace `write`/`read` or `bash`.

> This is a how-to guide, not the only source of truth. The Excalidraw schema evolves between versions (current stable release `v0.18.x`, scene `version: 2`). Before concluding something does not work, check the official [json-schema docs](https://docs.excalidraw.com/docs/codebase/json-schema) and actually open the file in excalidraw.com. Do not apply fields from memory.

## When to use

The user wants **an editable hand-drawn block diagram**. Typical signals:

- **Architecture diagram (arch)**: boxes for services/modules/components plus connectors showing data flow, dependencies, and layers.
- **Flowchart (flow)**: start/end (rounded rectangle or ellipse), process steps (rectangle), decisions (diamond), arrowed connectors, Yes/No branches.
- **Sequence diagram (seq)**: participants (boxes at the top), lifelines (vertical dashed lines), horizontal message arrows (solid for calls, dashed for returns).
- **Block diagram / mind map**: boxes and lines radiating from a central node.
- "把这段描述画成 Excalidraw / 画个可以我自己接着改的示意图" ("draw this description as Excalidraw / draw a diagram I can keep editing myself").

**Do not use this skill:**
- For a **finished bitmap / illustration / poster** (png/jpg) → `image-generation` (`generate_image` tool).
- For a **dark vector-style architecture / cloud / infrastructure diagram** shown as a single HTML file → `architecture-diagram`.
- For a **live collaborative canvas the agent watches while drawing** (building shapes/connectors in real Excalidraw) → the `canvas_call` tool (see the `canvas-mcp` skill, connected to Excalidraw MCP).
- For **Mermaid / PlantUML** text-defined diagrams → write Mermaid directly (architecture-diagram also covers architecture-beta).
- For **running local ComfyUI** to generate images/video → `comfyui`.

> Tip: Excalidraw officially supports **Mermaid → Excalidraw** (the "Mermaid to Excalidraw" conversion). If the diagram is very regular and the user does not mind going through Mermaid, you can write Mermaid and have the user paste it into excalidraw.com to convert. This skill's main path, though, is **producing `.excalidraw` JSON directly**, which gives the best control and hand-drawn node styling.

## Mental model (understand this before writing)

A `.excalidraw` file = **a top-level envelope + one flat `elements` array**. There is no nested tree: grouping, container text, and arrow bindings are all expressed by **elements referencing each other by `id`**. Drawing = building a list of element objects, computing coordinates, and wiring up references.

Top-level envelope (fixed):

```json
{
  "type": "excalidraw",
  "version": 2,
  "source": "https://excalidraw.com",
  "elements": [ /* every element, in one flat array, in draw order (later ones cover earlier ones) */ ],
  "appState": { "gridSize": null, "viewBackgroundColor": "#ffffff" },
  "files": {}
}
```

- `type` must be `"excalidraw"`; use `2` for `version` and `"https://excalidraw.com"` for `source`.
- `elements` order = z-order; later elements draw on top. **Put a container before the text bound to it**, and **put arrows last as a rule** (overlapping nodes is fine; bindings depend on ids, not order).
- `files` is only for image elements; leave it `{}` for plain block diagrams.
- Keep `appState` minimal: no `collaborators`, `gridSize: null`.

**The hand-drawn look = two fields**: `roughness: 1` on every visible element (artist, with a shaky stroke; 0 = architect, straighter; 2 = cartoonist, more exaggerated), and `fontFamily: 5` on text (Excalifont, the handwriting font; 2 = Helvetica, 3 = Cascadia monospace).

## Common element fields (every element needs them)

All elements share this set of base fields. **A missing field causes rendering glitches at best and an unopenable file at worst.** Always provide all of them:

| Field | Value | Notes |
|---|---|---|
| `id` | unique string | Generate it yourself (see the helper below); references depend on it |
| `type` | `rectangle`/`diamond`/`ellipse`/`text`/`arrow`/`line`/`frame` | |
| `x`,`y` | number | Top-left canvas coordinate (y grows downward) |
| `width`,`height` | number | Bounding box size |
| `angle` | `0` | Rotation in radians |
| `strokeColor` | `"#1e1e1e"` | Stroke color (near-black by default) |
| `backgroundColor` | `"transparent"` or `"#a5d8ff"`, etc. | Fill color |
| `fillStyle` | `"solid"`/`"hachure"`/`"cross-hatch"` | hachure = hand-drawn diagonal fill, looks great |
| `strokeWidth` | `1` (thin) / `2` (bold) / `4` | |
| `strokeStyle` | `"solid"`/`"dashed"`/`"dotted"` | |
| `roughness` | `1` | **Key to the hand-drawn look**: 0/1/2 |
| `opacity` | `100` | 0–100 |
| `seed` | random positive integer | Fixes the stroke shape so rendering is stable |
| `version` | `1` | Element version number; 1 is fine |
| `versionNonce` | random positive integer | Used for collaboration reconciliation; give a random number |
| `index` | `null` | Fractional index; null for new elements (filled in on open) |
| `isDeleted` | `false` | |
| `groupIds` | `[]` | For grouping; elements in one group share a group id |
| `frameId` | `null` | |
| `boundElements` | `null` or `[{id,type}]` | **What is bound to me** (text, arrows pointing at me) |
| `updated` | millisecond timestamp | `int(time.time()*1000)` |
| `link` | `null` | |
| `locked` | `false` | |
| `roundness` | see notes | Corners: `null` square; `{"type":3}` adaptive rounded rectangle; `{"type":2}` linear/diamond |

Shape-specific fields:
- **text**: `text`, `originalText` (same as `text`), `fontSize` (20), `fontFamily` (**5** = Excalifont), `textAlign` (`left`/`center`/`right`), `verticalAlign` (`top`/`middle`), `containerId` (the container id when bound into one, otherwise `null`), `autoResize` (`true`), `lineHeight` (`1.25`).
- **arrow / line**: `points` (**array of points relative to x,y**, first point usually `[0,0]`), `startBinding`/`endBinding` (`null` or a binding object), `startArrowhead`/`endArrowhead` (`null`/`"arrow"`/`"triangle"`/`"dot"`, etc.), `elbowed` (arrows only; `false` = straight, `true` = right-angle elbow). line also has `polygon` (boolean).

## The two bindings (easiest to get wrong; read carefully)

Every Excalidraw "relationship" is an id cross-reference. Two of them must be written **in both directions**, or text/arrows will not follow when a node is dragged, and the file may even error.

### 1. Binding text into a container (a node's label)

To put text in a box and have it move with the box: point the text element's `containerId` at the container, **and** include that text in the container's `boundElements`.

- Text: `"containerId": "<container-id>"`, with `textAlign:"center"` and `verticalAlign:"middle"` (centered in the box). An approximate in-box `x/y/width/height` for the text is enough; Excalidraw re-positions it to the container on open.
- Container: `"boundElements": [{"type":"text","id":"<text-id>"}]`.

> If binding is a hassle, you can **skip it**: place the text as a standalone element centered on the box (`containerId:null`, compute the centered coordinates yourself). Binding re-flows text automatically when the container is dragged or resized; standalone text is simpler but does not follow. **Prefer binding for delivered diagrams.**

### 2. Binding an arrow to both end nodes (connectors)

To make both ends of an arrow "snap" to nodes and bend along when a node is dragged: point the arrow's `startBinding`/`endBinding` at the nodes, **and** add the arrow to each node's `boundElements`.

Binding object (stable release v0.18 format, **uses focus + gap**):

```json
"startBinding": { "elementId": "<start-node-id>", "focus": 0, "gap": 4 }
```

- `focus`: -1..1, the arrow's offset along the node edge (0 = centered, straighter line). 0 is the easiest choice.
- `gap`: space in px between the arrow end and the node edge; use `2`–`8`.
- Both end nodes must add `{"type":"arrow","id":"<arrow-id>"}` to their own `boundElements`.

> Version pitfall: Excalidraw's **main branch (unreleased)** changed bindings to `FixedPointBinding` (`fixedPoint` + `mode`). **For the excalidraw.com production site, use the `focus` + `gap` above** (stable v0.18 format, forward compatible). If arrows do not snap when opened for real, check the schema of the site's current version.
>
> Arrow `points` is an array of coordinates **relative to the arrow's own x,y**. Set the arrow's `x,y` near the start node's edge; the first point is `[0,0]` and the last is "the offset to the end". With bindings present, coordinates only need to be roughly right; Excalidraw recomputes the snap points from the bindings on open.

## Python generation recipe (the standard approach)

Run inline Python or a temporary script in `bash`, **standard library only** (`json`/`random`/`time`/`itertools`). The core is a `base()` helper that fills the common fields, then small factories such as `box()`/`text_in()`/`arrow()`, and finally `json.dump`.

```python
import json, random, time, itertools

_ids = ("el-%d" % i for i in itertools.count(1))   # stable, readable ids
def nid(): return next(_ids)
def rnd(): return random.randint(1, 2**31 - 1)
NOW = int(time.time() * 1000)

def base(**kw):
    d = dict(angle=0, strokeColor="#1e1e1e", backgroundColor="transparent",
             fillStyle="solid", strokeWidth=2, strokeStyle="solid",
             roughness=1, opacity=100, seed=rnd(), version=1, versionNonce=rnd(),
             index=None, isDeleted=False, groupIds=[], frameId=None,
             boundElements=None, updated=NOW, link=None, locked=False,
             roundness=None)
    d.update(kw); return d

def box(x, y, w=160, h=60, shape="rectangle", bg="transparent", rounded=True):
    return base(id=nid(), type=shape, x=x, y=y, width=w, height=h,
                backgroundColor=bg,
                roundness={"type": 3} if rounded and shape == "rectangle" else
                          ({"type": 2} if shape == "diamond" else None))

def label(cid, s, x, y, w, h, size=20):
    # centered text bound into the container
    return base(id=nid(), type="text", x=x + 12, y=y + h/2 - size/2,
                width=w - 24, height=size * 1.25, text=s, originalText=s,
                fontSize=size, fontFamily=5, textAlign="center",
                verticalAlign="middle", containerId=cid, autoResize=True,
                lineHeight=1.25)

def bind(container, *child_ids_types):
    container["boundElements"] = [{"type": t, "id": i} for i, t in child_ids_types]

def arrow(x1, y1, x2, y2, src=None, dst=None, dashed=False, head="arrow"):
    a = base(id=nid(), type="arrow", x=x1, y=y1, width=x2 - x1, height=y2 - y1,
             strokeStyle="dashed" if dashed else "solid",
             points=[[0, 0], [x2 - x1, y2 - y1]],
             startArrowhead=None, endArrowhead=head, elbowed=False,
             startBinding={"elementId": src, "focus": 0, "gap": 4} if src else None,
             endBinding={"elementId": dst, "focus": 0, "gap": 4} if dst else None)
    return a

def dump(elements, path):
    scene = {"type": "excalidraw", "version": 2,
             "source": "https://excalidraw.com", "elements": elements,
             "appState": {"gridSize": None, "viewBackgroundColor": "#ffffff"},
             "files": {}}
    with open(path, "w", encoding="utf-8") as f:
        json.dump(scene, f, ensure_ascii=False, indent=2)
```

**Usage**: build nodes → build the text bound into them → `bind(...)` on each node to register its text and connected arrows → build arrows (with start/end bindings) → put all elements in a list in z-order → `dump`.

### Example 1: architecture diagram (arch)

Three layers: client → API gateway → service, with the service connected to a database. Boxes + hand-drawn fill colors + bound arrows.

```python
els = []
def node(x, y, s, bg, w=180, h=64):
    b = box(x, y, w, h, bg=bg); t = label(b["id"], s, x, y, w, h)
    els.extend([b, t]); return b, t

client, _ = node(60,  40, "Web / Mobile", "#a5d8ff")
gw,     _ = node(60, 180, "API Gateway",  "#b2f2bb")
svc,    _ = node(60, 320, "Order Service","#ffec99")
db,     _ = node(320, 320, "PostgreSQL",  "#ffc9c9")

a1 = arrow(150, 104, 150, 180, src=client["id"], dst=gw["id"])
a2 = arrow(150, 244, 150, 320, src=gw["id"],     dst=svc["id"])
a3 = arrow(240, 352, 320, 352, src=svc["id"],    dst=db["id"])
# register both ways: each node records the arrows attached to it and its own text
bind(client, (client_t_id := els[1]["id"], "text"), (a1["id"], "arrow"))
# ↑ for brevity, real code binds each after node() returns; the key is that node.boundElements holds its text and every attached arrow
els += [a1, a2, a3]
dump(els, "/abs/path/arch.excalidraw")
```

> In practice, register `boundElements` thoroughly: for each node, collect its text id plus the ids of every arrow that uses it as src/dst, and call `bind()` once. Incomplete bindings do not stop the file from opening, but lines will not follow when dragged.

### Example 2: flowchart (flow)

Rounded rectangles for start/end, rectangles for processing, **diamonds for decisions** (`shape="diamond"`), plus Yes/No branch arrows (you can bind a text to an arrow as its label).

```python
els = []
start, _ = node(120,  40, "开始", "#b2f2bb", w=120, h=50)   # a rounded rectangle as the start
step,  _ = node(100, 150, "读取输入", "#a5d8ff", w=160, h=60)
dec = box(110, 270, 140, 100, shape="diamond", bg="#ffec99")
dect = label(dec["id"], "有效?", 110, 270, 140, 100); els += [dec, dect]
ok,   _ = node(320, 285, "处理并保存", "#b2f2bb", w=160, h=60)
end,  _ = node(90,  430, "结束", "#ffc9c9", w=120, h=50)

els += [
  arrow(180,  90, 180, 150, src=start["id"], dst=step["id"]),
  arrow(180, 210, 180, 270, src=step["id"],  dst=dec["id"]),
  arrow(250, 320, 320, 315, src=dec["id"],   dst=ok["id"]),    # Yes →
  arrow(150, 370, 150, 430, src=dec["id"],   dst=end["id"]),   # No ↓
]
dump(els, "/abs/path/flow.excalidraw")
```

Branch labels: place a standalone text (`containerId:null`) reading "Yes"/"No" near the arrow's midpoint, or bind it into the arrow's `boundElements` (`type:"text"`).

### Example 3: sequence diagram (seq)

Participant boxes at the top + downward **dashed lifelines** (`type:"line"`, dashed) + horizontal **message arrows** (solid = call, dashed = return). Sequence diagram nodes need no mutual binding; what matters is aligned coordinates.

```python
els = []
actors = ["User", "API", "DB"]
xs = [100, 340, 580]
for name, x in zip(actors, xs):
    b = box(x-70, 30, 140, 50, bg="#a5d8ff"); els += [b, label(b["id"], name, x-70, 30, 140, 50)]
    # lifeline: a dashed line from the box bottom down to y=520
    els.append(base(id=nid(), type="line", x=x, y=80, width=0, height=440,
                    strokeStyle="dashed", strokeColor="#868e96",
                    points=[[0,0],[0,440]], startArrowhead=None, endArrowhead=None,
                    elbowed=False))
def msg(x1, x2, y, s, ret=False):
    a = arrow(x1, y, x2, y, dashed=ret)          # messages are not bound to lifelines; just a horizontal line
    els.append(a)
    els.append(base(id=nid(), type="text", x=min(x1,x2)+10, y=y-22,
                    width=abs(x2-x1)-20, height=20, text=s, originalText=s,
                    fontSize=16, fontFamily=5, textAlign="center",
                    verticalAlign="top", containerId=None, autoResize=True, lineHeight=1.25))
msg(100, 340, 140, "GET /orders")
msg(340, 580, 200, "SELECT *")
msg(580, 340, 260, "rows", ret=True)
msg(340, 100, 320, "200 OK", ret=True)
dump(els, "/abs/path/seq.excalidraw")
```

## Verify (required before delivery)

After generating, **always** verify the file is valid JSON with the right structure. Never send a broken file to the user:

```bash
python -c "import json,sys; d=json.load(open(sys.argv[1],encoding='utf-8')); \
assert d['type']=='excalidraw' and d['version']==2 and isinstance(d['elements'],list); \
ids={e['id'] for e in d['elements']}; \
print('ok', len(d['elements']),'elements'); \
[print('WARN dangling containerId',e['id']) for e in d['elements'] if e.get('containerId') and e['containerId'] not in ids]" /abs/path/x.excalidraw
```

- The JSON passes `json.load`, and top-level `type/version/elements` are all present.
- Every id referenced by `containerId`, `startBinding.elementId`, `endBinding.elementId`, and `boundElements[].id` **actually exists** in elements (dangling references cause rendering glitches).
- When possible, suggest the user drag the file into excalidraw.com to confirm. The agent cannot render it, so **opening it for real is the final test**.

## Safety / delivery

- **Write the output to the workspace (absolute path) and deliver it with `[SEND:<absolute-path>]`.** Do not paste the whole JSON into the chat body (unless the user explicitly wants the source).
- Use the **`.excalidraw`** extension (`.json` also works, but `.excalidraw` is recognized directly by the extension and the site).
- Purely local file generation: **no network exposure, no auth surface, no new dependencies**. Fonts (Excalifont, etc.) ship with Excalidraw when it opens the file; the agent does not provide them.
- Use the user's text and labels as given. If they contain obvious PII and only placeholders are needed, use generic names (such as Service A / User).

