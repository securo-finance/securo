# 0067. Files attached in the agent chat are read for one request and never kept

- Status: Accepted
- Date: 2026-12-03
- Extends: [0014](0014-ai-agents-module.md), [0037](0037-document-reading.md)

## Context

People want to hand the assistant a receipt photo or a PDF and ask about it, or have it recorded. The providers already take images (document reading sends them), and the agent already drafts changes through `propose_*` tools that the person confirms. What was missing was a way to send a file with a chat message, and a decision about what happens to it.

## Decision

- A chat message carries up to three files, photos (PNG, JPEG, WebP) or PDFs, 10 MB together: the proxy in front of the API takes 15 MB per request and base64 adds a third. They travel base64 encoded in the chat request, so a refused file answers with a status before the stream opens and leaves no half-sent message.
- The bytes decide what a file is (`sniff`), not its name or the type the browser claimed. A photo goes to the model as an image, normalized like document reading does. A PDF goes as its text, page by page, cut at 30,000 characters; a scanned one, with no text, goes as images of its first four pages. A password protected or unreadable file is refused with a message.
- Nothing is stored. The files live in memory for the request. The message keeps only each file's name, kind and size (`agent_messages.attachments`), so the history shows what was sent. In later turns the model sees a note that the file was attached and is no longer available, not the file.
- The model is told what to do with a file: a receipt or an invoice is offered for recording through the `propose_*` tools, which the person confirms as always; a bank statement with many lines is pointed to the Import page instead of being proposed line by line. Handing a statement straight to the import review is a later change.
- A model that reads no images answers a photo with a plain message saying so, instead of the provider's error.
- A photo shows as a thumbnail in the composer and in the message, and any file opens larger on click, a PDF in the browser's own viewer. The previews are blob URLs the browser makes from the file the person picked: nothing is uploaded or stored for them, and they are freed when the chat closes, so a message from an earlier session shows the file's name only.
- The composer is two rows: the message across the whole width, the actions (attach, send) below it, so a new action does not take room from the text. The side panel is 560 px wide from the `md` breakpoint.

## Consequences

- A file cannot be asked about again in a later turn without attaching it again.
- Every attached page costs tokens on the agent's own provider; the caps above bound it.
- The file reaches the agent's provider. With a local model (Ollama, a self-hosted server), it never leaves the machine.

## Enforced by

`backend/tests/test_agents_chat_attachments.py`: a photo sent as an image, a PDF as its text, a scanned PDF as page images, the bytes deciding the kind, the size cap, a message needing text or a file and at most three files, the model seeing the file while the stored message keeps only its name and the next turn only a note, a model without vision answered plainly, and a refused file answered before the stream. `frontend/src/lib/chat-attachments.test.ts` and `frontend/src/components/global-chat-panel.test.tsx`: the kinds, count and size refused on the client, a photo sent base64 encoded with an empty message, its thumbnail and larger preview made in the browser, and the composer cleared after sending.
