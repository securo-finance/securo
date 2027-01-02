# 0064. A managed instance gives each workspace one assistant, with no agent builder

- Status: Accepted
- Date: 2026-11-30
- Origin: #2104
- Extends: [0014](0014-ai-agents-module.md), [0045](0045-managed-instance.md), [0053](0053-assistant-message-quota.md)

## Context

[0014](0014-ai-agents-module.md) lets people build agents: a name, a prompt, a temperature, the tools, a model and their own LLM connection. That fits someone who runs their own server. On a managed instance ([0045](0045-managed-instance.md)) the customer did not set up the model and pays for it per message ([0053](0053-assistant-message-quota.md)); a builder there means prompts, keys and settings nobody on the customer's side should have to tune, and answers that change with them.

## Decision

- With `MANAGED_INSTANCE` on, the builder and the LLM connections are closed. Creating, changing and deleting agents, setting an agent's tools, and every route under `/api/agents/connections` answer 403 (`refuse_on_managed_instance` in `backend/app/agents/services/managed_assistant.py`). The agents pages in the app send home and open the chat instead.
- Each workspace has one assistant, created the first time someone who can write in it opens the chat (`GET /api/agents/default`). A viewer only reads the existing one and creates nothing. The row is marked `agents.is_managed`, and a partial unique index (`uq_agents_one_managed_per_workspace`, on `workspace_id` where `is_managed`) keeps it to one: two first requests at once insert with "on conflict do nothing" and both read the row that won. It belongs to the workspace's creator, so the per-person default of [0014](0014-ai-agents-module.md) is not involved.
- Its provider, model, temperature and prompt are the operator's environment settings in `backend/app/core/config.py`: `MANAGED_ASSISTANT_PROVIDER`, `MANAGED_ASSISTANT_MODEL`, `MANAGED_ASSISTANT_TEMPERATURE`, and `MANAGED_ASSISTANT_PROMPT` or `MANAGED_ASSISTANT_PROMPT_FILE`. Nothing about the deployment's model is in the code. Unset, the provider and model fall back to `AGENTS_DEFAULT_PROVIDER` and `AGENTS_DEFAULT_MODEL`, the temperature to 0.4 (a financial answer should come out the same for the same data), and the prompt to the default in `backend/app/agents/services/managed_assistant.py`.
- The executor reads those settings on every run and never the row's own prompt, provider, model or temperature, so a change reaches every existing assistant after a restart, with no migration.
- Whatever the prompt, the app appends the rule to reply in the person's language: the language set on their account, else the language of their message. An operator's prompt cannot drop it. The rule names the language and says it holds for refusals and tool errors too, and it is repeated as the last system message, after the English primers, because refusals are where a model fell back to English. Refusals written by the code (a closed route, an agent other than the assistant, the assistant unavailable, the tool-call limit) are translated in the chat like any other API message.
- It always runs with the instance's own keys (`AGENTS_*`), never on a connection of the person who created it, so every message counts toward the limit of [0053](0053-assistant-message-quota.md). Its tools are the built-in server's, enabled on first discovery as for any new agent.
- People never see or pick the model: the API answers the assistant with no provider, model, connection or prompt, the chat shows none, and a provider error reaches the chat as a plain "not available" while the full error goes to the log.
- Its knowledge base works as for any agent, and the chat panel shows it in place of the link to the builder. Its conversations, history and the message window are the ones every agent has.
- The entry in the account menu reads "Assistant" and opens the chat, shown only to someone the chat is open to.
- Self-hosted instances keep everything as before: the builder, connections, the per-person default and its lookup.

## Consequences

- A customer cannot change the assistant's name, prompt or model. The operator changes the prompt and model in the environment and restarts; the name is a release of the app.
- Every workspace of an instance runs on the same model and prompt.
- Agents built before an instance switched to managed stay in the database but cannot be reached from the app, and the chat and title routes refuse to run them.
- Document reading ([0037](0037-document-reading.md)) chooses one of the owner's LLM connections, which a managed instance does not offer; it needs its own decision before it is offered there.
- Summarizing the older messages of a long conversation, beyond the window, is a separate change.

## Enforced by

`backend/tests/test_agents_managed_assistant.py`: every builder and connection route refused with the switch on and answering as before with it off, an agent built before refused by the chat and given no title, provisioning on first use and once, a viewer creating nothing, the database refusing a second assistant, the creator's own connection ignored, the settings and their fallbacks, a changed setting reaching an existing assistant, the prompt override, the language rule appended to the default and to an override (account language, else the message's), a pt-BR refusal ending on that rule, and no model or provider in the API answer or in an error. `backend/tests/test_agents_managed_assistant_postgres.py`: parallel first requests on Postgres end with one assistant. `frontend/src/components/global-chat-panel.test.tsx`, `frontend/src/components/agents-route.test.tsx`, `frontend/src/components/app-layout-assistant.test.tsx` and `frontend/src/components/workspace-switcher.test.tsx`: the chat, with no model or provider shown, the redirect and the menu entry on both kinds of instance. `frontend/src/lib/agents-stream.test.ts`: the code's refusals shown in pt-BR.
