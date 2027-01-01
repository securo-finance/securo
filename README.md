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
  <a href="https://usesecuro.com/">Website</a> · <a href="https://demo.usesecuro.com/">Demo</a> · <a href="https://github.com/securo-finance/securo-android-app">Android</a> · <a href="https://www.usesecuro.com/roadmap">Roadmap</a> · <a href="https://docs.usesecuro.com/">Docs</a> · <a href="https://discord.gg/rUqTKtQ9S4">Discord</a> · <a href="https://cal.com/tassio/15min">Talk to the maintainer</a>
</p>

<h3 align="center">Your money in order, your mind at peace.</h3>

<p align="center">
Securo is an open-source finance manager for your personal life and your small business. It helps you reach your financial goals without losing sleep over money. Your banks, cards, investments and budgets come together in one place, your transactions are categorized and you see where your money is going. It runs on your own server, so your data stays yours.
</p>

<p align="center">
  <a href="https://play.google.com/store/apps/details?id=com.usesecuro.securoapp"><img src="docs/badges/google-play.png" height="48" alt="Get it on Google Play" /></a>
  &nbsp;
  <img src="docs/badges/app-store-coming-soon.svg" height="48" alt="Coming soon on the App Store" />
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

### Nightly builds

To try what's on `main` before it's released, use the `nightly` tag of `ghcr.io/securo-finance/securo-backend` and `securo-frontend` (set both to the same tag). Each build is also tagged `nightly-YYYYMMDD-<sha>`. Nightlies are untested and may run database migrations that a release can't read back, so don't point them at data you haven't backed up.

## Features

- Multi-account management with running balances
- Transaction management with search, filters, and CSV export
- File import (OFX, QIF, CAMT, CSV)
- Auto-categorization rules engine
- Recurring transactions, budgets, and loan/financing tracking
- Goals and savings targets with progress tracking
- Asset management with valuation tracking and growth rules
- Portfolio performance: time-weighted returns, compared against market indices from Yahoo Finance and the Índice DI from the Central Bank of Brazil (Ipeadata as a fallback). These are only contacted when you search for or compare against an index, or fill in fixed income at an indexed rate; `PERFORMANCE_BENCHMARKS_ENABLED=false` turns them off
- Holdings added after they were bought can have the missing days filled in from their symbol's daily closes on Yahoo Finance, on request, so their value and return follow the market from the first purchase. Fixed income a bank connection syncs is filled in from its rate instead: a fixed one, or a percentage of an index plus a rate on top. Brazil's deposits (CDB, LCI, LCA) are the first supported, with its indexes (CDI, SELIC, IPCA) read from its Central Bank under `PERFORMANCE_BENCHMARKS_ENABLED`.
- When a refresh sees a holding's price jump by a ratio a stock split explains, Securo suggests the split on the holding, with the units and average price it would give. It asks Yahoo Finance for that symbol's closes and splits only then, and records nothing until you confirm.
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

Everything beyond the core is off by default and costs nothing until you turn it on. Full setup guides live in the [documentation](https://docs.usesecuro.com/):

- **Bank sync**: Pluggy (Brazil) and Enable Banking (European PSD2 banks), with credentials in `.env` or under **Admin Settings → Bank connections**; a native app returns from a bank's page to an address listed in `PLUGGY_APP_OAUTH_REDIRECT_URIS` (comma-separated, default `com.usesecuro.securoapp://pluggy-oauth`, empty turns it off); SimpleFIN (US and international) with `SIMPLEFIN_ENABLED=true` and a setup token per connection. [Guides](https://docs.usesecuro.com/docs/features/bank-sync/)
- **Login & security**: passkeys, TOTP two-factor and OIDC single sign-on; a native app returns from the provider to an address listed in `OIDC_APP_REDIRECT_URIS` (comma-separated, default `com.usesecuro.securoapp://oidc`, empty turns it off); password recovery by email with `EMAIL_ENABLED`. [Guide](https://docs.usesecuro.com/docs/features/security/)
- **Exchange rates**: automatic currency conversion with an Open Exchange Rates app id in `OPENEXCHANGERATES_APP_ID`. [Details](https://docs.usesecuro.com/docs/deployment/docker/)
- **Timezone**: the day turns over at midnight in the application timezone, set in Admin Settings, with per-workspace overrides. [Details](https://docs.usesecuro.com/docs/features/workspaces/)
- **Attachment storage**: local disk by default, or a private S3-compatible bucket with `STORAGE_PROVIDER=s3`. [Guide](https://docs.usesecuro.com/docs/deployment/docker/#storing-attachments-in-s3)
- **Fiscal documents**: issue the fiscal document of an invoice from Securo, through an issuer for the workspace's country, with `FISCAL_DOCUMENTS_ENABLED=true`. Each workspace turns it on for itself, issues by hand or together with the invoice, and says which products and services need a document. The issuer contacts the country's official system only for the documents you issue, check or cancel. ([ADR 0109](docs/adr/0109-fiscal-documents-through-an-issuer-interface.md))
- **Plugins**: community plugins from a catalog with `PLUGINS_ENABLED=true`; plugins with code also need the `plugins` Compose profile and `PLUGINS_RUNNER_URL`. Your own plugins can come from a folder on the server, with `PLUGINS_LOCAL_DIR` ([ADR 0115](docs/adr/0115-plugins-from-a-folder-on-the-server.md)). [Guide](https://docs.usesecuro.com/docs/features/plugins/)
- **AI agents**: self-hosted assistants over your data, with tools, MCP servers, routines and memory, with `AGENTS_ENABLED=true`. [Guide](https://docs.usesecuro.com/docs/features/agents/)
- **Document reading**: PDF statements and receipt photos read by one of your AI providers, picked in the workspace settings. [Guide](https://docs.usesecuro.com/docs/features/agents/#document-reading)
- **Voice input**: dictate chat messages through a transcription model, turned on per workspace under **Voice input**. [Guide](https://docs.usesecuro.com/docs/features/agents/#voice-input)
- **Agent for what the rules miss**: with agents on, an agent can suggest or set the category no rule matched, chosen on the last line of the rules. ([ADR 0076](docs/adr/0076-an-agent-for-what-the-rules-miss.md))
- **Hosted instances**: `MANAGED_INSTANCE`, with `ACCOUNT_MANAGEMENT_URL` (account link), `MANAGED_ASSISTANT_*` (one assistant per workspace) and `MANAGED_CATEGORY_FALLBACK*`, is for operators running Securo as a service; see `.env.example`.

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
