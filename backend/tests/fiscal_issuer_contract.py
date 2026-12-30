"""What every fiscal issuer has to do, whoever wrote it (ADR 0109).

Subclass `IssuerContract` in a test module and give it an `issuer`, an
`account` and a `document`. The issuer must be one a test can talk to: a fake,
or a real one pointed at a simulator.
"""
from __future__ import annotations

import dataclasses

import pytest

from app.fiscal_documents.contract import (
    Account,
    CancelRequest,
    DocumentReference,
    DocumentStatus,
    FieldKind,
    FiscalIssuer,
    IssueRequest,
    MissingData,
    NotSupported,
    Refused,
)
from app.fiscal_documents.registry import get_issuer, issuers_for

MAX_CONSULTS = 10


async def settled(issuer: FiscalIssuer, account: Account, reference: DocumentReference):
    """Consult until the issuer is done with it, as a background job would."""
    for _ in range(MAX_CONSULTS):
        state = await issuer.consult(account, reference)
        if state.status is not DocumentStatus.PROCESSING:
            return state
    raise AssertionError("still processing")


class IssuerContract:
    @pytest.fixture
    def request_(self, document) -> IssueRequest:
        return IssueRequest(request_id="req-1", series="1", number=1, document=document)

    @pytest.fixture
    def reference(self, issuer, account, request_) -> DocumentReference:
        return DocumentReference(
            request_.request_id,
            request_.series,
            request_.number,
            locator=issuer.locator(account, request_),
        )

    def test_the_registry_finds_it_by_key_and_by_what_it_issues(self, issuer):
        spec = issuer.spec
        assert get_issuer(spec.key).spec == spec
        assert spec in [i.spec for i in issuers_for(spec.jurisdiction, spec.document_type)]

    def test_a_complete_document_has_nothing_missing(self, issuer, account, request_):
        assert issuer.validate(account, request_) == ()

    async def test_a_missing_datum_is_named_and_nothing_is_sent(
        self, issuer, account, request_, reference
    ):
        nobody = dataclasses.replace(request_.document.issuer, tax_ids={})
        broken = dataclasses.replace(
            request_, document=dataclasses.replace(request_.document, issuer=nobody)
        )
        missing = issuer.validate(account, broken)
        assert missing and all(item.field and item.message for item in missing)
        with pytest.raises(MissingData) as raised:
            await issuer.issue(account, broken)
        assert raised.value.fields == missing
        state = await issuer.consult(account, reference)
        assert state.status is DocumentStatus.NOT_FOUND

    def test_an_empty_setting_that_is_required_is_missing_data_too(
        self, issuer, account, request_
    ):
        empty = Account(environment=account.environment)
        missing = {item.field for item in issuer.validate(empty, request_)}
        required = {f"config.{item.key}" for item in issuer.spec.config_fields if item.required}
        assert required <= missing

    def test_the_answers_to_a_lookup_are_found_again_by_their_value(self, issuer, account):
        plain = {item.key for item in issuer.spec.config_fields if not item.is_sealed}
        for item in issuer.spec.config_fields:
            if item.kind is not FieldKind.LOOKUP:
                continue
            for option in issuer.options(item.key, "a", account.config):
                assert option.label and set(option.sets) <= plain - {item.key}
                found = issuer.options(item.key, option.value, account.config)
                assert [each.value for each in found] == [option.value]

    async def test_checking_does_what_the_spec_says(self, issuer, account, document):
        if issuer.spec.can_check:
            missing = await issuer.check(account, document.issuer.tax_ids)
            assert all(item.field and item.message for item in missing)
        else:
            with pytest.raises(NotSupported):
                await issuer.check(account, document.issuer.tax_ids)

    async def test_an_issued_document_is_found_without_its_key(
        self, issuer, account, request_, reference
    ):
        """The recovery path: the answer was lost, only the request is known."""
        first = await issuer.issue(account, request_)
        assert first.status in (DocumentStatus.ISSUED, DocumentStatus.PROCESSING)
        state = await settled(issuer, account, reference)
        assert state.status is DocumentStatus.ISSUED
        assert state.external_id and state.issued_at
        if first.status is DocumentStatus.ISSUED:
            assert first.external_id == state.external_id

    async def test_the_same_request_never_makes_a_second_document(
        self, issuer, account, request_, reference
    ):
        await issuer.issue(account, request_)
        issued = await settled(issuer, account, reference)
        try:
            repeated = await issuer.issue(account, request_)
        except Refused as refused:
            assert all(item.code and item.message for item in refused.refusals)
        else:
            assert repeated.external_id in (None, issued.external_id)
        again = await settled(issuer, account, reference)
        assert again.external_id == issued.external_id

    async def test_it_hands_over_its_files(self, issuer, account, request_, reference):
        await issuer.issue(account, request_)
        state = await settled(issuer, account, reference)
        full = dataclasses.replace(reference, external_id=state.external_id)
        files = await issuer.files(account, full)
        assert files
        assert len({item.format for item in files}) == len(files)
        for item in files:
            assert item.content and item.content_type
            assert item.filename.endswith(f".{item.format.extension}")

    async def test_cancelling_does_what_the_spec_says(
        self, issuer, account, request_, reference
    ):
        await issuer.issue(account, request_)
        state = await settled(issuer, account, reference)
        full = dataclasses.replace(reference, external_id=state.external_id)
        cancel = CancelRequest(reference=full, reason="The service was not provided")
        if not issuer.spec.can_cancel:
            with pytest.raises(NotSupported):
                await issuer.cancel(account, cancel)
            return
        await issuer.cancel(account, cancel)
        assert (await settled(issuer, account, full)).status is DocumentStatus.CANCELLED
        assert (await issuer.cancel(account, cancel)).status is DocumentStatus.CANCELLED

    def test_sealed_values_stay_out_of_the_text_of_an_account(self, account):
        for value in account.sealed.values():
            assert str(value) not in repr(account)
