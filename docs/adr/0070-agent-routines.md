# 0070. Routines: an agent works on its own, on a schedule, and reports

- Status: Accepted
- Date: 2026-12-04
- Extends: [0014](0014-ai-agents-module.md), [0041](0041-in-app-notifications.md), [0068](0068-agent-runs-outlive-the-connection.md), [0069](0069-mcp-servers-for-the-agents.md)

## Context

An agent only worked when someone wrote to it. People want it to look on its own: each morning for transactions without a category, each week for a budget running out, or for cheaper alternatives to their subscriptions through a web search server (ADR 0069), and to hear about it only when there is something to tell. Other agent products call these routines or scheduled tasks; we call them routines, never cron jobs.

## Decision

- A routine (`agent_routines`, migration 153) belongs to an agent and to the person who set it up (`user_id`): a name, instructions (what to check, with what goal, when it is worth telling them), a schedule and when to report (`notify`: `new`, only when there is news, or `always`).
- The schedule is a small structured rule read in the workspace's timezone (`app/agents/services/routine_schedule.py`): every N hours (1 to 24), daily, weekly on chosen weekdays, monthly on a day (past the month's end, its last day) or once. Nothing parses free text: a person picks it in a form, and an agent fills the same fields from what the person said, and is told the current time when a field is wrong. One hour is the shortest interval.
- A person sets a routine up in the agent's page (Routines tab), or in the chat, by text or voice: the agent proposes one with `propose_create_routine`, a proposal like the others, and nothing exists until the person applies it. From the chat the agent also lists routines (`list_routines`), reads what they reported (`read_routine_report`) and proposes changing, pausing or removing one (`propose_update_routine`, `propose_delete_routine`), each applied by the person. Weekdays are given by name (`mon`..`sun`), not number, so a model can't be one day off. A run never creates routines.
- Celery beat checks every minute, with AGENTS_ENABLED only, which routines are due. Each due slot gets one run row (unique per routine and slot, so several schedulers never run it twice); the routine moves to its next time counted from now, so slots missed while the server was down run once. Each run is its own task; a run claimed and never picked up is handed off again after five minutes. One run at a time per routine; a run silent for 30 minutes is let go.
- A run asks the agent in a conversation of its own (`channel="routine"`, out of the chat list and of the unread count), as the person who set the routine up: the session is bound to their access (ADR 0043), and the run stops (and pauses the routine) if they left the workspace. The agent gets, as a system message, that this is a routine run, the time, when it last ran, its last two reports (to tell news apart) and that changes stay proposals. Its tools are the agent's, MCP servers included.
- The agent answers with a report (a title line, then what it found) or, for `notify="new"`, with `NOTHING_NEW`: the run is then silent and tells no one. A report becomes a notification (`agent_routine`) for that person; its title is the agent's own words, in their language, an exception to notifications carrying only data (ADR 0041). The notification opens the report; "Ask about this" opens its conversation in the chat, which from the next message on is an ordinary one.
- Five failures in a row pause the routine; switching it back on starts afresh. An agent runs at most 20 routines; a run has ten minutes. On a managed instance each run counts as an assistant message.
- Only the person who set a routine up, or the workspace's owner, changes it; whoever changes what it does or when becomes the person it acts as, so no one can make a routine act with someone else's access. Members see the routines and their reports.
- Routines are personal data of their author (deleted with them) and are left out of backups, as agents are.

## Consequences

- Levels above a plain report (attention, alerts by email) come later, on the notification channels that already exist.
- A routine sends whatever its instructions and tools lead to to the servers its agent may call; each tool is still switched on per agent.
- A run counts against the agent's model like a chat message; local models carry the load of every routine.

## Enforced by

`backend/tests/test_agent_routines.py`: a bad schedule is refused plainly; next runs follow the workspace's timezone, weekdays, month ends and hours; a one-off runs once; routines are set up, listed, changed and removed, a viewer only looks, an agent runs at most 20; Run now hands one run off and refuses a second; a due routine gets one run and moves on; days missed while down run once; one run at a time, and a lost one lets go; a run with news reports and notifies its creator, its conversation out of the list; nothing new is silent; the next run reads what was reported; failures in a row pause it; a run stops when its creator left; asking about a report makes it an ordinary conversation; the agent proposes a routine and nothing is created; the agent lists routines, reads their reports and proposes changing or removing one; weekdays by name mean what they say; the worker runs a claimed run bound to its workspace. `frontend/src/components/agents/routines-section.test.tsx` and `frontend/src/lib/notification-text.test.ts`: the list, setting one up, Run now, opening a report from a notification and asking about it, a look-only member, the notification's words and link.
