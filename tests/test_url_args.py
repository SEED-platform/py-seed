"""url_args fill whole segments of the URL path, and nothing else."""

from unittest import mock
from urllib.parse import quote

import pytest

from pyseed.seed_client_base import SEEDReadWriteClient, _replace_url_args
from tests.mocks import MockedSeedClient

URL = "seed.example.org:443/api/v3/progress/PROGRESS_KEY/"


@pytest.mark.parametrize("scheme", ["", "https://"])
@pytest.mark.parametrize("key", ["seed.example.org", "seed.example.org:443", "https:", "", "api/v3"])
def test_url_args_leave_the_scheme_host_port_and_partial_segments_alone(scheme: str, key: str) -> None:
    assert _replace_url_args(scheme + URL, {key: "other"}) == scheme + URL


def test_url_args_leave_the_query_alone() -> None:
    url = "https://seed.example.org/api/PK/?next=/PK/#/PK/"

    assert _replace_url_args(url, {"PK": 4}) == "https://seed.example.org/api/4/?next=/PK/#/PK/"


@pytest.mark.parametrize(
    "value",
    ["", ".", "..", "../organizations/1", "a/b", "a\\b", "a?b=1", "a#b", "a\nb", ".\t.", "%2e%2E", "%2E", "a%2Fb", "a%5C..%2F"],
)
def test_url_args_refuse_values_that_change_the_path(value: str) -> None:
    with pytest.raises(ValueError, match="url_args"):
        _replace_url_args(URL, {"PROGRESS_KEY": value})


@pytest.mark.parametrize(
    "value",
    [
        7,
        ":1:SEED:save_raw_data:PROG:57",
        ":1:SEED:analysis-Pending Creation:PROG:12",
        ":1:SEED:update_multiple_columns:PROG:1-12-15",
        ":1:SEED:set_update_to_now:PROG:metadata0a1b",
        "progress-key",
        # get_element percent-encodes ids, which may contain these characters
        quote("AHU #1? 50% (east)", safe=""),
        quote("a%2Fb", safe=""),
    ],
)
def test_url_args_keep_legitimate_values(value: object) -> None:
    assert _replace_url_args(URL, {"PROGRESS_KEY": value}) == URL.replace("PROGRESS_KEY", str(value))


def test_url_args_fill_several_segments() -> None:
    url = "http://localhost:8000/api/v3/properties/PK/meters/METER_PK/readings/"

    assert _replace_url_args(url, {"PK": 1, "METER_PK": 2}) == "http://localhost:8000/api/v3/properties/1/meters/2/readings/"


def test_a_refused_value_sends_no_request() -> None:
    client = SEEDReadWriteClient(1, username="user", api_key="fake", base_url="seed.example.org")

    with mock.patch("pyseed.apibase.requests.get") as get, pytest.raises(ValueError, match="url_args"):
        client.list(endpoint="progress", url_args={"PROGRESS_KEY": "../organizations/1"})

    get.assert_not_called()


def test_track_progress_result_raises_for_a_refused_key_instead_of_polling_forever(seed_client: MockedSeedClient) -> None:
    seed_client.client = SEEDReadWriteClient(1, username="user", api_key="fake", base_url="seed.example.org")  # ty: ignore[invalid-assignment]

    with (
        mock.patch("pyseed.apibase.requests.get") as get,
        mock.patch("pyseed.seed_client.time.sleep", side_effect=AssertionError("kept polling")),
        pytest.raises(ValueError, match="url_args"),
    ):
        seed_client.track_progress_result("../organizations/1")

    get.assert_not_called()
