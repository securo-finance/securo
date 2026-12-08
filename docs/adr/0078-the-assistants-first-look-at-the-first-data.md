# 0078. The assistant comes back with a first look when the first data lands

- Status: Accepted
- Date: 2026-12-08
- Extends: [0072](0072-first-run-conversation.md), [0077](0077-detected-recurring-records-when-transactions-land.md), [0014](0014-ai-agents-module.md)

## Context

The first-run conversation (ADR 0072) ends in a chat where the assistant speaks first. With no data yet, its opening says what it will tell the person once their accounts or a statement are in, and then nothing happens: the first import or sync lands in silence, and the person has to think of asking. That moment is also when the most is new at once (months of history, recurring charges, sometimes investments), and when a person who has not added a home, a car or investments does not know the app can hold them.

## Decision

- **Once, in the same chat.** The greeting keeps the chat it opened in `Workspace.onboarding` (`conversation_id`). When the first transactions land, the assistant appends one message to that chat, which the unread badge already shows. A workspace whose first-run conversation did not hand over to a chat has no promise to keep and gets nothing. `first_look_at` marks it done; a chat the person deleted ends it too.
- **When.** Queued by `first_look_service.queue` from the end of the recurring detection task (`backend/app/tasks/recurring_tasks.py`), for the `first_sync` and `import` triggers only, so it reads the recurring records that run created. The task is `backend/app/agents/tasks/first_look.py`, in a session bound to the workspace. With `AGENTS_ENABLED` off nothing is imported or queued (ADR 0004).
- **Facts computed, text written.** `backend/app/agents/services/first_look_service.py` computes what came in (count, period, accounts), the average full month, the top categories, detected subscriptions, transactions waiting for a category, and the investments by type with their share; the workspace's assistant only writes them up, in the person's language, told never to invent a number and never to advise buying or selling.
- **Buttons computed, never applied.** Under the message, with payloads the chat already renders: a link to Assets (to see the investments that came in, or to add a home, a car or investments), a link to the uncategorized transactions when there are some, and a `create_routine` proposal for a weekly check-in on the same assistant. Nothing changes until the person taps one.
- **Retries.** A claim in the record (`first_look_claimed_at`, ten minutes) keeps two workers from writing twice. A model that fails or says nothing leaves it undone, so the next import or first sync tries again; a sync after the first does not queue it.

## Consequences

- One model call per workspace, once, on the workspace's own assistant connection; the person's own message quota is not touched, as with the greeting.
- Workspaces that finished the first run before this change keep no `conversation_id` and are never visited.
- New ways for the first data to land get the first look by queueing the recurring detection with one of the two triggers.

## Enforced by

`backend/tests/test_first_look.py` (the greeting keeping its chat, the message and its buttons, once only, investments, language, no chat, a deleted chat, no data, a failed model retried, queueing only on the two triggers and only with agents on).
