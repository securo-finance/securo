# 0069. A workspace adds MCP servers for its agents, by hand or through a plugin

- Status: Accepted
- Date: 2026-12-03
- Extends: [0014](0014-ai-agents-module.md), [0015](0015-plugins.md)

## Context

Agents call tools over MCP. Until now the only servers were Securo's own and the ones whoever runs the instance lists in `AGENTS_EXTRA_MCP_SERVERS`: set in the environment, for every workspace, and each sent a token Securo minted. A service with an MCP server of its own (a web reader, a search engine, a code host) asks for its own key, so it could not be used at all, and nothing in the interface listed which servers the agents had. People also want to share such servers with others, the way they share categories and integrations as plugins.

## Decision

- A workspace keeps its own MCP servers (`agent_mcp_servers`, migration 152), listed with Securo's and the instance's in Agents > AI providers > MCP servers (`GET /api/agents/mcp-servers`). Each one either:
  - is **added by hand**: a name, an http(s) address and, optionally, one header with a secret value (an API key, say), or
  - comes from a **plugin**: a new contribution kind, `mcp_servers`, describes the server (`url`, `headers`, and the `fields` the person fills in, with `{{field}}` placeholders). Installing the plugin adds the server, an update renames it and keeps what was filled in, removing the plugin removes it.
- A workspace's server is sent only what was configured for it: its own headers and address, never a Securo token. Securo's built-in server keeps its audience-bound token (ADR 0014), and instance servers keep theirs.
- An `mcp_servers` plugin runs no code: it is a description. It still reaches outside, so it follows the rules of code plugins where they matter: only the workspace's owner installs it, the consent screen shows the servers and their hosts, and every server's host must be one the manifest declares in `network`, over https, with no placeholder in the host. A field fills only the path, the query or a header, so it can never move the server elsewhere. A plugin's server is reached only when every address its host resolves to is public; a server added by hand may be on the owner's own network, as an AI provider's address may.
- An address can hold a key (some services take it in the path), so a workspace server's address is never logged, kept in an error, or shown back: logs and the list show its scheme and host, and an HTTP failure is reported by its status alone. Secrets (the header's value, a plugin's fields) are encrypted with the instance key, as AI provider keys are, and returned only as "filled in".
- Only the owner adds, changes, checks or removes a server; any member sees the list. A server's tools reach an agent only once that agent switches them on in its Tools tab (ADR 0014: new tools start off). The Tools tab names servers that did not answer, so missing tools are not mistaken for none.
- A server that keeps a session (Streamable HTTP, as the official SDKs build them) is reached as it expects: when it refuses a request, the client sends `initialize`, keeps the `Mcp-Session-Id` it gets and sends it, with the agreed protocol version, on every request after; an expired session (404) gets one new handshake. A server that needs none is reached as before, with no extra request.
- Names are what tool calls carry (`<name>__<tool>`): a workspace server never takes `securo` or an instance server's name, and a later clash leaves the instance's server in place.
- The catalog offers `mcp_servers` plugins only while agents are enabled (`AGENTS_ENABLED`): without agents they would do nothing. With agents off nothing here is mounted, and a workspace with no servers of its own makes no extra request.
- Backups leave `agent_mcp_servers` out, as they leave plugin connections and AI providers: they hold keys. Reinstalling a plugin brings its servers back.

## Consequences

- Sharing an MCP server is publishing a plugin with a manifest, no code: the catalog lists it like any other.
- Services that only accept signing in (OAuth) are not covered yet: a server must take a key in its address or a header.
- Only servers over HTTP: a server run as a local command (stdio) would mean running a stranger's program on the instance.
- An agent can now send what it reads in the workspace to a server the owner added; that is the owner's choice, made once per server and once per tool.

## Enforced by

`backend/tests/test_agent_mcp_servers.py`: a plugin brings a server without code; a server on an undeclared host, over http, with a field in its host or a reserved header is refused; the catalog offers the kind only with agents on; a workspace server gets its own headers and never a Securo token; logs and errors never carry its address; only the owner adds, changes or removes one, a viewer only looks; a check keeps what it found; installing adds the server waiting for its key, an update keeps the key, removal takes the server away; a field fills the address encoded; a plugin server on a private address is never reached; the registry never gives up Securo's name; a disabled or unfinished server is left out; the Tools tab names servers that did not answer; a conversation reaches a workspace server. `frontend/src/components/agents/mcp-servers-section.test.tsx`, `tools-section.test.tsx`, `plugin-code.test.tsx`: the list, adding by hand, setting a plugin server up, a check's tools, removal, a look-only member, the unreachable warning, a plugin that only brings MCP servers.
