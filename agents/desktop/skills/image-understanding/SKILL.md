---
name: image-understanding
description: Image-to-text via describe_image — use image path + question, never read bitmaps for vision. LOAD when the user uploads an image or asks what is in a picture.
category: media
---

# Image understanding (`图生文`, image-to-text)

## What it is

**Image-to-text = the `describe_image` tool.** The agent provides the **absolute image path** and **what to ask**. The tool reads the bytes inside its helper and calls the **second VISION API** (BYOK). If it is not configured or cannot connect → **`ok: false`**.

| You do | The tool does |
|---------|---------|
| `[RECV:path]` → `image_path` | Validates the path, format and size |
| User intent → `question` | Reads the bytes → vision API |
| Answer the user from the returned `text` | Returns `ok`, `text`, `backend`, … |

**Forbidden:** using `read` on PNG/JPG or other bitmaps as image recognition; making up your own "image description" as input before calling the tool (that is hallucination, not looking at the image).

---

## When to use

- The user uploads an image or gives `[RECV:<absolute-path>]`.  
- 「图里有什么」「读截图里的字」「描述这张图」 ("what is in the picture", "read the text in the screenshot", "describe this image").  
- A later task depends on the **pixel content** (not just the file name).

**Do not use this skill** when the user wants to **generate a new image** (use `image-generation` + `generate_image`), or when the file is plain text or SVG source (`read` works).

---

## Recipe

### Step 0: prepare the inputs

| Parameter | Notes |
|------|------|
| `image_path` | The **absolute path** from the Channel, or a path in the workspace confirmed to exist |
| `question` | What to ask; an empty string = the default "describe this image in detail" |

**question examples**

| User says | `question` (illustrative) |
|--------|-------------------|
| 这张图是什么 | (leave empty, use the default) |
| 图里有几个字 | `Read and transcribe all visible text in this image.` |
| 适合当壁纸吗 | `Describe the scene and whether it works as a desktop wallpaper.` |

### Step 1: call `describe_image`

```text
describe_image(
  image_path="D:/absolute/path/to/upload.png",
  question=""
)
```

### Step 2: parse the returned JSON

| Field | Meaning |
|------|------|
| `ok` | Quote `text` only when `true` |
| `text` | The text the model generated |
| `backend` | `api` on success |
| `message` | Error or extra information |
| `image_path` | The absolute path actually processed |

`ok: false` → explain the `message` (usually the multimodal API is not configured). Do not make up the image content.

### Step 3: reply to the user

- Build the answer from **`text`**. Do not add details that are not in `text`.  
- When `ok: false`: relay the `message` and guide the user to check the second multimodal API config.

---

## The second multimodal API (BYOK; separate from the Gateway's main chat AI)

Configure ``.env.multimodal`` at the workspace root (``MINIMAX_API_KEY`` and the rest). The tool loads it automatically.

| Variable | Required | Notes |
|------|------|------|
| `MINIMAX_API_KEY` | Yes | Pay-as-you-go 「接口密钥」 (API key) |
| `MINIMAX_API_HOST` | No | Default `https://api.minimaxi.com` |
| `VISION_MODEL` | No | Default `MiniMax-M3` |

Not configured, a placeholder, or an HTTP failure → **`ok: false`**.

---

## Responsibility boundaries

| Symptom | Layer |
|------|-----|
| Used `read` on a bitmap | Skill / agent |
| `ok: false`, multimodal API not configured | Tool / environment |
| The answer does not match `text` | Agent hallucination |
| `image not found` | Wrong path |

---

## Relation to text-to-image

| | Text-to-image | Image-to-text |
|--|--------|--------|
| Tool | `generate_image` | `describe_image` |
| Input | `description` (+ optional reference images) | `image_path` + `question` |
| Output | Image `path` | `text` |
| API env | `IMAGE_GEN_*` / `MINIMAX_*` | `VISION_*` / `MINIMAX_*` |
