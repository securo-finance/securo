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
- **Managed instance.** Nobody configures it in the app: the settings routes answer 404 and the rules page shows no line for it. The operator sets `MANAGED_CATEGORY_FALLBACK` (`off`, `suggest`, `apply`) and the model, `MANAGED_CATEGORY_FALLBACK_PROVIDER` and `MANAGED_CATEGORY_FALLBACK_MODEL` (empty: the workspace assistant's model, then `AGENTS_DEFAULT_*`), on the instance's own keys. There the classifier is no agent: no row in `agents`, nothing in the chat, the agents list or recent conversations. It does not count against the assistant's monthly messages, which are the person's to spend on what they ask; its usage is recorded (`kind="categorize"`). The suggestions still wait in Waiting for you.
- **One notification, not one per transaction.** A `category_suggestions` notification (ADR 0041) counts every suggestion waiting and links to Waiting for you. A run that adds more updates the count and asks once more; deciding them all resolves it. It is its own kind, next to `reconciliation_pending`, so each can be turned off on its own, and later kinds of agent proposal get their own count the same way.
- **Correct it where it waits.** Each suggestion opens in a category picker set to the agent's answer. The person keeps it (`accepted`) or picks another (`corrected`); either way the row keeps the agent's answer in `category_id` and the person's in `final_category_id`.
- **File the same purchase once.** Filing one looks for uncategorized transactions whose description reads the same once case, accents, digits and punctuation are set aside (`similarity_key`: "UBER *TRIP 1234" and "Uber trip 5678" match, "PIX ENVIADO JOAO" and "PIX ENVIADO MARIA" do not), whether the agent read them or not. When there are some, the person is asked to apply the category to all of them or only to the one; the ones the agent never read get a `corrected` row with no answer of the agent's, so it never reads them later.
- **The agent learns from what the person decided.** Each request carries up to 50 past decisions of the workspace: accepted and corrected ones as "this description is this category", rejected ones as "is not". The ones whose description matches a transaction in the request come first, in turns, so each transaction gets its newest one before any gets a second; then corrections and rejections, then the rest. They are not rules: the model weighs them, and a person can still decide otherwise. With an agent's own prompt, they travel after it.
- **Rules learn from it.** After a person files the same payee (or the same description, by `similarity_key`) under one category three times, accepted or corrected, the app offers to create the rule, so the next one never reaches the model. For a description, the rule matches what every one of those descriptions starts with ("PADARIA SAO JOAO" for "PADARIA SAO JOAO 12/03" and "Padaria São João 15/04").
- **Outbound call** (extends ADR 0016): the description, payee, amount, currency and date of an uncategorized transaction, and the description, payee and chosen category of up to 50 transactions the person already decided, go to the provider of the picked agent's connection, only with `AGENTS_ENABLED` and an agent picked (or, managed, the operator's switch). The row for LLM providers already covers it. With Ollama on the same machine it never leaves it.

## Consequences

- Turning it on costs nothing until an agent is picked; with `AGENTS_ENABLED` off no route, task or import exists.
- Model usage is recorded like the assistant's (`kind="categorize"`), so it shows in the agent's usage.
- A suggestion is not a transaction field: the transaction table is unchanged, and a suggestion disappears from the list as soon as the row has a category, however it got one.
- Apply mode leaves no mark on the transaction saying the agent set it; the row in `category_suggestions` (status `applied`) is the record.

## Enforced by

`backend/tests/test_category_fallback.py`: the answer is range-checked, a correction is kept apart from the agent's answer, similar transactions are found and filed without replacing a category set before, past decisions travel in the prompt, corrections count towards the rule offer, a row is read once, split and transfer rows stay out, apply mode respects a category set meanwhile, the background pass skips history, only one's own agents are offered, a viewer cannot change or decide, and on a managed instance the settings are hidden while suggestions still wait.
