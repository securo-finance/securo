# 0110. The national NFS-e system is called only for a document someone asked for

- Status: Accepted
- Date: 2026-12-27
- Extends: [0016](0016-outbound-calls-and-no-telemetry.md)

## Context

The first issuer (ADR 0109) is for the NFS-e, the Brazilian service invoice, in its national standard. Issuing one means sending the invoice's data, the client's included, to a government system, signed and authenticated with the company's certificate. ADR 0016 asks for every new destination to be written down with what makes it happen.

## Decision

| Call | Happens only when |
|---|---|
| Sefin Nacional, `sefin.nfse.gov.br` in production and `sefin.producaorestrita.nfse.gov.br` in the test environment | `FISCAL_DOCUMENTS_ENABLED` is on, the workspace set up this issuer with its own certificate, and someone checks the connection, issues, checks or cancels a document, or one is still waiting for its answer |
| ADN, `adn.nfse.gov.br` and `adn.producaorestrita.nfse.gov.br`, for the parameters of the workspace's city | the same switch and setup, when someone sets up the issuer or issues a document |

- The hosts are the ones the [official page](https://www.gov.br/nfse/pt-br/biblioteca/documentacao-tecnica/apis-prod-restrita-e-producao) lists. They are constants, not settings: a certificate is only ever presented to them.
- A workspace starts in the test environment. Production is a choice someone makes.
- What is sent is what the document requires. Nothing is sent to build or validate a document: that happens inside Securo.
- No other service sees the data. The printable version is made here too.
- Every declaration says which request of Securo's it came from, in the free text that names the software (`verAplic`): a fingerprint of the request's id, nothing about the company or the client. A number can already be used by the company's other workspace or by an installation before this one, and only a note that carries this request's mark is taken as its answer.

## Consequences

- Switching the feature off stops every call, including the checks on documents still waiting.
- An issuer that uses another service needs an ADR of its own that extends this list.

## Enforced by

`tests/test_fiscal_issuers.py` checks that with the switch off nothing that could make the call is loaded. `tests/test_nfse_issuer.py` checks that the hosts are the government's, that a redirect isn't followed, that nothing is sent while data is missing or to a server the public authorities don't vouch for, and that the key is never in a readable file. It runs against `tests/nfse_simulator.py`, a copy of both services on the machine that runs the tests, which the image leaves out. When a call happens is review, as in ADR 0016.
