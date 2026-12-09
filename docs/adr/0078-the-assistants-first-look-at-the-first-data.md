# 0078. The assistant comes back with a first look when the first data lands

- Status: Accepted
- Date: 2026-12-08
- Extends: [0072](0072-first-run-conversation.md), [0077](0077-detected-recurring-records-when-transactions-land.md), [0014](0014-ai-agents-module.md)

## Context

The first-run conversation (ADR 0072) ends in a chat where the assistant speaks first. With no data yet, its opening says what it will tell the person once their accounts or a statement are in, and then nothing happens: the first import or sync lands in silence, and the person has to think of asking. That moment is also when the most is new at once (months of history, recurring charges, sometimes investments), and when a person who has not added a home, a car or investments does not know the app can hold them.

## Decision

- **Once, in the same chat.** The greeting keeps the chat it opened in `Workspace.onboarding` (`conversation_id`). When the first transactions land, the assistant appends one message to that chat, which the unread badge already shows. A workspace whose first-run conversation did not hand over to a chat has no promise to keep and gets nothing. `first_look_at` marks it done; a chat the person deleted ends it too.
- **When.** At the end of the recurring detection task (`backend/app/tasks/recurring_tasks.py`), for the `first_sync` and `import` triggers only, so it reads the recurring records that run created. The run asks `first_look_service.pending_agent` whether a first look is due (a first-run chat kept, not done yet) and only then queues `backend/app/agents/tasks/first_look.py` with that chat's assistant, whose row binds the task's session to the workspace (`maker_for_row`). Most imports and syncs queue nothing. With `AGENTS_ENABLED` off nothing is imported or queued (ADR 0004).
- **Facts computed, text written.** `backend/app/agents/services/first_look_service.py` computes what came in (count, period, accounts), the average full month, the top categories, detected subscriptions, transactions waiting for a category, and the investments by type with their share; the workspace's assistant only writes them up, in the person's language, told never to invent a number and never to advise buying or selling.
- **Links under the message, routines asked first.** Under the message, in the order it speaks of them, only links that open a page and change nothing: the uncategorized transactions when there are some, and Assets (to see the investments that came in, or to add a home, a car or investments). The routines are asked about in the text, saying what each does and when: a weekly spending summary (Mondays at 9:00) and, only when investments came in, an investments bulletin (Fridays at 19:00, after the markets close). A routine is proposed only once the person says yes: the agenda below gives the assistant the exact `propose_create_routine` arguments, with name and instructions in the person's language, and the card that results still waits for their confirmation.
- **Retries and holds.** A claim in the record (`first_look_claimed_at`, ten minutes) keeps two workers from writing twice. The messages and `first_look_at` commit in one transaction, under `workspace_status_service.hold_active` (ADR 0052): a suspended workspace gets nothing and is not marked done, and a failure leaves no message behind. A model that fails or says nothing leaves it undone, so the next import or first sync tries again; a sync after the first does not queue it. The greeting merges the chat's id into the record as it is under a row lock, so a repeated greeting never drops the done mark. Investment values are converted to the workspace's currency before they are added; one with no rate stays out of the total.
- **Then, one step at a time, as they answer.** The replay of a chat starts at the person's first message, so what the assistant said before (sign-off, opening, first look) would be lost on their reply. For the first-run chat, during its first twelve messages from the person (`AGENDA_TURNS`), the executor adds a primer (`first_look_service.agenda_primer`) with those earlier words and the first steps still open, computed from the rows: bring the numbers in, sort the uncategorized transactions, investments or a home and a car in Assets, a budget, a goal, the weekly spending summary, the investments bulletin when they have investments, inviting the others for a couple or a business. The assistant answers what was asked first and offers at most one step per message, only when there is room, and drops a step the person declines. It never writes on its own: each step waits for a reply.

## Consequences

- One model call per workspace, once, on the workspace's own assistant connection; the person's own message quota is not touched, as with the greeting.
- Workspaces that finished the first run before this change keep no `conversation_id` and are never visited.
- New ways for the first data to land get the first look by queueing the recurring detection with one of the two triggers.

## Enforced by

`backend/tests/test_first_look.py` (a suspended workspace, a failed write, an investment with no rate, a repeated greeting, the greeting keeping its chat, the message and its buttons, once only, investments, language, no chat, a deleted chat, no data, a failed model retried, queueing only on the two triggers, only with agents on and only when a first look is due; the agenda's earlier words and open steps, a step taken leaving it, no agenda in another chat or after its turns).
