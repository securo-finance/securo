# 0068. An agent's answer runs on its own, and any browser follows it

- Status: Accepted
- Date: 2026-12-03
- Extends: [0014](0014-ai-agents-module.md), [0067](0067-files-in-the-agent-chat.md)

## Context

The chat ran the agent inside the HTTP request that streamed its answer. When the browser went away (a closed tab, a reload, a dropped network, the phone locking), the server cancelled the request and the agent stopped mid-answer: what it had not yet saved was lost, and nothing told the person. Closing the chat panel kept the request going while the tab stayed open, but reopening it showed no sign that the agent was still working. Agents will also start on their own (scheduled routines), with no browser at all, so running an answer cannot depend on someone watching it.

## Decision

- Sending a message starts a **run**: the agent's turn, executed by a background task in the API process with a database session of its own, until it finishes. The HTTP request only follows it. The browser going away no longer stops the agent.
- Every event of the run (text, tool call, tool result, error, done) is appended to a Redis stream for that run (`agentrun:{id}:events`), kept for six hours and capped in length. Any browser of anyone who can read the conversation follows a run from its start, or from the last event it saw, with `GET /api/agents/runs/{id}/events?after=`. `POST /chat` answers with that same stream, so a single path serves the first browser and every later one.
- A conversation has at most one run going (`agentconv:{id}:run`); a second message while it runs is refused with 409, and the chat sends nothing until the run ends. `GET /api/agents/conversations/{id}/run` says whether one is going, so a chat that opens on the conversation (reopened panel, another browser) shows the answer arriving.
- A run can be stopped (`POST /api/agents/runs/{id}/cancel`, write access). The stop is a flag in Redis that the run's own heartbeat reads, so it reaches the run whichever API process runs it. What the agent saved before the stop stays; the run ends as `cancelled`.
- The run writes a heartbeat every few seconds. A run whose heartbeat is older than 30 seconds is reported as `interrupted` (the API process restarted under it, a deploy), and its followers are told so instead of waiting forever.
- The chat runs in the API process, not in a Celery worker, because a message's files stay in memory (ADR 0067): handing them to a worker would put them through Redis, which may write them to disk. The run's core (`execute_run`) does not depend on where it is called from, so a scheduled routine, which has no files, will call it from a Celery task.
- The agent button shows that work is going on. Each run records what it is doing (`thinking`, `writing`, `tool:<name>`) only when that changes, and `GET /api/agents/runs/active` lists the person's runs in the workspace (`agentuser:{user}:{workspace}:runs`). While any runs, the button moves (a beacon on the icon) and hovering it shows each run: what it was asked, what it is doing and for how long. A click opens its conversation.
- Answers the person has not seen are counted on the button, like the notifications bell. A conversation keeps the last message its owner saw (`agent_conversations.last_read_ordinal`, a position rather than a time, so two messages written in the same instant are told apart; migration 151, existing ones start as read). An assistant message with text after it is unread, unless its run is still going (then it shows as working). The chat marks a conversation read up to the last message it shows, once that finished answer is on screen in a visible tab (`POST /api/agents/conversations/{id}/read` with `through`), so an answer finished meanwhile in another browser stays unread, so an answer watched as it arrived never counts; only the owner's reading counts, and the endpoint changes nothing of the workspace.
- Run state lives in Redis only. A run's lasting record is the conversation's messages, which the executor saves round by round as before.

## Consequences

- Closing the tab, reloading or losing the network no longer loses the answer; reopening the chat, in any browser, follows it to the end.
- A restart of the API process still ends the runs it holds, and they show as interrupted. Moving chat runs to a worker would need the files moved out of memory first.
- Redis is required for the chat; it already is part of every install.
- Two browsers of the same person, or two members of a workspace, see the same answer arrive.

## Enforced by

`backend/tests/test_agents_runs.py`: a run finishes and saves its answer without anyone following it; its events are replayed in order from the start or after a given event; a second message during a run is refused with 409; the active run of a conversation is reported and cleared when it ends; a stop ends it as cancelled and keeps what was saved; a stale heartbeat reads as interrupted; another workspace cannot follow or stop it; the person's running runs are listed with what each is doing, and only theirs; an answer not yet seen is unread until the chat shows it, a running one is not, and only the owner's reading counts. `frontend/src/components/global-chat-panel.test.tsx`: a chat that opens on a conversation with a run going follows it, Stop cancels it, a dropped stream is followed again from its last event, and a shown answer is marked read. `frontend/src/components/agents/agent-button.test.tsx`: the button moves while a run works, the card says what each run is doing, and unread answers are counted and opened.
