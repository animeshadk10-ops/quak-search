import pytest
from pydantic import ValidationError

from quak_search.models import (
    AccountCredentials,
    ErrorEnvelope,
    FindRequest,
    FindResult,
    FreshnessFilter,
    InspectRequest,
    OpenRequest,
    SliceSummary,
    WarningItem,
)


def test_find_request_validates_contract_and_freshness() -> None:
    req = FindRequest(
        contract="agent-search/1",
        query="Cloudflare Workers paid plan",
        role="finance",
        freshness=FreshnessFilter(max_age_days=30),
    )
    assert req.freshness is not None
    assert req.freshness.max_age_days == 30

    with pytest.raises(ValidationError):
        FindRequest(
            contract="agent-search/1",
            query="test",
            role=None,
            freshness=FreshnessFilter(max_age_days=0),
        )


def test_find_result_clamps_trust_and_truncates_why() -> None:
    long_why = "x" * 350
    res = FindResult(
        url="https://example.org/docs",
        title="Docs",
        date="2026-01-15",
        trust=1.4,
        why=long_why,
    )
    assert res.trust == 1.0
    assert len(res.why) <= 300


def test_warning_truncates_detail_to_300_chars() -> None:
    warning = WarningItem(code="injection", detail="a" * 400)
    assert warning.code == "injection"
    assert len(warning.detail) <= 300


def test_slice_summary_requires_valid_kind_and_nonnegative_tokens() -> None:
    slice_item = SliceSummary(
        slice_id="pricing-table",
        kind="table",
        title="Pricing",
        tokens=42,
    )
    assert slice_item.kind == "table"
    with pytest.raises(ValidationError):
        SliceSummary(slice_id="bad", kind="image", title="Bad", tokens=1)  # type: ignore[arg-type]


def test_inspect_and_open_requests_with_optional_account() -> None:
    acct = AccountCredentials(
        username="u",
        password="p",
        login_url="https://example.org/login",
        cookie="sid=123",
    )
    inspect_req = InspectRequest(
        contract="agent-search/1",
        url="https://example.org/page",
        query="pricing",
        account=acct,
    )
    open_req = OpenRequest(
        contract="agent-search/1",
        url="https://example.org/page",
        slice_id="sec-1",
    )
    assert inspect_req.account is not None
    assert open_req.slice_id == "sec-1"


def test_error_envelope_shape() -> None:
    err = ErrorEnvelope.make("not_found", "No such slice.")
    assert err.model_dump() == {"error": {"code": "not_found", "message": "No such slice."}}
