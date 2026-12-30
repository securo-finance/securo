"""Issuing fiscal documents from invoices (ADR 0109).

Imported only with FISCAL_DOCUMENTS_ENABLED on (ADR 0004). `contract` is what
an issuer implements, `registry` is where Securo finds one. Nothing in either
knows a country, a document or a government system: that lives in the issuer.
"""
