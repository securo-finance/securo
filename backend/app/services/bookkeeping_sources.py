"""Transaction sources that are bookkeeping rather than money earned or spent.

An opening balance seeds an account, a settlement squares a shared group,
and a mortgage principal row moves debt. None of them is a payment someone
made or received, so neither a reimbursement link nor an asset payout link
may take one (ADR 0033, ADR 0094).
"""

from app.models.mortgage_payment_allocation import MORTGAGE_PRINCIPAL_SOURCE

BOOKKEEPING_SOURCES = frozenset({"opening_balance", "settlement", MORTGAGE_PRINCIPAL_SOURCE})
