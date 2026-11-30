---
name: speech-to-text
description: Transcribe an uploaded WAV, PCM, or MP3 file through iFLYTEK speech_to_text. LOAD when the user sends voice/audio or asks for STT, transcription, or speech recognition.
category: media
---

# Speech to text (iFLYTEK dictation)

## When to use

- The user uploads speech or audio and asks for it as text.
- The message contains `[RECV:<absolute-path>]` and the file is WAV, PCM, or MP3.
- The user explicitly asks for STT, speech recognition, or transcribing a recording.

## Steps

1. Take the absolute audio path from the `[RECV:]` marker.
2. Call `speech_to_text(audio_path=...)`.
3. Parse the JSON the tool returns.
4. Answer with `text` only when `ok: true`. When `ok: false`, report `message` as is.

## Fixed endpoint and environment variables

The tool always calls the iFLYTEK streaming dictation API:

- Endpoint: `wss://iat-api.xfyun.cn/v2/iat`
- Domain: `iat`
- Maximum audio length: 60 seconds

Credentials are read only from the Gateway process environment. Never pass them as tool arguments or in chat:

- `XFYUN_STT_APP_ID`
- `XFYUN_STT_API_KEY`
- `XFYUN_STT_API_SECRET`

The shared fallbacks `XFYUN_APP_ID`, `XFYUN_API_KEY`, and `XFYUN_API_SECRET` also work.

## Relation to the frontend

The tool needs no upload endpoint of its own. After a channel such as the Web Console or Telegram receives a file, it saves the file locally and emits `[RECV:<absolute-path>]`. Pass that path to the tool.
