# 0103. Fiscal documents are issued through an interface any issuer can implement

- Status: Accepted
- Date: 2026-12-27

## Context

In many countries an invoice also needs a fiscal document that a government system accepts. Each country has its own, some have several, their layouts change often, and the same document can often be issued directly or through a paid service. Invoices are deliberately free of any country's rules (`backend/app/models/invoice.py`), and tying them to the first system we support would end that.

## Decision

- An issuer turns an invoice into one type of document for one jurisdiction. It implements `FiscalIssuer` in `backend/app/fiscal_documents/contract.py`: an `IssuerSpec` that says what it issues, what it asks for and what it can do, plus `validate`, `issue`, `consult`, `cancel` and `files`.
- `backend/app/fiscal_documents/registry.py` is the only way to reach one, by its key or by jurisdiction and document type. An issuer in this repository is listed there and imported when first asked for. A plugin or a client of an external API calls `register_issuer` and is no different from then on.
- An issuer keeps no state. The workspace's settings and sealed credentials come with each call, in `Account`.
- Failures have one vocabulary: `MissingData` (which field), `Refused` (the issuer's code and words), `UnknownOutcome`, `Unavailable`, `InvalidCredential` and `NotSupported`.
- An issuer never repeats a send. When it can't tell whether a request arrived it raises `UnknownOutcome`, and `consult` has to find the document from the request alone. `Unavailable` promises that nothing was issued.
- `FISCAL_DOCUMENTS_ENABLED` turns the whole area on, off by default (ADR 0004). It belongs to the invoices module, not to one of its own: a document has no life outside its invoice.

## Consequences

- The invoice code, the routes and the screens never name an issuer, a government system or a document type. What is specific to one goes in the issuer's package or in its spec.
- A new issuer is a class, a line in the registry and a subclass of the contract suite. A new destination for data also needs its own ADR (ADR 0016).
- An issuer whose system can't find a document without its key can't be written safely, and doesn't fit.
- An issuer's key is saved with its documents, so it never changes.

## Enforced by

`tests/fiscal_issuer_contract.py` is the suite every issuer passes; `tests/test_fiscal_issuers.py` runs it over two test issuers that share nothing but the interface, checks that with the switch off no route, module, job or task is loaded, and that the shared code names no country.
