# 0071. The first sign-in is a short conversation; the assistant is a layer over a fixed tree

- Status: Accepted
- Date: 2026-12-04
- Extends: [0014](0014-ai-agents-module.md), [0064](0064-managed-instance-one-assistant-per-workspace.md)

## Context

After the first sign-in (an account signed up here, or one a managed instance's operator opened and whose password was just set) the app showed a language dialog and a tour of the sidebar, then an empty dashboard. Nothing asked what the person wanted, so nothing could be arranged around it, and the first number of their own came only if they found the import on their own.

## Decision

- **The first screen is a conversation on an empty page** (`frontend/src/components/onboarding-conversation.tsx`). The app shell is not rendered until it ends (`frontend/src/components/app-layout.tsx`). It asks, with taps: the name (only when the account has none: an operator can send it when opening the account, `name` on `POST /api/operator/accounts`), who the workspace is for, how they hope Securo helps (up to two intents), one follow-up question of the first intent, and where the numbers come from (connect, import, later). Every question can be skipped, and so can the whole conversation.
- **The tree is closed and lives in the backend** (`backend/app/services/onboarding_service.py`): audiences, the intents of each, and the follow-up questions with their answers are ids. The frontend owns the words. The answers are validated against the tree and kept on the workspace (`workspaces.onboarding`, migration 155); they never act as a permission.
- **What the answers change** is limited to what can be undone and moves no figure: the order of the first steps on the dashboard (`frontend/src/lib/getting-started.ts`), the assistant's context (`backend/app/agents/services/context_service.py`), and, for "business" from a personal workspace, the workspace the answers land on: a business workspace the account already owns and nobody set up, otherwise a new one when the account may have it (`quota_service.check_new_workspace`; always on a self-hosted instance).
- **A couple or family, and a business where more people spend, are offered to invite them** from the conversation, through the workspace's own invitation route (ADR 0062): only for the owner and while the workspace has a seat left (`quota_service.check_new_member`, `can_invite`). Without email on the instance the link comes back to pass on by hand. A business opened on save is invited into later, from the first steps.
- **The first finding is computed, not generated** (`backend/app/services/onboarding_discovery_service.py`): one number of theirs chosen by the first intent (the biggest category, the reserve their average month calls for, recurring charges), from the services the dashboard already uses. Without transactions there is none, and the dashboard asks for their numbers instead. Each intent gets its own proposal when it has what it needs (the reserve their average month calls for, the dream at the price picked in the follow-up, a budget on the flexible category that took the most, never on housing, taxes or income), offered, never created.
- **The assistant is a layer, not the base.** With `AGENTS_ENABLED` and an assistant in the workspace (`backend/app/agents/api/onboarding.py`):
  - at any open question, one sentence in the person's words is read into the tree's ids (who it is for, the intents, the follow-up answers); whatever the model returns outside the tree is dropped, and anything it cannot place stays a question;
  - after the tree, the assistant may ask one question of its own, with answers to tap, only when it judges one would help; the answer is kept as said (`notes`, at most two, 300 characters each) and reaches its context and its opening as the person's quoted words, never as instructions;
  - when the conversation ends, the assistant speaks first: a short message about the finding, saved as the opening of a chat, with the proposals as the chat's own cards (`propose_create_goal`, `propose_create_budget` payloads), so the person creates them with one click from the chat.
  - Without agents, or when the model does not answer, the tree runs alone and the finding shows on the dashboard; nothing waits on a model.
- **None of the assistant calls counts against the account's assistant messages** (ADR 0064 counts the person's messages). No message of theirs is sent: the reading is part of answering a form, and the opening is the app's, like a chat title. All go through the chat's rate limit.

## Consequences

- The seeded opening sits before any message of the person's, and the chat drops leading assistant turns from the model's history: the model does not see its own opening once the person replies. The proposals and the intents still reach it, through the context.
- Accounts that confirmed their first access before this keep the sidebar tour; nobody is asked twice.
- Adding an intent is adding an id to the tree, its words to every locale, and, if it should, a finding and the steps it brings forward.

## Enforced by

- `backend/tests/test_onboarding.py`: the tree refuses ids it does not offer, the answers land on the workspace, business follows the quota and reuses an unanswered business workspace, the finding and its proposals.
- `backend/tests/test_agents_onboarding.py`: what the model returns is cut to the tree, the opening is saved with its proposals, a failed call leaves no conversation, the intents reach the context.
- `frontend/src/components/onboarding-conversation.test.tsx`, `frontend/src/components/app-layout-welcome.test.tsx`.
