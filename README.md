<p align="center">
  <img src="docs/logo.svg" width="200" alt="Securo logo" />
</p>
<h1 align="center">Securo</h1>
<p align="center">
  <a href="https://www.buymeacoffee.com/usesecuro"><img src="https://img.shields.io/badge/Buy%20Me%20a%20Coffee-support%20Securo-FFDD00?logo=buymeacoffee&logoColor=black" alt="Buy Me a Coffee" /></a>
  <br />
  <a href="https://github.com/securo-finance/securo/actions/workflows/ci.yml?query=branch%3Amain"><img src="https://github.com/securo-finance/securo/actions/workflows/ci.yml/badge.svg?branch=main&amp;event=push" alt="CI" /></a>
  <img src="https://img.shields.io/endpoint?url=https://gist.githubusercontent.com/tassionoronha/ae627b744aaa2ba89d850ea541c311be/raw/coverage.json" alt="Coverage" />
  <a href="https://github.com/securo-finance/securo/pkgs/container/securo-frontend"><img src="https://img.shields.io/endpoint?url=https://gist.githubusercontent.com/tassionoronha/ae627b744aaa2ba89d850ea541c311be/raw/downloads.json" alt="Downloads" /></a>
  <br />
  <a href="https://artifacthub.io/packages/search?repo=securo"><img src="https://img.shields.io/endpoint?url=https://artifacthub.io/badge/repository/securo" alt="Artifact Hub" /></a>
  <a href="https://www.gnu.org/licenses/agpl-3.0"><img src="https://img.shields.io/badge/License-AGPL--3.0-blue.svg" alt="License: AGPL-3.0" /></a>
  <a href="https://discord.gg/rUqTKtQ9S4"><img src="https://img.shields.io/badge/Discord-Join%20the%20community-5865F2?logo=discord&logoColor=white" alt="Join our Discord" /></a>
  <br />
  <a href="https://usesecuro.com/">Website</a> · <a href="https://demo.usesecuro.com/">Demo</a> · <a href="https://www.usesecuro.com/roadmap">Roadmap</a> · <a href="https://docs.usesecuro.com/">Docs</a> · <a href="https://discord.gg/rUqTKtQ9S4">Discord</a> · <a href="https://cal.com/tassio/15min">Talk to the maintainer</a>
</p>

<h3 align="center">Finance apps want your data. This one doesn't.</h3>

<p align="center">
We believe personal finance should actually be <em>personal</em>. No corporation should sit between you and your financial data. Securo is an open-source finance manager that runs on your own infrastructure, giving you full visibility into your accounts, spending, and habits, without surrendering a single byte to third parties. Take back control.
</p>

## Quick Start

**Linux & macOS** (uses Docker or Podman; installs Docker if neither is present):

```bash
curl -fsSL https://usesecuro.com/install.sh | bash
```

Run the same command again from the same folder to update; it finds the folder it created before, keeps the environment file and the data, and pulls the new version.

