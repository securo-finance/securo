# Architecture decision records

Each file here records one decision about how Securo is built: what we chose, why, and what it asks of the code that comes after. They are short on purpose. Read the ones that touch the area you are changing before you change it, and cite them (`ADR 0002`) in code comments and pull requests when the reason for a piece of code lives here.

## Rules

- **One decision per file**, numbered in order: `NNNN-short-title.md`. Copy `0000-template.md`.
- **A merged ADR is not rewritten.** When a decision changes, add a new ADR that supersedes the old one and set the old one's status to `Superseded by NNNN`. Fixing a typo or a stale file path is fine.
- **A new architecture decision, or a change to one, comes with an ADR in the same pull request.** That covers a new table that breaks a pattern below, a new external call, a new background job family, a new optional service, a change to how money, time, access or storage work.
- **Name the code.** An ADR points at the files and functions that carry it, and at the tests that keep it true. A decision no test enforces says so under "Enforced by".
- Cited paths are checked in CI (`.github/ci/check_doc_paths.py`): a renamed file fails the build until the ADR names its new place.
- ADRs 0001 to 0018 were written after the fact, from decisions already in the code. Their date is when the decision landed; the pull request that brought it is listed as its origin.

## Index

| ADR | Decision |
|-----|----------|
| [0001](0001-record-architecture-decisions.md) | Record architecture decisions |
| [0002](0002-workspace-is-the-data-boundary.md) | The workspace is the data boundary |
| [0003](0003-workspace-roles-and-write-gates.md) | Workspace roles, and a gate on every write route |
| [0004](0004-optional-capabilities.md) | Optional capabilities: one switch, off by default, free when off |
| [0005](0005-modules-per-workspace.md) | Modules are resolved per workspace |
| [0006](0006-bank-sync-providers.md) | Bank sync providers behind one interface, available when configured |
| [0007](0007-background-work-on-celery.md) | Background work on Celery and Redis |
| [0008](0008-money-and-currencies.md) | Money is exact, every row keeps its own currency |
| [0009](0009-time-and-today.md) | Timestamps in UTC, "today" in the workspace's timezone |
| [0010](0010-linear-numbered-migrations.md) | One linear chain of numbered migrations, applied before anything starts |
| [0011](0011-logic-lives-in-services.md) | Logic lives in services, routers stay thin |
| [0012](0012-authentication.md) | Authentication: sessions, OIDC, passkeys, TOTP and scoped access tokens |
| [0013](0013-file-storage.md) | Files go through a storage provider (superseded by 0019) |
| [0014](0014-ai-agents-module.md) | AI agents are an optional module |
| [0015](0015-plugins.md) | Plugins: data, sandboxed code and themes |
| [0016](0016-outbound-calls-and-no-telemetry.md) | Every outbound call is gated, and there is no telemetry |
| [0017](0017-category-lines.md) | Category lines split a transaction's category, the row stays as the bank reports it |
| [0018](0018-transfers-and-card-accounting.md) | Transfers are matched by a visible policy; card accounting mode moves reports, never balances |
| [0019](0019-s3-storage.md) | Files can live in an S3-compatible bucket, from the regular image |
| [0020](0020-instance-secrets-in-the-database.md) | An install with no secret of its own gets one, kept in the database |
| [0021](0021-plugin-icons.md) | Plugin icons come from the catalog by checksum, served by Securo |
| [0022](0022-provider-reserved-balances.md) | Provider reserved balances are shown, never summed into a total (superseded by 0093) |
| [0023](0023-new-bank-providers-are-plugins.md) | New bank sync providers are plugins; the core keeps the pipeline |
| [0024](0024-client-ip-behind-trusted-proxies.md) | The client IP is read through trusted proxies only |
| [0025](0025-performance-benchmark-sources.md) | Performance benchmarks come from Yahoo Finance, the Central Bank of Brazil and Ipeadata |
| [0026](0026-plugin-icons-outside-the-catalog.md) | Installed plugins show their catalog icon, read from the catalog only while one is on screen |
| [0027](0027-amount-in-account-currency.md) | A row's value in its account's currency has its own column |
| [0028](0028-plugin-reports.md) | Plugins add reports: a query Securo runs, or their own code in the runner, drawn by Securo |
| [0029](0029-plugin-report-total-chart-points.md) | A plugin report view is bounded in its total chart points |
| [0030](0030-plugin-report-period-window.md) | A plugin report reads at most 731 days, and the tab trims its window to that |
| [0031](0031-typed-primary-amount.md) | A converted amount the user typed is kept apart from the display-currency cache |
| [0032](0032-viewer-display-currency.md) | Members of a shared workspace read stamps in their own display currency |
| [0033](0033-reimbursement-allocations.md) | Reimbursements net user P&L through allocations; the rows stay as the bank reports them |
| [0034](0034-plugin-dashboard-widgets.md) | Plugins add dashboard widgets: a report sized for a card, over the month on screen |
| [0035](0035-plugin-file-fields-and-routines.md) | Plugin integrations take files in their form and run routines on schedules of their own |
| [0036](0036-xml-attachments.md) | XML files can be attached, and anything that isn't an image or a PDF is served as a download |
| [0037](0037-document-reading.md) | Documents are read into transactions by an LLM, reviewed before anything is saved |
| [0038](0038-plugin-connection-recovers-with-new-values.md) | A plugin connection is fixed in place with new values, and a routine-only one proves them at once |
| [0039](0039-date-move-keeps-typed-stamp.md) | A move of the date alone keeps the amount the owner typed |
| [0040](0040-viewer-currency-reads-own-amount.md) | A row already in the viewer's currency reads as its own amount |
| [0041](0041-in-app-notifications.md) | Notifications live inside the app, one row per person, and the first kinds are read from stored state |
| [0042](0042-admin-actions-on-accounts-leave-a-record.md) | An administrator manages accounts, never becomes one, and every action leaves a record the affected side can read |
| [0043](0043-row-security.md) | Postgres can hold the workspace boundary too |
| [0044](0044-email-password-recovery.md) | Password recovery goes out over the instance's own SMTP server, behind one switch |
| [0045](0045-managed-instance.md) | A managed instance keeps its own settings read-only for the customer's admin |
| [0046](0046-email-provider-and-templates.md) | The mail path is SMTP or a hosted API, and an admin may rewrite the recovery message |
| [0047](0047-deleting-a-user-keeps-workspace-data.md) | Deleting a user keeps what they added to other people's workspaces |
| [0048](0048-required-secret-key.md) | An operator can require a secret key of their own |
| [0049](0049-hosted-usage-quotas.md) | A managed instance can limit each account with four neutral counters |
| [0050](0050-instance-settings-leave-a-record.md) | Instance settings an administrator changes leave a record, with no account as its target |
| [0051](0051-the-operator-opens-accounts.md) | The operator of a managed instance opens an account in one call, with no password |
| [0052](0052-suspended-workspaces.md) | A suspended workspace is read and exported, never written |
| [0053](0053-assistant-message-quota.md) | A managed instance can limit each account's assistant messages per month, counting only the instance's model |
| [0054](0054-account-module-limits.md) | A managed instance can keep modules off for an account's workspaces |
| [0055](0055-quota-excess-pauses-sync.md) | An excess over the limits pauses sync, only after a date the operator sets |
| [0056](0056-operator-quota-defaults.md) | An account with no limits of its own follows the operator's defaults |
| [0057](0057-account-reads-its-usage-limits.md) | An account can read its own usage limits |
| [0058](0058-workspace-provider-credentials.md) | A workspace can use its own provider account, set by an instance admin |
| [0059](0059-the-operator-closes-accounts.md) | The operator closes an account in two steps: a date, then the deletion |
| [0060](0060-the-operator-suspends-accounts.md) | The operator suspends an account across the workspaces it created |
| [0061](0061-fractional-asset-quantities.md) | Asset quantities keep eight decimal places |
| [0062](0062-workspace-invitations.md) | Joining a workspace takes an invitation the person accepts |
| [0063](0063-a-new-password-ends-older-sessions.md) | A new password ends the sessions issued under the old one |
| [0064](0064-managed-instance-one-assistant-per-workspace.md) | A managed instance gives each workspace one assistant, with no agent builder |
| [0065](0065-portfolio-risk-metrics.md) | Portfolio risk metrics come from the same flow-adjusted returns as the Performance chart |
| [0066](0066-voice-input-in-the-chat.md) | Voice input in the chat is transcribed by a connection the workspace owner picks, and the text is reviewed before sending |
| [0067](0067-files-in-the-agent-chat.md) | Files attached in the agent chat are read for one request and never kept |
| [0068](0068-agent-runs-outlive-the-connection.md) | An agent's answer runs on its own, and any browser follows it |
| [0069](0069-mcp-servers-for-the-agents.md) | A workspace adds MCP servers for its agents, by hand or through a plugin |
| [0070](0070-agent-routines.md) | Routines: an agent works on its own, on a schedule, and reports |
| [0071](0071-agent-memory.md) | Agent memory: what an agent learns, about each person and in general |
| [0072](0072-first-run-conversation.md) | The first sign-in is a short conversation; the assistant is a layer over a fixed tree |
| [0073](0073-agents-open-pages.md) | The assistant opens Securo's pages for the person |
| [0074](0074-plugin-readme-images-from-the-pinned-commit.md) | Plugin README images load only from the plugin's repository at the pinned commit |
| [0075](0075-interface-conventions-guide.md) | Interface conventions live in a guide that changes with the code |
| [0076](0076-an-agent-for-what-the-rules-miss.md) | An agent for what the categorization rules miss |
| [0077](0077-detected-recurring-records-when-transactions-land.md) | Detected recurring records are created when transactions land |
| [0078](0078-the-assistants-first-look-at-the-first-data.md) | The assistant comes back with a first look when the first data lands |
| [0079](0079-installed-rule-packs-follow-their-updates.md) | Installed built-in rule packs follow their updates, never the user's edits |
| [0080](0080-filled-in-holding-values.md) | A holding's days before it was added are filled in from market closes, on request, as values of their own |
| [0081](0081-synced-holdings-priced-by-a-market-ticker.md) | A synced holding can be priced by a market ticker; the provider keeps its position |
| [0083](0083-card-credits-by-the-banks-word.md) | A card credit is a refund or a payment by the bank's word first |
| [0084](0084-every-agent-replies-in-the-account-language.md) | Every agent replies in the language of the person's account |
| [0085](0085-card-bill-settlement.md) | A card bill is settled by the payments made after it closes |
| [0086](0086-the-category-decides-what-a-credit-means.md) | The category decides whether a credit is income or money back |
| [0087](0087-plugin-pie-and-donut-drawn-as-bars.md) | A plugin's pie or donut is drawn as ranked bars; both stay in the contract |
| [0088](0088-a-removed-payee-is-recorded-on-the-synced-row.md) | A removed payee is recorded on the synced row, so a newer parser links only rows nobody emptied |
| [0089](0089-plugin-catalog-offers-the-newest-release-that-runs.md) | The plugin catalog offers the newest release this Securo can run |
| [0090](0090-holding-period-returns.md) | Holding period returns come from the portfolio performance engine |
| [0091](0091-asset-classes-are-independent-of-wallets.md) | Asset classes and allocation targets are independent of wallets |
| [0092](0092-provider-name-and-user-display-name-are-separate.md) | Provider names keep syncing; a separate user display name survives syncs |
| [0093](0093-reserved-balances-as-assets.md) | A connection can count its reserved balances as assets |
| [0094](0094-asset-payouts-in-their-own-table.md) | A holding's payouts live in their own table and can be linked to the credits that brought them in |
| [0096](0096-closes-trusted-from-the-trades-that-agree.md) | A fill trusts a source's closes back to the trades that agree with them, in date order |
| [0097](0097-recurring-payee-and-followed-amount.md) | Recurring bills can require a payee and follow confirmed amounts |
| [0098](0098-plugins-raise-notifications.md) | A plugin raises notifications of its own, declared in its manifest and returned by its calls |
| [0099](0099-rules-link-credits-to-holdings.md) | A rule can link a credit to a holding |
| [0100](0100-returns-count-payouts.md) | Returns count what a holding paid out, on its ex-date and before tax |
| [0101](0101-hand-trades-give-a-synced-holding-its-cost.md) | Trades typed by hand give a synced holding its cost; the provider keeps its units |
| [0102](0102-a-read-can-ask-for-the-other-card-accounting-mode.md) | A read can ask for the other card accounting mode |
| [0103](0103-splits-suggested-from-price-jumps.md) | A price jump a split explains is suggested to the person, and never applied by itself |
| [0104](0104-prices-stored-on-their-trading-day.md) | A market price is stored on the trading day it is from |
| [0105](0105-financial-month-is-a-workspace-view-rule.md) | The financial month is a workspace rule that groups money, never a stored period |
| [0106](0106-a-withdrawal-is-a-sale-only-with-proof.md) | An investment reported as withdrawn is sold only when something proves it |
| [0107](0107-a-stalled-quote-gives-way-to-the-brokers-value.md) | A synced holding whose quote stopped moving takes its broker's value |
| [0108](0108-single-sign-on-returns-to-a-native-app.md) | Single sign-on returns to a native app with a one-time code |
| [0109](0109-fiscal-documents-through-an-issuer-interface.md) | Fiscal documents are issued through an interface any issuer can implement |
| [0110](0110-the-national-nfse-system-is-called-only-to-issue.md) | The national NFS-e system is called only for a document someone asked for |
| [0111](0111-how-an-invoice-becomes-a-dps.md) | How an invoice becomes a DPS |
| [0112](0112-plugin-choice-fields.md) | A plugin's connection form can offer a choice, and the plugin only gets one it offers |
| [0113](0113-fixed-income-filled-in-from-its-rate.md) | A fixed-income holding's days before its first value are filled in from its rate, on request |
| [0114](0114-plugin-widgets-run-locked-in-the-browser.md) | A plugin's widget runs in the browser, locked away from the page |
| [0115](0115-plugins-from-a-folder-on-the-server.md) | Plugins can come from a folder on the server, standing in for the public version until disabled |
| [0116](0116-widget-actions.md) | A plugin's widget asks the plugin's code on the server, only after something the person did |
| [0117](0117-emails-carry-an-html-part-drawn-from-the-text.md) | Every email carries an HTML part, drawn from its plain text |
| [0118](0118-a-plugin-keeps-data-of-its-own-in-each-workspace.md) | A plugin keeps data of its own in each workspace, read by any call and written by a sync, a routine or an action that saves |
