# 0076. An agent for what the categorization rules miss

- Status: Proposed
- Date: 2026-12-07
- Extends: [0014](0014-ai-agents-module.md), [0016](0016-outbound-calls-and-no-telemetry.md), [0064](0064-managed-instance-one-assistant-per-workspace.md), [0041](0041-in-app-notifications.md)

## Context

Categorization rules are deterministic and stay the first answer. What none of them matched is left uncategorized, and a person files it by hand. The agents module can read a transaction and name a category, but until now the only way to ask was a chat or a scheduled routine, both far from the rules and neither aimed at this one job.

## Decision

- **The rules' last line.** The categorization rules end with "When no rule matches": leave it uncategorized (the default), or ask an agent. Rules read as "if, else if"; this is their "else", so it lives with them and nowhere else.
- **Suggest or apply.** In suggest mode (the default) the agent's answer waits in Rules > Waiting for you, the one list of things the software proposes and a person decides, next to the reconciliation suggestions. In apply mode the category is set, and a person can still change it. A category a person sets wins over one the model answers later.
- **The model only answers.** The agent receives the workspace's assignable categories (not hidden, not ignored, not treated as a transfer) and a numbered list of transactions, and answers with JSON. `backend/app/services/category_fallback_service.py` checks every number against the lists it sent and writes the result; an answer out of range is no answer. The agent's own prompt travels as the person's guidance.
- **Each transaction is read once.** `category_suggestions` keeps one row per transaction the agent read, with the answer (or none). Split rows, transfer legs and mortgage principal entries are never sent.
- **History stays home unless asked.** The background pass (Celery beat, every minute, only with `AGENTS_ENABLED`) reads only transactions created since the agent was picked, so a new transaction gets its answer within a minute with no one pressing anything; the model is called only when one is waiting. Older ones go only when someone presses "Categorize older ones", at most 200 per run, 25 per request. One run per workspace at a time.
- **Whose key.** Self-hosted, a person picks one of their own agents: it runs on its creator's connection and is refused once the creator leaves or can no longer write.
- **Managed instance.** Nobody configures it in the app: the settings routes answer 404 and the rules page shows no line for it. The operator sets `MANAGED_CATEGORY_FALLBACK` (`off`, `suggest`, `apply`) and the model, `MANAGED_CATEGORY_FALLBACK_PROVIDER` and `MANAGED_CATEGORY_FALLBACK_MODEL` (empty: the workspace assistant's model, then `AGENTS_DEFAULT_*`), on the instance's own keys. In apply mode, `MANAGED_CATEGORY_FALLBACK_MIN_CONFIDENCE` (0-100, default 0) is the confidence an answer needs to be applied; one below it, or with no confidence, waits in Waiting for you as in suggest mode. Self-hosted apply mode applies every answer: a per-workspace minimum would need a column, and is left for when it is asked for. There the classifier is no agent: no row in `agents`, nothing in the chat, the agents list or recent conversations. It does not count against the assistant's monthly messages, which are the person's to spend on what they ask; its usage is recorded (`kind="categorize"`). The suggestions still wait in Waiting for you.
- **One notification, not one per transaction.** A `category_suggestions` notification (ADR 0041) counts every suggestion waiting and links to Waiting for you. A run that adds more updates the count and asks once more; deciding them all resolves it. It is its own kind, next to `reconciliation_pending`, so each can be turned off on its own, and later kinds of agent proposal get their own count the same way.
- **Rules learn from it.** After a person accepts the same category for the same payee (or description) three times, the app offers to create the rule, so the next one never reaches the model.
- **Outbound call** (extends ADR 0016): the description, payee, amount, currency and date of an uncategorized transaction go to the provider of the picked agent's connection, only with `AGENTS_ENABLED` and an agent picked (or, managed, the operator's switch). The row for LLM providers already covers it. With Ollama on the same machine it never leaves it.

## Consequences

- Turning it on costs nothing until an agent is picked; with `AGENTS_ENABLED` off no route, task or import exists.
- Model usage is recorded like the assistant's (`kind="categorize"`), so it shows in the agent's usage.
- A suggestion is not a transaction field: the transaction table is unchanged, and a suggestion disappears from the list as soon as the row has a category, however it got one.
- Apply mode leaves no mark on the transaction saying the agent set it; the row in `category_suggestions` (status `applied`) is the record.

## Enforced by

`backend/tests/test_category_fallback.py`: the answer is range-checked, a row is read once, split and transfer rows stay out, apply mode respects a category set meanwhile and the operator's minimum confidence, the background pass skips history, only one's own agents are offered, a viewer cannot change or decide, and on a managed instance the settings are hidden while suggestions still wait.