**Windows:** Install [Docker Desktop](https://www.docker.com/products/docker-desktop/), then:

```bash
git clone https://github.com/securo-finance/securo.git && cd securo
docker compose up --build
```

Open [http://localhost:3000](http://localhost:3000) and create an account. That's it.

<p align="center">
  <img src="docs/screenshot.png" width="800" alt="Securo dashboard" />
</p>

## Features

- Multi-account management with running balances
- Transaction management with search, filters, and CSV export
- File import (OFX, QIF, CAMT, CSV)
- Auto-categorization rules engine
- Recurring transactions, budgets, and loan/financing tracking
- Goals and savings targets with progress tracking
- Asset management with valuation tracking and growth rules
- Portfolio performance: time-weighted returns, compared against market indices from Yahoo Finance and the Índice DI from the Central Bank of Brazil (Ipeadata as a fallback). These are only contacted when you search for or compare against an index; `PERFORMANCE_BENCHMARKS_ENABLED=false` turns them off
- Reports: Net Worth and Income vs Expenses with category sparklines
- Notifications in the app for what needs you, each kind on or off per person
- Multi-currency support with automatic FX conversion
- Multi-user support with workspaces, roles, and an admin panel
- Passkeys, two-factor authentication (TOTP), and OIDC single sign-on
- Bank sync via providers (Pluggy, Enable Banking, SimpleFIN, extensible)
- AI Agents (optional): self-hosted LLM chat with tool-use over your data

### Reporting dates and bank balances

Synchronized transactions can have a reporting-date override without changing
the bank's booking date. Clear the override to restore automatic attribution;
later bank syncs preserve the override.

Reporting periods and transaction-list dates follow the override. Account
running balances and posted cash-flow balance movements still follow the bank
date (or the effective movement date in accrual mode). A posted expense
attributed to a future period appears in that period's cash-flow outflow, but
is not deducted from the projected balance a second time. Pending card rows
retain their manually selected bill date for forecast outflow and projected
balance timing, including in cash mode.

The calendar offers separate reporting-date and bank-date views. Moved rows
retain their original bank date in the transaction list.

## Optional capabilities

Everything beyond the core is off by default, needs a single env flag, and costs nothing until you turn it on. Full setup guides live in the [documentation](https://docs.usesecuro.com/):

- **Bank sync**: Pluggy for Brazilian banks, Enable Banking for ~2500 European PSD2 banks, and SimpleFIN for US and international banks. [Setup guides](https://docs.usesecuro.com/docs/features/bank-sync/) Administrators can also set the credentials in the app, under **Admin Settings → Bank connections**, without a restart ([provider settings](docs/provider-settings.md)). A licensed Pluggy account can also push changes instead of waiting for the hourly sync: set `PLUGGY_WEBHOOK_SECRET` to the application's signing secret (`whsec_...`) from the Pluggy Dashboard and point its webhook at `https://<your domain>/api/webhooks/pluggy`. Every notification is checked against that signature and only queues a sync or a re-read of the item. To rotate the secret, turn on `PLUGGY_WEBHOOK_ROTATING` first, so a failed signature answers 503 and Pluggy retries it, and keep the old secret in `PLUGGY_WEBHOOK_SECRET_PREVIOUS` for a few minutes after deploying the new one (steps in `.env.example`). With the secret empty, the route doesn't exist.
- **Login & security**: passkeys (Touch ID, Face ID, security keys), TOTP two-factor, and OIDC single sign-on with account linking and provider role sync. Signing out also ends the provider's session (RP-initiated logout, using its `end_session_endpoint` or `OIDC_LOGOUT_URL`). With `EMAIL_ENABLED` and your own SMTP server (or a hosted email API, `EMAIL_PROVIDER=resend`), the sign-in page also offers password recovery by email, and an administrator can rewrite the message under **Admin Settings → Email**; while the switch is off, the recovery endpoint answers 503 instead of pretending a mail went out. [Guide](https://docs.usesecuro.com/docs/features/security/)
- **Exchange rates**: an [Open Exchange Rates](https://openexchangerates.org/) app id, set as `OPENEXCHANGERATES_APP_ID` in `.env` or under **Admin Settings → Exchange rates**, enables automatic currency conversion; without one, cross-currency amounts fall back to 1:1 with a visual warning. One app id serves the whole instance, and historical rows are sampled once per month of data, so the free plan (1,000 requests/month) fits a small install; a public instance with open sign-up needs at least the Developer plan (US$ 12/month). Use one app id per environment so their quotas don't mix. [Details](https://docs.usesecuro.com/docs/deployment/docker/)
- **Timezone**: balances, budgets, and due dates turn over at midnight in your application timezone, set once in Admin Settings, with per-workspace overrides. [Details](https://docs.usesecuro.com/docs/features/workspaces/)
- **Attachment storage**: attachments and invoice logos stay on local disk by default; set `STORAGE_PROVIDER=s3` to keep them in a private S3-compatible bucket instead. [Guide](https://docs.usesecuro.com/docs/deployment/docker/#storing-attachments-in-s3)
- **Plugins**: install community plugins into a workspace from the plugin catalog, with a preview before anything changes. A plugin's icon is served by Securo, which reads it from the catalog, so browsing never sends your browser anywhere else. Data plugins add categories and rules and need only `PLUGINS_ENABLED=true`. Plugins with code, such as sync from a service you use, also need the `plugins` Compose profile: they run in their own containers, without the core secrets or the database, and can reach only the hosts they declare.
- **Document reading**: import a statement from a PDF, read a receipt photo into a transaction, or fill a new transaction from the file you attach. It reads with one of your AI providers (under Agents): pick it in the workspace settings, or with "Use for document reading" on the provider. Every row goes through the same review as a file import, and a statement is checked against its own opening and closing balances. Documents go to that provider; with Ollama running on the same machine as Securo, they never leave it.
- **AI Agents**: self-hosted assistants over your data, multi-provider, with tool use and a per-agent knowledge base. Attach a receipt photo or a PDF to a message and the agent reads it, offering to record a receipt for you to confirm; files are read for that one message and never stored ([ADR 0067](docs/adr/0067-files-in-the-agent-chat.md)). An answer keeps going if you close the chat or the tab, and any browser can follow it or stop it ([ADR 0068](docs/adr/0068-agent-runs-outlive-the-connection.md)). Give agents more tools by adding MCP servers, by hand or through a plugin, each tool switched on per agent ([ADR 0069](docs/adr/0069-mcp-servers-for-the-agents.md)). Routines let an agent work on its own on a schedule (each morning, each week) and send you a report only when it finds something ([ADR 0070](docs/adr/0070-agent-routines.md)). Agents remember what you tell them across conversations (pay day, how you like answers), each person's facts private to them, with every save shown in the chat to undo ([ADR 0071](docs/adr/0071-agent-memory.md)). Ask to see something ("take me to last month's uncategorized transactions") and the assistant opens the page, filtered ([ADR 0073](docs/adr/0073-agents-open-pages.md)). [Guide](https://docs.usesecuro.com/docs/features/agents/)
- **Voice input in the chat**: a microphone button next to Send records what you say and puts the transcript in the message box, for you to check before sending. Turn it on per workspace under **Workspace settings → Voice input**, by picking one of your OpenAI or OpenAI-compatible AI providers and a transcription model, or with "Use for voice input" on the provider. A self-hosted server ([speaches](https://speaches.ai/), LocalAI) added as a provider keeps the audio on your machines; OpenAI or Groq receive it. Nothing is stored. ([ADR 0066](docs/adr/0066-voice-input-in-the-chat.md))
- **Account management link (hosted instances)**: with `MANAGED_INSTANCE` on, `ACCOUNT_MANAGEMENT_URL` adds a link in the user menu to the operator's page for managing the account's subscription, with the signed-in person's email as `?email=`. Only the account holder sees it, not people invited to a workspace. A self-hosted install has no use for it.
- **Workspace assistant (hosted instances)**: with `MANAGED_INSTANCE` and `AGENTS_ENABLED` on, the agent builder and LLM connections give way to one assistant per workspace, opened from the menu, with its own knowledge base. Its provider, model, temperature and prompt are the operator's: `MANAGED_ASSISTANT_PROVIDER`, `MANAGED_ASSISTANT_MODEL`, `MANAGED_ASSISTANT_TEMPERATURE` (0.4 when unset) and `MANAGED_ASSISTANT_PROMPT` or `MANAGED_ASSISTANT_PROMPT_FILE`, falling back to `AGENTS_DEFAULT_PROVIDER` and `AGENTS_DEFAULT_MODEL`. They are read on every run, so a change reaches existing assistants after a restart, and the app always adds the rule to reply in the person's language. People never see the model. ([ADR 0064](docs/adr/0064-managed-instance-one-assistant-per-workspace.md))
- **Agent for what the rules miss**: with `AGENTS_ENABLED` on, the last line of the categorization rules says what happens when none of them matched: leave it uncategorized, or ask one of your agents. The agent reads the description, payee, amount and date through its own LLM connection and either suggests a category, reviewed in Rules > Waiting for you, or sets it. New transactions are read automatically within a minute; the ones from before you picked the agent go only when you press "Categorize older ones". On a hosted instance the operator sets it with `MANAGED_CATEGORY_FALLBACK` (`off`, `suggest` or `apply`) and picks the model with `MANAGED_CATEGORY_FALLBACK_PROVIDER` and `MANAGED_CATEGORY_FALLBACK_MODEL`; it is no agent, so nothing shows in the chat. ([ADR 0076](docs/adr/0076-an-agent-for-what-the-rules-miss.md))

## AI-Assisted Development

Parts of this codebase were built with help of AI. All code is human-reviewed and no data leaves your environment.

Contributing with AI is welcome. We review the author, not the tool: whatever wrote the diff, you own its quality, its fit with where Securo is going, and everything that happens after it merges. See [Using AI](CONTRIBUTING.md#using-ai).

## Support Securo

Securo is free and open source, and it runs entirely on your own infrastructure. If it helps you, a coffee keeps development going:

<p align="center">
  <a href="https://www.buymeacoffee.com/usesecuro"><img src="https://cdn.buymeacoffee.com/buttons/v2/default-yellow.png" width="160" alt="Buy Me a Coffee" /></a>
</p>

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for setup and guidelines.

Not sure where to start, or want to talk something through first? [Book 15 minutes](https://cal.com/tassio/15min) — no agenda needed. Something broken, an idea, or just what you think of Securo, all welcome.

## License

This project is licensed under the [GNU Affero General Public License v3.0](LICENSE).

This means you can freely use, modify, and distribute this software, but any modifications — including when used as a network service (SaaS) — must also be released under the AGPL-3.0.
