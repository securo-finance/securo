# 0111. How an invoice becomes a DPS

- Status: Accepted
- Date: 2026-12-27
- Extends: [0109](0109-fiscal-documents-through-an-issuer-interface.md)

## Context

An NFS-e is issued from a DPS, a signed XML declaration. Its layout, 1.02, has hundreds of fields and over six hundred rules, changes every few months, and asks for things an invoice doesn't have or has in another shape: amounts in reais, one service per document, tax classifications. A wrong guess here becomes a wrong tax document.

## Decision

**The document is built in this repository**, in `app/fiscal_documents/nfse_nacional/dps.py`, with `lxml` and `cryptography`. [nfelib](https://github.com/akretion/nfelib) (MIT) was evaluated first. It generates classes from the same schemas, but its latest release carries an older package of them, its signing brings three more libraries, and the part that takes work is the rules, which it doesn't have.

**A layout version is one module.** The official schemas are kept beside it, unchanged, and every document is held against them before it leaves.

**What would be refused is asked for first.** One pass collects everything missing, each with the field where it is filled in. What depends on a city's parameters or on tables the government keeps is left to Sefin, whose refusal is shown as received.

**Money**

| On the invoice | In the DPS |
|---|---|
| Another currency | Converted at a rate the person gives, never one looked up. Price and discount are each rounded to the cent, half to even. The original currency and amount go in the foreign trade group when there is one |
| Discount | Declared as unconditional, not taken from the price |
| Several items | One service: their descriptions, one per line, and their sum. Items with different service codes don't fit one document |
| Tax added on top | Asked about. ISS is part of the price |

**What is assumed, and what never is.** The service happens in the company's city and across the border, between companies with no tie, with no support program and no goods crossing it, unless the person says otherwise. Whether work for abroad is an export, a reduced tax class, the percentages and the exchange rate are always the person's answer. Full tax (000001) is filled in where Annex VIII links it to the service, in sight when there are reduced classes beside it. A MEI, or a company that pays everything inside the Simples, gets it for services with only reduced classes too and isn't asked: IBS and CBS come from that regime's own rates (technical note 009, 2.4), so a reduced class takes nothing off them. Leaving that regime in the setup asks for the class again.

**IBS and CBS** go from the service period of January 2026 and are required from October 2026, for every regime. The acts and the validator disagree here: the joint notice of 2026-12-23 spares Simples and MEI until February 2027, but the published rule that refuses the document (E0855) makes no exception, and the validator is what is followed. In January and February 2027 the note adds both taxes to its own total (E1555) while nobody owes them, so nothing on the note ever changes the amount of the invoice. The dates are in one place, `backend/app/fiscal_documents/nfse_nacional/reform.py`, each with its source. For a customer abroad the export classes (410004 and 410027, articles 8 and 80 of LC 214) are offered first, although Annex VIII leaves them out of its links. They stay with that document and are never saved on the product or as the usual class.

**Signature**: enveloped, over `infDPS`, RSA with SHA-256 and inclusive canonicalization, with the certificate in `KeyInfo`. The official documents say where it goes and not which algorithm. This has to be confirmed in the government's test environment before anyone can choose production. Canonicalization reparses the element first, because `lxml` canonicalizes part of a tree wrongly.

**Cancelling** is the event 101101, signed like the DPS. Each city sets its own deadline and limits, and the parameters service doesn't publish them, so they are not checked beforehand: a refusal over one of them (E0820, E0822, E0823, E0824, E0827, E0844) is explained and points to the city, which can still cancel through a fiscal review. Asking for that review (101103) and replacing a note in one step (105102) are left out: the person cancels and issues another.

**Federal taxes the customer withholds** (income tax, PIS, COFINS, CSLL and social security) are declared only when the person says the customer withholds them: whether they are due depends on the service and on the contract. The usual rates are suggested and the answer is remembered with the client. PIS, COFINS and CSLL are declared together, at 4.65%, until 2027-02-28, and CSLL alone, at 1%, after it. The law goes by the day of the payment, which isn't known when the note is issued, so the competence date stands for it. Nothing is withheld from a MEI, or by an individual or a customer abroad, and a company that pays everything inside the Simples may only have social security withheld. Social security is taken on the whole service: a base reduced by materials is left out.

Once a production note is issued, each amount it says was withheld, ISS included, becomes a deduction of the invoice that points to the document. Receiving the rest settles the invoice, cancelling the note takes the deductions back, and no report counts them as money received. In an invoice in installments each one carries its share of them, in proportion, so none reads as paid or received before money arrives.

**Accepted by the government's test environment** (2026-12-30, with a real certificate of a company in the Simples): a plain service, withheld ISS, a discount, an export in US dollars, a foreign customer taxed in Brazil, and the cancellation of each. **Not yet sent there**: a note from a MEI or from a company outside the Simples. Those are checked against the official schemas and the published rules only, so a company in either regime should issue in the test environment before production.

**Out of this version**: services that need a construction site or an event, deductions, immunity, municipal benefits, an intermediary, a recipient other than the customer, and companies that issue with a CPF. The ones a person can run into are turned down with a message, not sent incomplete.

## Consequences

- A new layout is a new module and a new folder of schemas, and the two can coexist while cities move.
- The tables copied here (service exceptions, operation codes, currency numbers) have to be reviewed with each layout.
- A company outside the Simples has to know its tax class once. The operation code is asked as what it means, where the service is done, when the service leaves it open.

## Enforced by

`tests/test_nfse_dps.py` checks every document it builds against the official schemas and verifies the signature with `signxml`, which has no part in signing.

## Sources

- [Schemas 1.02](https://www.gov.br/nfse/pt-br/biblioteca/documentacao-tecnica/documentacao-atual/esquemas-xsd-v1.02-20261208.zip)
- [Annex I, layout and rules](https://www.gov.br/nfse/pt-br/biblioteca/documentacao-tecnica/documentacao-atual/anexo-i-sefin-adn-dps-nfse-snnfse-v1-02-20261210.xlsx)
- [Annex II, events](https://www.gov.br/nfse/pt-br/biblioteca/documentacao-tecnica/documentacao-atual/anexo-ii-sefin-adn-pedregevt-evt-snnfse-v1.02-20261208.xlsx), and the [official questions and answers](https://www.gov.br/nfse/pt-br/perguntas-frequentes) 9.2 and 9.4 on cancelling
- [Joint notice of Receita Federal and CGIBS](https://cgibs.gov.br/comite-gestor-do-ibs-e-receita-federal-emitem-comunicado-conjunto-sobre-adiamento-da-reforma-tributaria), 2026-12-23
- [Annex C, operation codes](https://www.gov.br/nfse/pt-br/biblioteca/documentacao-tecnica/documentacao-atual/anexo-c-indop-ibscbs-snnfse-v1.01.xlsx)
- [Tax situations and classes](https://dfe-portal.svrs.rs.gov.br/DFE/ClassificacaoTributaria)
- Withholding: [Normative Instruction RFB 2356](https://normasinternet2.receita.fazenda.gov.br/#/consulta/externa/155214), 2026-12-15, [Law 10833, article 31](https://www.planalto.gov.br/ccivil_03/leis/2003/l10.833.htm), and [Law 8212, article 31](https://www.planalto.gov.br/ccivil_03/leis/l8212cons.htm)
- [Banco Central currency table](https://www4.bcb.gov.br/Download/fechamento/M20261223.csv)
