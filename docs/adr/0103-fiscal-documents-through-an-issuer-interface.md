# 0103. Fiscal documents are issued through an interface any issuer can implement

- Status: Accepted
- Date: 2026-12-27

## Context

In many countries an invoice also needs a fiscal document that a government system accepts. Each country has its own, some have several, their layouts change often, and the same document can often be issued directly or through a paid service. Invoices are deliberately free of any country's rules (`backend/app/models/invoice.py`), and tying them to the first system we support would end that.

## Decision

- An issuer turns an invoice into one type of document for one jurisdiction. It implements `FiscalIssuer` in `backend/app/fiscal_documents/contract.py`: an `IssuerSpec` that says what it issues, what it asks for and what it can do, plus `validate`, `issue`, `consult`, `cancel` and `files`. For the setup it may also answer `options`, so nobody types a code from memory, and `check`, which contacts the service and issues nothing.
- `backend/app/fiscal_documents/registry.py` is the only way to reach one, by its key or by jurisdiction and document type. An issuer in this repository is listed there and imported when first asked for. A plugin or a client of an external API calls `register_issuer` and is no different from then on.
- An issuer keeps no state. The workspace's settings and sealed credentials come with each call, in `Account`.
- What an issuer asks for is data in its spec, and `backend/app/services/fiscal_document_service.py` keeps it: plain fields in `fiscal_issuer_settings`, sealed ones in `fiscal_credentials`. Sealed fields are checked by the issuer (`check_credentials`) before they are stored, are replaced as a whole, and are encrypted with the key the instance's other secrets use, so a new `CREDENTIAL_ENCRYPTION_KEY` moves them too. No response, log, export or error carries one: what is read back is who it belongs to and until when it is valid.
- A document is a row of its own (`fiscal_documents`), with its own status, next to the invoice and never inside it. Its series and number are unique per workspace, issuer and environment in the database.
- The files a document has are invoice attachments of the kind `fiscal`, with the issuer's key as their source. Nobody edits or deletes one, and an invoice that asked for a document is not deleted.
- A backup carries settings, number series and documents. It never carries a sealed credential: after a restore the person sends it again.
- Failures have one vocabulary: `MissingData` (which field), `Refused` (the issuer's code and words), `UnknownOutcome`, `Unavailable`, `InvalidCredential` and `NotSupported`.
- An issuer never repeats a send. When it can't tell whether a request arrived it raises `UnknownOutcome`, and `consult` has to find the document from the request alone. What the issuer needs for that, it gives before the send (`locator`), and it is stored with the document: settings can change in between. `Unavailable` promises that nothing was issued.
- `backend/app/services/fiscal_issue_service.py` is the only caller of `issue`. It locks the invoice, saves the request with its number and exactly what will be sent, commits, sends once, and saves the answer. One unsettled or issued document stands per invoice, document type and environment, and the database enforces it.
- What was left without an answer, by a lost connection or a process that stopped, is finished by `backend/app/tasks/fiscal_document_tasks.py`, every minute. It asks the issuer first and sends again, the same request with the same number, only what the issuer says it never got. After a day of not getting through the document goes back to the person as refused; one that may exist is asked about for as long as it takes.
- A refused document is corrected and sent again with the number it has, so a refusal leaves no gap. When the refusal is that something else used the number (`Refused.number_taken`), the document takes the next one. The series is the issuer's (`IssuerSpec.series`), away from the ones a company's other software is likely to use.
- The amounts come from the invoice, frozen since it was issued. Who the parties are comes from the workspace and the client as they are on that day, so correcting the client solves a refusal over it. An invoice with a standing document in production is not voided: the document is cancelled first. One made in a test environment stops nothing.
- Cancelling follows the same path as issuing: the request and its reason are saved before it goes out, `resolve` asks what became of a lost answer, and a day without getting through gives up. Until the issuer confirms it, the document still stands. A refusal is kept with the document, and so is the proof of the cancellation, as one more file. A cancelled document stays with its invoice and another one can be issued. The request is safe to repeat, unlike an issue, because it names the document it cancels.
- An issuer that can't cancel, or can't replace one document with another in a single step, says so in its spec, and the screens offer no button for it.
- What a person corrects while issuing is saved with the request, for the next one: the name and tax numbers on the client, the codes of what was sold (`IssuerSpec.item_codes`) on its product, or as the workspace's usual ones when there is no product and none are set. A code that is right for this sale only is not kept: the issuer says which ones last (`FiscalIssuer.lasting`). The rest is read back from the client's last document. The preview saves nothing.
- The person says which environment they were looking at when they issue, and a request that no longer matches is refused.
- `FISCAL_DOCUMENTS_ENABLED` turns the whole area on, off by default (ADR 0004). It belongs to the invoices module, not to one of its own: a document has no life outside its invoice.

## Consequences

- The invoice code, the routes and the screens never name an issuer, a government system or a document type. What is specific to one goes in the issuer's package or in its spec.
- A new issuer is a class, a line in the registry and a subclass of the contract suite. A new destination for data also needs its own ADR (ADR 0016).
- An issuer whose system can't find a document without its key can't be written safely, and doesn't fit.
- An issuer's key is saved with its documents, so it never changes.
- Restoring an older backup can put a number series behind what the government already holds. An issuer answers a number already used as a refusal or by consulting, never as the success of another document.

## Enforced by

`tests/fiscal_issuer_contract.py` is the suite every issuer passes; `tests/test_fiscal_issuers.py` runs it over two test issuers that share nothing but the interface, checks that with the switch off no route, module, job or task is loaded, and that the shared code names no country. `tests/test_fiscal_document_setup.py` covers the settings, the certificates, the seal, the isolation and the backup. `tests/test_fiscal_issuing.py` covers issuing and every way an answer gets lost, and `tests/test_fiscal_issuing_postgres.py` what happens at the same moment.
