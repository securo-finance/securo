# 0066. Voice input in the chat is transcribed by a server the operator picks, and the text is reviewed before sending

- Status: Accepted
- Date: 2026-12-03
- Extends: [0014](0014-ai-agents-module.md)

## Context

Typing a question to the assistant on a phone, or while holding a receipt, is slower than saying it. Voice input needs speech recognition somewhere. The browser's own Web Speech API needs no setup, but Chrome sends the audio to Google and Firefox does not offer it, which breaks the rule that nothing leaves the operator's machines unless they chose a provider. Running a speech model inside the backend would add a heavy dependency to every install, used or not.

## Decision

- The browser records one clip with `MediaRecorder` (WebM/Opus, MP4/AAC on Safari) and posts it to `POST /api/agents/transcriptions`, which sends it to an OpenAI-shaped `{base}/audio/transcriptions` endpoint and answers `{text}`. That one API is spoken by OpenAI and Groq and by self-hosted servers (speaches, LocalAI, whisper.cpp's server), so the operator decides where audio goes with `AGENTS_TRANSCRIPTION_BASE_URL`. The Web Speech API is not used.
- Off by default. `AGENTS_TRANSCRIPTION_PROVIDER` unset means `/api/agents/info` answers `voice_input: false`, the chat shows no microphone, and the route answers 404 without contacting anything. It lives in the agents module, so with `AGENTS_ENABLED` off none of it is imported.
- The transcript goes into the message box, after anything already typed, and is not sent on its own. Speech recognition gets amounts, dates and payee names wrong often enough that sending blind would put wrong questions, and wrong proposed transactions, in front of the agent.
- Nothing is stored. The clip is read into memory for the request, capped at `AGENTS_TRANSCRIPTION_MAX_FILE_SIZE_MB` (read one byte past the cap, so an oversized upload is refused without reading it all), and the browser stops recording after two minutes and releases the microphone as soon as the clip ends.
- The route is write-gated like the chat (a viewer has no chat to send the text to) and rate limited with the chat's ceiling in a bucket of its own.
- The person's interface language is sent as a hint (`pt-BR` becomes `pt`); an unrecognized value is dropped and the server detects the language.
- A refusal or failure from the transcription server reaches the person as a fixed message (502); the server's own answer goes to the log only, since it can echo keys or account details.

## Consequences

- Voice input needs a transcription server. The private path is a self-hosted one, which the operator runs next to Securo; Securo does not ship one.
- One instance-wide server and key: there is no per-person transcription connection, so on a shared instance everyone's audio goes to the same place, which the operator chose.
- Recording needs a secure context (HTTPS or localhost) in every browser; on plain HTTP over the network the microphone is unavailable and the button stays hidden.

## Enforced by

`backend/tests/test_agents_transcription.py`: off by default with no request made, the request sent to the configured server (URL, key, model, language hint), no key header without a key, unsupported, empty and oversized clips refused before sending, upstream failures answered 502 without the upstream text, the viewer and anonymous refused, and the language and type mappings. `frontend/src/components/agents/voice-input-button.test.tsx`: record, stop, transcribe and hand back the text with the microphone released; cancel sends nothing; a double click opens one microphone stream; a blocked microphone and a failed transcription explained in the person's language.
