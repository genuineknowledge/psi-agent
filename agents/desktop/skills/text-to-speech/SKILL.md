---
name: text-to-speech
description: Generate an MP3 through iFLYTEK text_to_speech and deliver it with [SEND:]. LOAD when the user asks to read text aloud, synthesize speech, or create a voice file.
category: media
---

# Text to speech (iFLYTEK online TTS)

## When to use

- The user asks to read text aloud or convert text to speech, for example "读出来", "念出来" ("read it out") or "文字转语音" ("text to speech"), or asks for TTS.
- The user needs a voice file to download, send or play.

## Steps

1. Prepare the plain text to read.
2. Call `text_to_speech(text=...)`.
3. Parse the JSON the tool returns.
4. **If there is a file, SEND it (hard rule).** When `ok: true`, put `[SEND:<path>]` **on its own line** in the final reply, using the absolute `path` returned. Writing to disk is not sending to the user. Do not stop at "已生成" ("generated"). Do not wait for the user to say "发给我" ("send it to me").
5. When `ok: false`, explain the `message`. Do not pretend it succeeded, and do not emit `[SEND:]`.

## Fixed endpoint and environment variables

The tool always calls iFLYTEK online speech synthesis:

- Endpoint: `wss://tts-api.xfyun.cn/v2/tts`
- Output: MP3, 16kHz
- Default basic voice (VCN): `xiaoyan`

Credentials are read only from the Gateway process environment:

- `XFYUN_TTS_APP_ID`
- `XFYUN_TTS_API_KEY`
- `XFYUN_TTS_API_SECRET`

Shared fallbacks are also supported: `XFYUN_APP_ID`, `XFYUN_API_KEY`, `XFYUN_API_SECRET`.

A non-default `voice` must already be authorized in the iFLYTEK console. Never write keys into a skill, a tool, a commit or the chat.

## Frontend

The tool writes the MP3 into the workspace, and the agent hands it to the existing Channel with `[SEND:<absolute-path>]`. A future frontend settings page only needs to inject the credentials into the same process environment variables. The tool signature does not change.
