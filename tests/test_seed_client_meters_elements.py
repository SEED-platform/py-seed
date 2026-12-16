"""Tests for the meter and element methods used to write meter readings and building elements."""

import json
from typing import Any
from unittest import mock

import pytest
import requests

from pyseed.exceptions import SEEDError, SEEDVersionError
from pyseed.seed_client import ELEMENTS_BULK_MAX, SeedClient
from pyseed.seed_client_base import URLS, SEEDReadWriteClient
from tests.mocks import MockedSeedClient

BASE = "https://example.org"


def wire_client() -> SeedClient:
    seed_client = SeedClient.__new__(SeedClient)
    seed_client.client = SEEDReadWriteClient(1, username="user@example.org", api_key="test-key", base_url=BASE)
    return seed_client


def json_response(method: str, url: str, body: Any, status_code: int = 200) -> requests.Response:
    response = requests.Response()
    response.status_code = status_code
    response.headers["Content-Type"] = "application/json"
    response._content = json.dumps(body).encode()
    response.request = requests.Request(method, url).prepare()
    return response


# --- meters ------------------------------------------------------------------------------


def test_create_meter_posts_the_meter_and_returns_it(seed_client: MockedSeedClient) -> None:
    seed_client.client.post.return_value = {"id": 9, "type": "Electric - Grid"}

    meter = seed_client.create_meter(3, "Electric - Grid", "Manual Entry", "account 1")

    assert meter == {"id": 9, "type": "Electric - Grid"}
    seed_client.client.post.assert_called_once_with(
        endpoint="properties_meters",
        url_args={"PK": 3},
        data_name="all",
        json={"type": "Electric - Grid", "source": "Manual Entry", "source_id": "account 1", "connection_type": "Imported"},
    )


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ({"meter_type": " "}, "meter_type must not be blank"),
        ({"source": ""}, "source must not be blank"),
        # SEED trims source_id, so a padded one would never match its meter again.
        ({"source_id": "  "}, "source_id must be a string without surrounding whitespace"),
        ({"source_id": "gas 1 "}, "source_id must be a string without surrounding whitespace"),
        ({"source_id": 7}, "source_id must be a string without surrounding whitespace"),
        ({"connection_type": "Receiving Service"}, 'connection_type must be "Imported" or "Exported"'),
    ],
)
def test_create_meter_validates_before_posting(seed_client: MockedSeedClient, arguments: dict[str, str], message: str) -> None:
    values = {"meter_type": "Natural Gas", "source": "Manual Entry", "source_id": "gas 1", **arguments}

    with pytest.raises(ValueError, match=message):
        seed_client.create_meter(3, **values)

    seed_client.client.post.assert_not_called()


def test_get_or_create_meter_still_creates_and_reuses_a_meter_without_a_source_id(seed_client: MockedSeedClient) -> None:
    # SEED accepts a blank source_id, and get_or_create_meter sent one before create_meter existed.
    seed_client.client.get.return_value = []
    seed_client.client.post.return_value = {"id": 6, "source_id": ""}

    assert seed_client.get_or_create_meter(3, "Electric - Grid", "Manual Entry", "") == {"id": 6, "source_id": ""}
    assert seed_client.client.post.call_args.kwargs["json"]["source_id"] == ""

    seed_client.client.post.reset_mock()
    seed_client.client.get.return_value = [{"id": 6, "type": "Electric - Grid", "source": "Manual Entry", "source_id": ""}]
    reused = seed_client.get_or_create_meter(3, "Electric - Grid", "Manual Entry", "")
    assert reused is not None
    assert reused["id"] == 6
    seed_client.client.post.assert_not_called()


def test_create_meter_refuses_an_answer_without_an_id(seed_client: MockedSeedClient) -> None:
    seed_client.client.post.return_value = {"status": "success"}

    with pytest.raises(SEEDError, match="no meter id"):
        seed_client.create_meter(3, "Natural Gas", "Manual Entry", "gas 1")


def test_get_or_create_meter_reuses_a_matching_meter(seed_client: MockedSeedClient) -> None:
    existing = {"id": 4, "type": "Natural Gas", "source": "Manual Entry", "source_id": "gas 1"}
    seed_client.client.get.return_value = [existing]

    assert seed_client.get_or_create_meter(3, "Natural Gas", "Manual Entry", "gas 1") == existing
    seed_client.client.post.assert_not_called()


def test_get_or_create_meter_creates_a_missing_meter(seed_client: MockedSeedClient) -> None:
    seed_client.client.get.return_value = []
    seed_client.client.post.return_value = {"id": 5}

    assert seed_client.get_or_create_meter(3, "Natural Gas", "Manual Entry", "gas 1", connection_type="Exported") == {"id": 5}
    assert seed_client.client.post.call_args.kwargs["json"]["connection_type"] == "Exported"


