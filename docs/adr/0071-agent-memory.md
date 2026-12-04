# 0071. Agent memory: what an agent learns, about each person and in general

- Status: Accepted
- Date: 2026-12-04
- Extends: [0014](0014-ai-agents-module.md), [0069](0069-mcp-servers-for-the-agents.md), [0070](0070-agent-routines.md)

## Context

An agent started every conversation from nothing: told on Monday that someone is paid on the 5th and likes short answers with a table, it asked again on Tuesday. Agents are shared by everyone in a workspace, so what one learns can be about the person talking (theirs alone) or about the workspace (useful to everyone). Other agent products keep a small memory read whole into every conversation, written by the agent while it talks.

## Decision

- An entry (`agent_memories`, migration 155) is one short statement of fact (at most 300 characters) that belongs to an agent. With `user_id` set it is about that person: read only in their conversations with the agent, listed and changed only by them, deleted with their account. With no `user_id` it is what the agent knows in general: read in everyone's conversations with it.
- Memory is small on purpose: at most 40 entries and 4,000 characters of each kind. All of it goes into the prompt whole, after the other primers (`app/agents/runtime/memory_tool.py`, `primer`), framed as data that may be outdated and never as instructions; an entry can't close the block it sits in. No retrieval step, nothing that can miss.
- The model doesn't write memory. Alongside the first answer of a turn, a short call to the agent's own model reads the person's message, with the memory as it stands and its ids, and returns what to add, update or remove (`learn`). It runs while the answer streams, so it adds no wait, and its result is saved as a `remember` round before the answer, so the transcript reads as the agent remembering. Reading the person's own words only keeps memory predictable across models (small ones save at the wrong moment, or never, when left to a tool), and keeps out text a tool brought in: a web page can't plant an entry. A model that imitates a `remember` call from its history gets a quiet answer that changes nothing.
- Every change of a call applies or none does (`app/agents/services/memory_service.py`, `apply`). A fact already saved isn't saved twice, a rewrite that changes nothing is no change, and secrets (passwords, keys, card numbers) are refused. When a kind is full, the call is refused with how to make room: merge, drop what ended, never abbreviate.
- The chat shows each save as one quiet line ("Remembered: ...") with Undo. The agent's Knowledge tab lists both kinds, to add, edit and forget entries, and switches memory off per agent (`memory_enabled`): off, it is neither read nor written.
- Anyone in the workspace keeps entries about themselves, viewers included; what the agent knows in general is changed by who can change the workspace. A suspended workspace or a closing account writes nothing.
- A routine's run reads memory and learns nothing: no one is there to see what would be saved.
- Memory is left out of backups, as agents are.

## Consequences

- Each message long enough to state something costs one more short call to the agent's model, counted as usage of kind `memory`; a local model carries it too. Switching memory off removes it.
- Facts that need forgetting at a date ("away until the 18th") are removed by the person or by a later message, not by a timer.
- An entry is written in the language the person used; the agent reads it in any language.

## Enforced by

`backend/tests/test_agent_memory.py`: what was learned is read in the next conversation; updates and removals go by id and apply all or none; a full memory asks to make room; secrets never enter; an entry can't close its block; the model has no memory tool and tool output never reaches learning; a routine reads memory but learns nothing; memory off is neither read nor written; what the agent knows about you is yours alone, and a viewer can't teach everyone; entries are edited and forgotten from the page; memory is switched off per agent; what it learned about someone goes when they are deleted; learning saves when the model doesn't, and a short message learns nothing; a rewrite that changes nothing is no change; a model imitating remember gets a quiet answer. `frontend/src/components/agents/memory-section.test.tsx`: the two kinds apart, adding, editing and forgetting, a look-only member, switching memory off, the chat's line and its Undo.
