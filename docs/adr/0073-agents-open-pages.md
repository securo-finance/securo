# 0073. The assistant opens Securo's pages for the person

- Status: Accepted
- Date: 2026-12-04
- Extends: [0014](0014-ai-agents-module.md), [0068](0068-agent-runs-outlive-the-connection.md)

## Context

Asked "where do I see my investments against a benchmark?" or "take me to last month's uncategorized transactions", the assistant could only describe where to click. It knew the page the person was on (the page context the chat sends), but nothing about the others, and a link it wrote opened a new tab, when it wasn't made up. An assistant that guides should take the person there, filtered the way they asked.

## Decision

- The runtime offers the model one tool of its own, `show_page` (`app/agents/runtime/app_map.py`), in conversations where someone is looking at the app (`channel == "web"`); routine runs don't get it. Like memory (ADR 0071) it isn't on an MCP server: nothing to allow per agent, and nothing for outside MCP clients.
- The model never writes a URL. It names a page from a map of Securo's pages (dashboard, transactions, an account, budgets, goals, recurring, categories, payees, rules, assets, reports, groups, import, notifications, settings), each with what it shows and the filters it reads from its address, and the map builds the link. A filter the page doesn't take, a malformed date or id, or a report period that report doesn't offer is refused with what would work, so the model can fix the call; names models bring from the data tools (`from_date`, `category_ids`) are read as the page's own. The map goes into the prompt, short, and its filter names into the tool's schema.
- `open=true` when the person asked to go or see ("take me to", "open", "where do I see"): the page opens as the reply arrives, once (a reply read again later doesn't move anyone). Otherwise the reply carries a card with an Open button. The card shows what the page will show, in the person's words, and which page.
- Where the chat sits decides how the page opens: the floating window stays beside the page; the side panel, which covers it, steps aside and keeps the conversation behind the agent button; the agent's full page hands its conversation to the side panel. Links to Securo inside an answer open in place the same way; links to other sites still open a new tab.
- Pages keep what a link asks in their address: the transactions filters, the budgets month, the assets tab, and now the report and its period (`/reports?tab=&range=`), applied also when the page is already open.

## Consequences

- Every web conversation carries the page map, a few hundred tokens.
- A page that doesn't read a filter from its address can't be linked to that view; adding one means reading it in the page and naming it in the map.
- Small models open pages when asked reliably, and offer them after a numbers answer less so: that part is guidance, not a rule.

## Enforced by

`backend/tests/test_agent_navigation.py`: the map matches the app (every page is a route of `App.tsx`, every filter is one its page reads, and the report periods are the page's own); a link carries exactly the filters asked; a page of one thing takes its id; a wrong page, filter, date, id or period is said so the model can fix it; names from the data tools are read as the page's own; the schema names every filter; the result says whether to open now; only a web conversation gets the tool and the map. `frontend/src/components/agents/navigate-card.test.tsx`: only a `show_page` result to a path in Securo is a page; the card offers the page and goes there; the chat around it decides how it opens; links inside Securo open in place and others in a new tab. `frontend/src/pages/reports.test.tsx`: a link names the report and its period.
