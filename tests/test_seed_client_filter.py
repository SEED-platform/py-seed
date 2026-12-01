import json
from unittest import mock

import pytest
import requests

from pyseed.seed_client import SeedClient
from pyseed.seed_client_base import SEEDReadWriteClient
from tests.mocks import MockedSeedClient

FILTER_RESPONSE = {
    "pagination": {"page": 1, "start": 1, "end": 1, "num_pages": 1, "has_next": False, "has_previous": False, "total": 1},
    "cycle_id": 2,
    "results": [{"id": 15, "property_view_id": 21, "property_state_id": 33, "custom_id_1_12": "RPUID-1"}],
}


def test_filter_properties_sends_filters_and_returns_the_whole_response(seed_client: MockedSeedClient) -> None:
    seed_client.client.post.return_value = FILTER_RESPONSE

    result = seed_client.filter_properties(
        cycle_id=2,
        filters={"custom_id_1_12__exact": "RPUID-1"},
        shown_column_ids=[12, 40],
        per_page=5,
    )

    assert result == FILTER_RESPONSE
    seed_client.client.post.assert_called_once_with(
        endpoint="properties_filter",
        data_name="all",
        json={"profile_id": None},
        custom_id_1_12__exact="RPUID-1",
        cycle=2,
        page=1,
        per_page=5,
        include_related="false",
        shown_column_ids="12,40",
    )


def test_filter_properties_omits_shown_columns_when_none_are_given(seed_client: MockedSeedClient) -> None:
    seed_client.client.post.return_value = FILTER_RESPONSE

    seed_client.filter_properties(cycle_id="2", include_related=True)  # ty: ignore[invalid-argument-type]

    kwargs = seed_client.client.post.call_args.kwargs
    assert "shown_column_ids" not in kwargs
    assert kwargs["cycle"] == 2
    assert kwargs["include_related"] == "true"


def test_filter_properties_cannot_override_the_cycle_or_paging(seed_client: MockedSeedClient) -> None:
    seed_client.client.post.return_value = FILTER_RESPONSE

    seed_client.filter_properties(cycle_id=2, filters={"cycle": 99, "per_page": 1000})

    kwargs = seed_client.client.post.call_args.kwargs
    assert kwargs["cycle"] == 2
    assert kwargs["per_page"] == 100


@pytest.mark.parametrize(("page", "per_page", "message"), [(0, 10, "page must"), (1, 0, "per_page must")])
def test_filter_properties_rejects_invalid_paging(seed_client: MockedSeedClient, page: int, per_page: int, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        seed_client.filter_properties(cycle_id=2, page=page, per_page=per_page)

    seed_client.client.post.assert_not_called()


def test_filter_properties_puts_filters_in_the_query_string_not_the_body() -> None:
    """SEED reads column filters from the query string and profile_id from the body."""
    seed_client = SeedClient.__new__(SeedClient)
    seed_client.client = SEEDReadWriteClient(
        1,
        username="user@example.org",
        api_key="test-key",
        base_url="https://example.org",
    )
    url = "https://example.org/api/v3/properties/filter/"
    response = requests.Response()
    response.status_code = 200
    response.headers["Content-Type"] = "application/json"
    response._content = json.dumps(FILTER_RESPONSE).encode()
    response.request = requests.Request("POST", url).prepare()

    with mock.patch("pyseed.apibase.requests.post", return_value=response) as post:
        result = seed_client.filter_properties(
            cycle_id=2,
            filters={"custom_id_1_12__exact": "RPUID-1"},
            shown_column_ids=[12],
            per_page=5,
        )

    assert result == FILTER_RESPONSE
    assert post.call_args.args == (url,)
    sent = post.call_args.kwargs
    assert sent["json"] == {"profile_id": None}
    assert sent["params"] == {
        "organization_id": 1,
        "custom_id_1_12__exact": "RPUID-1",
        "cycle": 2,
        "page": 1,
        "per_page": 5,
        "include_related": "false",
        "shown_column_ids": "12",
    }
