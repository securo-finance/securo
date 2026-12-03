# 0066. Voice input in the chat is transcribed by a connection the workspace owner picks, and the text is reviewed before sending

- Status: Accepted
- Date: 2026-12-03
- Extends: [0014](0014-ai-agents-module.md), [0037](0037-document-reading.md)

## Context

Typing a question to the assistant on a phone, or while holding a receipt, is slower than saying it. Voice input needs speech recognition somewhere. The browser's own Web Speech API needs no setup, but Chrome sends the audio to Google and Firefox does not offer it, which breaks the rule that nothing leaves the operator's machines unless someone chose a provider. Running a speech model inside the backend would add a heavy dependency to every install, used or not. Document reading ([0037](0037-document-reading.md)) already settled where a model call of this kind is configured: in the app, with one of the LLM connections people manage under Agents, not in environment variables.

## Decision

- The browser records one clip with `MediaRecorder` (WebM/Opus, MP4/AAC on Safari) and posts it to `POST /api/agents/transcriptions`, which sends it to the `{base}/audio/transcriptions` endpoint of the workspace's chosen connection and answers `{text}`. The Web Speech API is not used.
- A workspace owner picks the connection under **Workspace settings → Voice input**, next to document reading, from their own connections, plus a transcription model (`whisper-1` when empty, since a connection's default model is a chat model). Only the `openai` and `openai_compatible` kinds have that endpoint; OpenAI, Groq and the self-hosted servers (speaches, LocalAI, whisper.cpp's server) all speak it, so the owner decides where audio goes. Ollama and Anthropic connections are refused. The choice is stored in `workspace_voice_input_settings`, without a foreign key to the agents tables, like `workspace_document_ai_settings`, and is left out of backups for the same reason: connections are not backed up either.
- In the interface the connections are called **AI providers**: what someone adds is a provider (a URL and a key), not a model. Each feature picks its own model from a provider: an agent its chat model, document reading its reading model, voice input its transcription model. So one key serves every use, and the Agents → AI providers page shows on each provider what it can do, from its kind (Chat, Documents, and Voice for the OpenAI-shaped kinds), which of those the current workspace uses it for, and a "Use for voice input" action next to "Use for document reading". The API and the database keep the name `connections`.
- There are no environment variables for it. With no connection picked, `GET /api/agents/voice-input/status` answers `enabled: false`, the chat shows no microphone, and the transcription route answers 404 without contacting anything. A connection deleted since, or whose owner left the workspace, turns voice input off, as for document reading. It lives in the agents module and, like document reading, is off on a managed instance, which offers no connections of one's own ([0064](0064-managed-instance-one-assistant-per-workspace.md)); `/api/info` reports it as `voice_input`.
- The transcript goes into the message box, after anything already typed, and is not sent on its own. Speech recognition gets amounts, dates and payee names wrong often enough that sending blind would put wrong questions, and wrong proposed transactions, in front of the agent.
- Nothing is stored. The clip is read into memory for the request, capped at 10 MB (read one byte past the cap, so an oversized upload is refused without reading it all), and the browser stops recording after two minutes and releases the microphone as soon as the clip ends.
- The transcription route is write-gated like the chat (a viewer has no chat to send the text to) and rate limited with the chat's ceiling in a bucket of its own. Reading and changing the setting is for owners; any member can read the status.
- The person's interface language is sent as a hint (`pt-BR` becomes `pt`); an unrecognized value is dropped and the server detects the language.
- A refusal or failure from the transcription server reaches the person as a fixed message (502); the server's own answer goes to the log only, since it can echo keys or account details.

## Consequences

- Voice input needs a transcription server reachable through a connection. The private path is a self-hosted one, added as an OpenAI-compatible connection; Securo does not ship one.
- Everyone in a workspace transcribes through the owner's connection and key, which the owner chose, as with document reading.
- Recording needs a secure context (HTTPS or localhost) in every browser; on plain HTTP over the network the microphone is unavailable and the button stays hidden.

## Enforced by

`backend/tests/test_agents_transcription.py`: off until a connection is picked, with no request made; an owner picking only their own connection, the `whisper-1` default, a model of its own and turning it off; Ollama and Anthropic connections refused; the setting owner-only while members read the status; a deleted connection turning it off; off on a managed instance; the request sent to the connection's server (URL with `/v1` added to a bare host, the OpenAI URL by default, key, model, language hint) and no key header without a key; unsupported, empty and oversized clips refused before sending; upstream failures answered 502 without the upstream text; the viewer and anonymous refused; the language and type mappings. `backend/tests/api_contract/`: the new routes. `frontend/src/lib/provider-capabilities.test.ts`: voice only for the OpenAI-shaped kinds. `frontend/src/components/voice-input-settings-section.test.tsx`: only providers that can transcribe offered, the pick saved, the link to connections when none can, the connection in use shown. `frontend/src/components/agents/voice-input-button.test.tsx`: record, stop, transcribe and hand back the text with the microphone released; cancel sends nothing; a double click opens one microphone stream; a blocked microphone and a failed transcription explained in the person's language.