def test_get_meter_readings_reads_the_meter_readings_url() -> None:
    url = f"{BASE}/api/v3/properties/3/meters/7/readings/"
    rows = [{"start_time": "2024-01-01T00:00:00-07:00", "end_time": "2024-02-01T00:00:00-07:00", "reading": 341.0}]
    with mock.patch("pyseed.apibase.requests.get", return_value=json_response("GET", url, rows)) as get:
        assert wire_client().get_meter_readings(3, 7) == rows

    assert get.call_args.args == (url,)
    assert get.call_args.kwargs["params"]["organization_id"] == 1


def test_get_meter_readings_refuses_an_answer_that_is_not_a_list(seed_client: MockedSeedClient) -> None:
    seed_client.client.get.return_value = {"status": "success"}

    with pytest.raises(SEEDError, match="not a list"):
        seed_client.get_meter_readings(3, 7)


# --- elements ----------------------------------------------------------------------------


def test_get_property_elements_reads_the_property_elements_url() -> None:
    url = f"{BASE}/api/v3/properties/12/elements/"
    elements = [{"id": "SEC-1", "code": "D3020", "created": "2026-12-01T10:00:00Z", "modified": "2026-12-01T10:00:00Z"}]
    with mock.patch("pyseed.apibase.requests.get", return_value=json_response("GET", url, elements)) as get:
        assert wire_client().get_property_elements(12) == elements

    assert get.call_args.args == (url,)
    assert get.call_args.kwargs["params"]["organization_id"] == 1


def test_get_property_elements_refuses_an_answer_that_is_not_a_list(seed_client: MockedSeedClient) -> None:
    seed_client.client.get.return_value = {"detail": "nope"}

    with pytest.raises(SEEDError, match="not a list"):
        seed_client.get_property_elements(12)


def test_get_elements_reads_one_page() -> None:
    url = f"{BASE}/api/v3/elements/"
    page = {"page": 1, "num_pages": 3, "total": 51, "has_next": True, "has_previous": False, "start": 1, "end": 1, "results": [{"id": "A"}]}
    with mock.patch("pyseed.apibase.requests.get", return_value=json_response("GET", url, page)) as get:
        assert wire_client().get_elements(per_page=1) == page

    assert get.call_args.args == (url,)
    assert get.call_args.kwargs["params"] == {"organization_id": 1, "page": 1, "per_page": 1}


@pytest.mark.parametrize(("page", "per_page"), [(0, 25), (1, 0)])
def test_get_elements_validates_the_page(seed_client: MockedSeedClient, page: int, per_page: int) -> None:
    with pytest.raises(ValueError, match="at least 1"):
        seed_client.get_elements(page=page, per_page=per_page)

    seed_client.client.list.assert_not_called()


def test_get_element_quotes_the_element_id_in_the_url() -> None:
    url = f"{BASE}/api/v3/elements/AHU%231%20east/"
    with mock.patch("pyseed.apibase.requests.get", return_value=json_response("GET", url, {"id": "AHU#1 east", "code": "D3040"})) as get:
        assert wire_client().get_element("AHU#1 east") == {"id": "AHU#1 east", "code": "D3040"}

    assert get.call_args.args == (url,)


def test_get_element_returns_none_when_seed_has_no_such_element() -> None:
    url = f"{BASE}/api/v3/elements/SEC-404/"
    missing = json_response("GET", url, {"detail": "No Element matches the given query."}, status_code=404)
    with mock.patch("pyseed.apibase.requests.get", return_value=missing):
        assert wire_client().get_element("SEC-404") is None


def test_get_element_passes_other_errors_on() -> None:
    url = f"{BASE}/api/v3/elements/SEC-1/"
    denied = json_response("GET", url, {"status": "error", "message": "Permission denied"}, status_code=403)
    with mock.patch("pyseed.apibase.requests.get", return_value=denied), pytest.raises(SEEDError) as raised:
        wire_client().get_element("SEC-1")

    assert raised.value.status_code == 403


@pytest.mark.parametrize("element_id", ["", " SEC-1", "SEC-1 ", "a/b", "123.0", "bulk", "filter"])
def test_get_element_refuses_ids_seed_cannot_look_up(seed_client: MockedSeedClient, element_id: str) -> None:
    with pytest.raises(ValueError, match=r"element_id|cannot look up"):
        seed_client.get_element(element_id)

    seed_client.client.list.assert_not_called()


ELEMENT = {"property_id": 12, "id": "SEC-1", "code": "D3020", "condition_index": 80.0, "extra_data": {"Component_SubType": "Boiler"}}
BULK_URL = f"{BASE}/api/v3/elements/bulk/"


