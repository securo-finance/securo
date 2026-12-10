# 0084. Every agent replies in the language of the person's account

- Status: Accepted
- Date: 2026-12-10
- Extends: [0014](0014-ai-agents-module.md), [0064](0064-managed-instance-one-assistant-per-workspace.md)

## Context

[0064](0064-managed-instance-one-assistant-per-workspace.md) gave the managed assistant a reply-language rule: the language of the person's account, else the language of their message, repeated as the last system message. Agents people build on a self-hosted instance did not get it. All they had was "Answer in the user's language (Portuguese, English, Spanish, etc.)" in the identity primer and a `Preferred language` line in the auto-context primer. The runtime guardrail also gave its examples in Portuguese ("Coleguinhas", "Preparei uma proposta", BRL). A small local model weighed those over a single metadata line. An English account that asked in English got a Portuguese answer, with the English category names from a tool translated into Portuguese.

## Decision

- `AgentExecutor` in `backend/app/agents/runtime/executor.py` reads the account language (`_account_language`) for every agent, managed or not, and ends the system messages with `language_instruction` from `backend/app/agents/services/managed_assistant.py`, after the memory primer and every other primer.
- A self-hosted agent keeps its own prompt; the rule comes after it. An account with no language set gets the rule to follow the language of the message, as on a managed instance.
- The identity primer no longer names example languages. It points at the rule at the end.
- The runtime guardrail and the page context carry no Portuguese sample phrases. A small model can open its reply with a sample phrase word for word, even with the rule last. The guardrail says its quoted phrases show the meaning, to be expressed in the language of the reply.
- Everything else in [0064](0064-managed-instance-one-assistant-per-workspace.md) stays specific to the managed assistant: its prompt from the settings, with the rule also appended to it, its model, its keys and the closed builder.

## Consequences

- An agent's own prompt cannot change the reply language: a rule written into it ("always answer in Spanish") is overridden by the account's language. A person who wants another language sets it on their account.
- Every run adds one short system message.

## Enforced by

`backend/tests/test_agents_managed_assistant.py`: a self-hosted agent's last system message is the rule for the account language, after its own prompt and the memory primer; without an account language it is the rule to follow the message; the identity primer names no language; the runtime guardrail and the page context have none of the old Portuguese examples. `backend/tests/test_agents_executor.py`: the rule closes the system messages in the primer counts.
