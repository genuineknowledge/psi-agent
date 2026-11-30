---
name: image-generation
description: Text-to-image (and reference-based edits) via generate_image — distill user intent to a scene description, call the tool, deliver with [SEND:]. LOAD when the user wants a picture, illustration, icon, or image file.
category: media
---

# Image generation (`文生图`, text-to-image)

## What it is

**Text-to-image = the `generate_image` tool.** The agent provides a **scene description** (plus optional reference image paths), and the tool generates the image through the **second IMAGE_GEN API** (BYOK). If it is not configured or cannot connect → **`ok: false`**.

| You do | The tool does |
|---------|---------|
| User's words → `description` | Validates input, reads the IMAGE_GEN env, calls the API |
| Optional: reference image paths → `reference_images` | Calls `/images/generations` (text-to-image) |
| Read the JSON → explain + **must** `[SEND:path]`, or report the error | Returns `ok`, `path`, `backend`, … |

**Forbidden:** putting the user's raw request (「请帮我画一只猫」, "please draw me a cat") straight into `description`; using `read` / `bash` instead of generating; pasting large image bytes into the conversation instead of delivering a file.

---

## When to use

- The user wants to **generate an image**: an illustration, icon, diagram, accompanying picture, avatar concept and so on.
- The task output should be an **image file** (delivered with `[SEND:]`).
- The user provides a reference image and asks to **change the style / make a variant** (`reference_images` is not empty).

**Do not use this skill** when the user only wants a text explanation of how to draw, only wants SVG/code drawing with no raster file, or wants to **understand an existing image** (use `skills/image-understanding/SKILL.md` + `describe_image`).

---

## The second multimodal API (BYOK; separate from the Gateway's main chat AI)

The tool helper reads credentials from the variables below. **The agent does not pass a key** and does not ask the user for a key in the conversation.  
The user should fill in ``MINIMAX_API_KEY`` and the rest in ``.env.multimodal`` at the workspace root.  
If the key is missing, follow ``skills/env-api-key-setup/SKILL.md`` (write a placeholder config file first, then let the user fill it in). Never say "send me the key".

| Variable | Required | Notes |
|------|------|------|
| `MINIMAX_API_KEY` | Yes | Pay-as-you-go 「接口密钥」 (API key), shared with text-to-image |
| `MINIMAX_API_HOST` | No | Default `https://api.minimaxi.com` |
| `IMAGE_GEN_MODEL` | No | Default `image-01` → `POST /v1/image_generation` |
| `IMAGE_GEN_BACKEND` | (Deprecated, ignored) | Legacy field; now it is API or an error |

Not configured, still a placeholder (such as `YOUR_*_HERE`), or an HTTP failure → **`ok: false`**, with `message` giving the reason. **Do not** `[SEND:]`; guide the user to check the multimodal API config.
---

## Recipe

### Step 0: write the `description` (before calling, required)

Turn the user's intent into a **drawable scene description**, not a task request.

| Keep | Remove |
|------|------|
| Subject, count, pose | 「请帮我画」「能不能」「生成一张图」 ("please draw", "could you", "generate an image") |
| Setting, background, lighting | Chat unrelated to the picture |
| Style (realistic / flat / watercolor, etc.) | |
| Exclusions (no text, no watermark) | |

**Examples**

| User says | `description` (illustrative) |
|--------|---------------------|
| 请帮我画一只猫 | `a fluffy orange tabby cat, sitting, soft daylight, simple background` |
| 赛博朋克城市夜景壁纸 | `cyberpunk city at night, neon lights, rain reflections, wide wallpaper composition, cinematic` |
| 把这张图改成水彩风 (with `[RECV:path]` given) | `watercolor painting style, soft edges, pastel tones` + `reference_images` |

The description can be **English or Chinese**. Make it specific and drawable; avoid vague phrases ("a nice picture").

### Step 1: reference images (optional)

If the user sent an image via `[RECV:<absolute-path>]`, or a path already exists in the workspace:

- Confirm the path exists (`list_dir` / the absolute path the user gave).  
- Fill `reference_images` with a **JSON string** holding an array of paths, for example `'["D:/path/to/ref.png"]'`.  
- Write in `description` **what it should become** (image-to-image / restyle), not a restatement of the reference image.  

An empty string `""` or `'[]'` means pure text-to-image.

### Step 2: call `generate_image`

| Parameter | Required | Notes |
|------|------|------|
| `description` | Yes | The scene description from Step 0 |
| `reference_images` | No | JSON string of a path array; default `""` |
| `output_path` | No | Output file path; empty means `generated/images/gen-*.png` |
| `width` | No | Width in pixels; `0` = default 512 |
| `height` | No | Height in pixels; `0` = default 512 |
| `seed` | No | `-1` = random; a fixed integer reproduces output for the same description |

**Example call (text-to-image)**

```text
generate_image(
  description="a fluffy orange tabby cat, sitting, soft daylight, simple background"
)
```

**Example call (restyle from a reference image)**

```text
generate_image(
  description="watercolor style, soft pastel tones",
  reference_images='["D:/workspace/uploads/ref.png"]'
)
```

### Step 3: parse the returned JSON

The tool returns **one JSON string** (not markdown). After parsing, check:

| Field | Meaning |
|------|------|
| `ok` | Deliver the image only when `true` |
| `path` | **Absolute path** of the image (for `[SEND:]`) |
| `mode` | `text_to_image` or `image_to_image` |
| `seed` | The seed used (change it when retrying) |
| `width` / `height` | Output size |
| `backend` | `api` on success |
| `message` | Error or extra information |

`ok: false` → explain the `message` to the user (usually the multimodal API is not configured or upstream returned an error). **Do not** `[SEND:]` and do not pretend it succeeded.

### Step 4: deliver (if there is a file, SEND it; hard rule)

1. In **1–3 sentences**, say what was drawn and the key parameters (if the user cares about size or style).  
2. **When `ok: true` you must** send the file on its own line, using the `path` from the JSON. Writing to disk is not sending it to the user. Do not stop at "generated", and do not wait for the user to say "send it to me":

```text
[SEND:D:/absolute/path/to/image.png]
```

3. **Do not** also paste the whole image as base64 or a long pixel description in the conversation.

### Step 5: retry when the user is not satisfied

1. **Change `description` first** (more specific subject, style, composition, exclusions).  
2. Then change **`seed`** (a different image for the same description).  
3. With reference images, check that the `reference_images` paths are correct.  
4. **Do not** call repeatedly without changing parameters.

---

## Responsibility boundaries (troubleshooting)

| Symptom | Layer |
|------|-----|
| `description` is still 「请帮我画…」 ("please draw…") | Skill / agent: Step 0 was skipped |
| `ok: false`, multimodal API not configured | Tool / environment: guide the user to fill in `.env.multimodal` |
| `ok: false`, empty description or invalid JSON | Tool validation: check the inputs |
| A real backend, but the image does not match | Change `description` or `seed` |
| The file exists but the user did not get it | The agent forgot the Step 4 `[SEND:]` |

---

## Limits consistent with the tool docs

**Do not** pass these to `generate_image` (they are handled inside the tool/helper):

- token, embedding, steps, cfg, sampler  
- API key, base_url (injected by env / later by the Gateway)  
- The user's unedited full request  

The tool contract is in the tool docstring; **the skill's inputs and outputs are unchanged**.
