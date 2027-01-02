# 0016. Every outbound call is gated, and there is no telemetry

- Status: Accepted
- Date: 2026-03-10

## Context

Securo's promise is that a person's financial data stays on their own infrastructure. That promise is only as good as the list of every request the app makes to the outside world.

## Decision

- No telemetry, analytics or error reporting service, in the backend or the frontend.
- Every outbound call is tied to something the person configured or did. The full list:

| Call | Where | Happens only when |
|---|---|---|
| Open Exchange Rates | `providers/openexchangerates.py` | an app id is set; on demand, or every 12 h with `FX_SYNC_MODE=scheduled` |
| Pluggy, Enable Banking | `providers/pluggy.py`, `providers/enable_banking.py` | credentials are set and a connection exists |
| SimpleFIN bridge | `providers/simplefin.py` | SimpleFIN is on (`SIMPLEFIN_ENABLED`, or the admin's saved setting, which replaces it) and a user token |
| BrasilAPI bank lookup | `providers/pluggy.py` | `BRASILAPI_INSTITUTION_LOOKUP_ENABLED` |
| Yahoo Finance | `providers/market_price.py`, `api/assets.py` | someone searches a symbol or previews a quote in the asset form; daily for assets valued at market price |
| Tesouro Transparente | `providers/tesouro_direto.py` | `TESOURO_DIRETO_ENABLED` and a bond search; startup warm only if a workspace uses BRL; daily for existing `TD:` holdings, **even with the flag off** (known gap, to fix) |
| Email relay (SMTP) or hosted email API | `services/email_service.py` | `EMAIL_ENABLED`, and `EMAIL_PROVIDER` picks the path |
| OIDC provider | `api/oidc_auth.py` | `OIDC_ENABLED` |
| LLM providers, external MCP servers, embedding model download | `app/agents/` | `AGENTS_ENABLED` and a configured connection |
| Plugin index and manifests | `app/plugins/index.py` | `PLUGINS_ENABLED` and the catalog is opened |
| Plugin code egress | `plugin_runner/` | `plugins` profile, declared hosts only |

  Paths are under `backend/app/` except `plugin_runner/`, under `backend/`.
- Extended by [0019](0019-s3-storage.md), which adds S3-compatible object storage for files, called only with `STORAGE_PROVIDER=s3`.
- Extended by [0021](0021-plugin-icons.md), which adds plugin icons, fetched from the plugin catalog's host when a browser asks Securo for one.
- Extended by [0025](0025-performance-benchmark-sources.md), which adds the Performance tab's market indices: Yahoo Finance for index search and history, and the Central Bank of Brazil and Ipeadata for the Índice DI, behind `PERFORMANCE_BENCHMARKS_ENABLED`.
- Extended by [0037](0037-document-reading.md), which sends an uploaded document to the provider of the agents LLM connection a workspace picked for reading, when someone uploads one.
- Extended by [0080](0080-filled-in-holding-values.md), which reads a symbol's daily closes from Yahoo Finance when someone fills in a holding's days before it was added; that click is its only trigger.
- Extended by [0113](0113-fixed-income-filled-in-from-its-rate.md), which reads the CDI, the SELIC or the IPCA from the Central Bank of Brazil when someone fills in a fixed-income holding's days at an indexed rate, behind `PERFORMANCE_BENCHMARKS_ENABLED`.
- Extended by [0076](0076-an-agent-for-what-the-rules-miss.md), which sends an uncategorized transaction's description, payee, amount and date to the provider of the agent a workspace picked for what the rules miss.
- Extended by [0026](0026-plugin-icons-outside-the-catalog.md), which also fetches the plugin index when Connect Bank or Accounts shows an installed plugin's avatar.
- Extended by [0098](0098-plugins-raise-notifications.md), which also fetches the plugin index when the bell, the notifications page or its preferences show a plugin's avatar.
- Extended by [0046](0046-email-provider-and-templates.md), which adds the hosted email API as the second path behind `EMAIL_ENABLED`, next to the instance's SMTP relay.
- Extended by [0074](0074-plugin-readme-images-from-the-pinned-commit.md), which lets the browser load a plugin README's images from `raw.githubusercontent.com`, only from the plugin's own repository at its pinned commit, when someone opens the plugin's page.
- Extended by [0081](0081-synced-holdings-priced-by-a-market-ticker.md), which also asks Yahoo Finance during a bank sync to confirm a ticker the provider reports for a holding.
- Extended by [0103](0103-splits-suggested-from-price-jumps.md), which also reads a symbol's daily closes and splits from Yahoo Finance when a price refresh sees a holding's price move by 1.4x or more.
- Extended by [0110](0110-the-national-nfse-system-is-called-only-to-issue.md), which adds the Brazilian national NFS-e system, behind `FISCAL_DOCUMENTS_ENABLED`.
- The browser makes three requests of its own: the GitHub releases API to show the update banner (every 6 hours, can be turned off per browser), Google Fonts from `frontend/index.html`, and institution favicons from Google (the backend only builds the URL).

## Consequences

- A new outbound call needs a gate (ADR 0004), a row in this table through a superseding ADR, and a mention in the README.
- Self-hosting the fonts and making the update check opt-in would bring the browser side to zero by default; both are open.

## Enforced by

Review only. Tests mock external FX sync by default (`_no_external_fx_sync` in `tests/conftest.py`), but nothing fails when a new outbound call appears.