def test_upsert_elements_bulk_posts_the_batch_and_returns_the_counts() -> None:
    answer = json_response("POST", BULK_URL, {"status": "success", "added": 1, "updated": 1})
    with mock.patch("pyseed.apibase.requests.post", return_value=answer) as post:
        result = wire_client().upsert_elements_bulk([ELEMENT, {**ELEMENT, "id": "SEC-2"}])

    assert result == {"added": 1, "updated": 1}
    assert post.call_args.args == (BULK_URL,)
    assert post.call_args.kwargs["params"]["organization_id"] == 1
    assert post.call_args.kwargs["json"] == [ELEMENT, {**ELEMENT, "id": "SEC-2"}]


@pytest.mark.parametrize(
    ("elements", "message"),
    [
        ([], "non-empty list"),
        ({"id": "SEC-1"}, "non-empty list"),
        ([ELEMENT] * 2, "repeats element id 'SEC-1'"),
        ([{**ELEMENT, "id": 7}, {**ELEMENT, "id": "7"}], "repeats element id '7'"),
        (["SEC-1"], r"elements\[0\] must be a dict with an id"),
        ([{"code": "D3020"}], r"elements\[0\] must be a dict with an id"),
        ([{**ELEMENT, "id": " SEC-1"}], "surrounding whitespace"),
        ([{**ELEMENT, "id": "  "}], "blank id"),
        ([{**ELEMENT, "condition_index": float("nan")}], "can be sent as JSON"),
    ],
)
def test_upsert_elements_bulk_validates_before_posting(seed_client: MockedSeedClient, elements: Any, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        seed_client.upsert_elements_bulk(elements)

    seed_client.client.post.assert_not_called()


def test_upsert_elements_bulk_takes_at_most_one_seed_batch(seed_client: MockedSeedClient) -> None:
    elements = [{**ELEMENT, "id": f"SEC-{index}"} for index in range(ELEMENTS_BULK_MAX + 1)]

    with pytest.raises(ValueError, match=f"at most {ELEMENTS_BULK_MAX} items"):
        seed_client.upsert_elements_bulk(elements)


@pytest.mark.parametrize(
    ("status_code", "body"),
    [
        # SEED without the endpoint: its read-only element lookup takes "bulk" as an element id.
        (405, {"detail": 'Method "POST" not allowed.'}),
        (404, {"status": "error", "message": "Endpoint could not be found"}),
    ],
)
def test_upsert_elements_bulk_explains_a_seed_without_the_endpoint(status_code: int, body: dict[str, str]) -> None:
    answer = json_response("POST", BULK_URL, body, status_code=status_code)
    with mock.patch("pyseed.apibase.requests.post", return_value=answer), pytest.raises(SEEDVersionError) as raised:
        wire_client().upsert_elements_bulk([ELEMENT])

    assert "4cd160ea1" in str(raised.value)
    assert raised.value.__context__ is None


def test_upsert_elements_bulk_keeps_seeds_access_error_without_the_batch() -> None:
    message = "One or more properties do not exist or are not accessible."
    answer = json_response("POST", BULK_URL, {"status": "error", "message": message}, status_code=404)
    with mock.patch("pyseed.apibase.requests.post", return_value=answer), pytest.raises(SEEDError) as raised:
        wire_client().upsert_elements_bulk([ELEMENT])

    error = raised.value
    assert not isinstance(error, SEEDVersionError)
    assert error.error == message
    assert error.status_code == 404
    assert error.kwargs == {}
    assert "Component_SubType" not in str(error)
    assert "Component_SubType" not in repr(error.args)
    assert error.__context__ is None


def test_upsert_elements_bulk_refuses_an_answer_without_counts(seed_client: MockedSeedClient) -> None:
    seed_client.client.post.return_value = {"status": "success"}

    with pytest.raises(SEEDError, match="how many elements it added and updated"):
        seed_client.upsert_elements_bulk([ELEMENT])


def test_get_uniformat_codes_reads_the_code_list() -> None:
    url = f"{BASE}/api/v3/uniformat/"
    codes = [{"id": "D3020", "category": "Heat Generating Systems", "parent": "D30"}]
    with mock.patch("pyseed.apibase.requests.get", return_value=json_response("GET", url, codes)) as get:
        assert wire_client().get_uniformat_codes() == codes

    assert get.call_args.args == (url,)


def test_get_uniformat_codes_refuses_an_answer_that_is_not_a_list(seed_client: MockedSeedClient) -> None:
    seed_client.client.list.return_value = {"results": []}

    with pytest.raises(SEEDError, match="not a list"):
        seed_client.get_uniformat_codes()


def test_new_endpoints_are_registered() -> None:
    urls = URLS["v3"]
    assert urls["elements"] == "/api/v3/elements/"
    assert urls["elements_bulk"] == "/api/v3/elements/bulk/"
    assert urls["elements_detail"] == "/api/v3/elements/ELEMENT_ID/"
    assert urls["uniformat"] == "/api/v3/uniformat/"
