"""Tests for the organization setup methods: cycles, columns, organization settings,
column list profiles, and the accountability hierarchy."""

import json
import logging
import re
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
import requests

from pyseed.exceptions import SEEDError
from pyseed.seed_client import (
    _WITHHELD_ANSWER,
    ORGANIZATION_SECRET_SETTINGS,
    ORGANIZATION_SETTINGS,
    SeedClient,
)
from pyseed.seed_client_base import SEEDReadWriteClient
from tests.mocks import MockedSeedClient

THIS_FILE = Path(__file__).resolve()

# --- cycles --------------------------------------------------------------------------


def test_update_cycle_sends_the_name_and_both_dates(seed_client: MockedSeedClient) -> None:
    cycle = {"id": 2, "name": "2024 Calendar Year", "start": "2024-01-01", "end": "2025-01-01"}
    seed_client.client.put.return_value = cycle

    result = seed_client.update_cycle(2, "2024 Calendar Year", date(2024, 1, 1), date(2025, 1, 1))

    assert result == cycle
    seed_client.client.put.assert_called_once_with(
        2,
        endpoint="cycles",
        data_name="cycles",
        json={"name": "2024 Calendar Year", "start": "2024-01-01", "end": "2025-01-01"},
    )


def test_update_cycle_rejects_a_blank_name(seed_client: MockedSeedClient) -> None:
    with pytest.raises(ValueError, match="cycle_name must not be blank"):
        seed_client.update_cycle(2, "  ", date(2024, 1, 1), date(2025, 1, 1))

    seed_client.client.put.assert_not_called()


def test_get_or_create_cycle_warns_about_duplicates_without_printing(
    seed_client: MockedSeedClient, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    # Anything printed to stdout corrupts an MCP server's stdio stream.
    cycle = {"id": 2, "name": "2024", "start": "2024-01-01", "end": "2025-01-01"}
    seed_client.client.list.return_value = [cycle, {**cycle, "id": 3}]

    with caplog.at_level(logging.WARNING):
        result = seed_client.get_or_create_cycle("2024", date(2024, 1, 1), date(2025, 1, 1))

    assert result == cycle
    assert capsys.readouterr().out == ""
    assert "More than one cycle named '2024'" in caplog.text


# --- columns -------------------------------------------------------------------------


def test_get_columns_sends_no_options_by_default(seed_client: MockedSeedClient) -> None:
    seed_client.client.list.return_value = {"status": "success", "columns": []}

    assert seed_client.get_columns() == {"status": "success", "columns": []}
    seed_client.client.list.assert_called_once_with(endpoint="columns")


def test_get_columns_can_ask_for_stored_display_names(seed_client: MockedSeedClient) -> None:
    seed_client.client.list.return_value = {"status": "success", "columns": []}

    seed_client.get_columns(inventory_type="taxlot", display_units=False)

    seed_client.client.list.assert_called_once_with(endpoint="columns", inventory_type="taxlot", display_units="false")


def test_get_columns_rejects_an_unknown_inventory_type(seed_client: MockedSeedClient) -> None:
    with pytest.raises(ValueError, match="inventory_type must be"):
        seed_client.get_columns(inventory_type="Property")

    seed_client.client.list.assert_not_called()


def test_create_column_posts_to_the_given_table(seed_client: MockedSeedClient) -> None:
    column = {"id": 151, "column_name": "Site UID", "table_name": "TaxLotState", "data_type": "integer"}
    seed_client.client.post.return_value = column

    result = seed_client.create_column(
        "Site UID",
        table_name="TaxLotState",
        display_name="Site UID",
        column_description="Site unique identifier",
        data_type="integer",
    )

    assert result == column
    seed_client.client.post.assert_called_once_with(
        endpoint="columns",
        data_name="column",
        json={
            "column_name": "Site UID",
            "table_name": "TaxLotState",
            "data_type": "integer",
            "display_name": "Site UID",
            "column_description": "Site unique identifier",
        },
    )


def test_create_column_leaves_out_unset_names(seed_client: MockedSeedClient) -> None:
    seed_client.create_column("Street")

    assert seed_client.client.post.call_args.kwargs["json"] == {
        "column_name": "Street",
        "table_name": "PropertyState",
        "data_type": "string",
    }


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"column_name": " "}, "column_name must not be blank"),
        ({"column_name": "Street", "table_name": "Property"}, "table_name must be"),
    ],
)
def test_create_column_validates_before_posting(seed_client: MockedSeedClient, kwargs: dict[str, Any], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        seed_client.create_column(**kwargs)

    seed_client.client.post.assert_not_called()


def test_update_columns_keys_changes_by_column_id_string(seed_client: MockedSeedClient) -> None:
    progress = {"status": "not-started", "progress": 0, "progress_key": ":1:SEED:update_multiple_columns:PROG:1-12-15"}
    seed_client.client.post.return_value = progress

    result = seed_client.update_columns(
        "PropertyState",
        {12: {"display_name": "RPUID"}, 15: {"is_matching_criteria": True}},
    )

    assert result == progress
    seed_client.client.post.assert_called_once_with(
        endpoint="columns_update_multiple",
        data_name="all",
        json={
            "table_name": "PropertyState",
            "changes": {"12": {"display_name": "RPUID"}, "15": {"is_matching_criteria": True}},
        },
    )


@pytest.mark.parametrize(
    ("table_name", "changes", "message"),
    [
        ("Property", {12: {"display_name": "RPUID"}}, "table_name must be"),
        ("PropertyState", {}, "changes must not be empty"),
        ("PropertyState", {12: {}}, "changes for column 12 must be a non-empty dict"),
        ("PropertyState", {12: "RPUID"}, "changes for column 12 must be a non-empty dict"),
    ],
)
def test_update_columns_validates_before_posting(
    seed_client: MockedSeedClient, table_name: str, changes: dict[int, Any], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        seed_client.update_columns(table_name, changes)

    seed_client.client.post.assert_not_called()


def test_update_columns_raises_when_seed_was_starting_another_update(seed_client: MockedSeedClient) -> None:
    seed_client.client.post.return_value = {"error": "locked", "progress_key": "key"}

    with pytest.raises(SEEDError, match="starting another update of these columns"):
        seed_client.update_columns("PropertyState", {12: {"display_name": "RPUID"}})


def test_get_matching_criteria_columns(seed_client: MockedSeedClient) -> None:
    seed_client.client.org_id = 1
    criteria = {"PropertyState": ["custom_id_1", "ubid"]}
    seed_client.client.get.return_value = criteria

    assert seed_client.get_matching_criteria_columns() == criteria
    seed_client.client.get.assert_called_once_with(
        None,
        required_pk=False,
        endpoint="organizations_matching_criteria_columns",
        url_args={"PK": 1},
        data_name="all",
    )


# --- organization settings -----------------------------------------------------------


# SEED's answer to a save_settings request that saved the settings.
SAVED = {"status": "success"}


def organization(**overrides: Any) -> dict[str, Any]:
    """A full organization as GET /api/v3/organizations/{id}/ returns it."""
    org: dict[str, Any] = {key: f"current {key}" for key in ORGANIZATION_SETTINGS}
    org.update(
        {
            "id": 1,
            "cycles": [],
            "geocoding_enabled": True,
            "default_reports_x_axis_options": [{"id": 40, "column_name": "gross_floor_area"}],
            "default_reports_y_axis_options": [],
            "display_meter_units": {"Default": "kBtu (thousand Btu)", "Natural Gas": "kBtu (thousand Btu)"},
            "display_meter_water_units": {"Default": "Gallons (US)"},
        }
    )
    org.update({key: f"secret {key}" for key in ORGANIZATION_SECRET_SETTINGS})
    org.update(overrides)
    return org


def test_get_organization_returns_the_full_organization_by_default(seed_client: MockedSeedClient) -> None:
    seed_client.client.org_id = 1
    seed_client.client.get.return_value = {"id": 1, "name": "Army"}

    assert seed_client.get_organization() == {"id": 1, "name": "Army"}
    seed_client.client.get.assert_called_once_with(1, endpoint="organizations", data_name="organization", brief="false")


def test_get_organization_can_be_brief(seed_client: MockedSeedClient) -> None:
    seed_client.client.org_id = 1

    seed_client.get_organization(brief=True)

    assert seed_client.client.get.call_args.kwargs["brief"] == "true"


def test_update_organization_settings_sends_every_setting(seed_client: MockedSeedClient) -> None:
    seed_client.client.org_id = 1
    seed_client.client.put.return_value = SAVED
    current = organization()
    merged_units = {"Default": "kBtu (thousand Btu)", "Natural Gas": "MBtu/MMBtu (million Btu)"}
    after = organization(geocoding_enabled=False, display_meter_units=merged_units)
    seed_client.client.get.side_effect = [current, after]

    result = seed_client.update_organization_settings(
        {"geocoding_enabled": False, "display_meter_units": {"Natural Gas": "MBtu/MMBtu (million Btu)"}}
    )

    body = seed_client.client.put.call_args.kwargs["json"]["organization"]
    assert set(body) == set(ORGANIZATION_SETTINGS)
    assert body["geocoding_enabled"] is False
    # The meter units are merged rather than replaced.
    assert body["display_meter_units"] == merged_units
    # The axis options go back as column IDs.
    assert body["default_reports_x_axis_options"] == [40]
    assert body["default_reports_y_axis_options"] == []
    # Credentials go back unchanged, so SEED keeps them.
    for key in ORGANIZATION_SECRET_SETTINGS:
        assert body[key] == f"secret {key}"
    assert body["name"] == "current name"
    seed_client.client.put.assert_called_once_with(
        None,
        required_pk=False,
        endpoint="organizations_save_settings",
        url_args={"PK": 1},
        data_name="all",
        json={"organization": body},
    )

    assert result == {
        "before": {"geocoding_enabled": True, "display_meter_units": current["display_meter_units"]},
        "after": {"geocoding_enabled": False, "display_meter_units": merged_units},
        "ignored": [],
    }
    assert not any("secret" in str(value) for value in result.values())


def test_update_organization_settings_reports_changes_seed_ignored(seed_client: MockedSeedClient) -> None:
    seed_client.client.org_id = 1
    seed_client.client.put.return_value = SAVED
    # SEED keeps the old unit when the new one is not one of its choices.
    seed_client.client.get.side_effect = [organization(), organization()]

    result = seed_client.update_organization_settings({"display_units_eui": "kBtu/sf/yr"})

    assert result["ignored"] == ["display_units_eui"]
    assert result["after"] == {"display_units_eui": "current display_units_eui"}


def test_update_organization_settings_sends_write_only_settings_without_reading_them_back(seed_client: MockedSeedClient) -> None:
    seed_client.client.org_id = 1
    seed_client.client.put.return_value = SAVED
    seed_client.client.get.side_effect = [organization(), organization()]

    result = seed_client.update_organization_settings({"query_threshold": 5})

    assert seed_client.client.put.call_args.kwargs["json"]["organization"]["query_threshold"] == 5
    assert result == {"before": {}, "after": {}, "ignored": []}


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({}, "changes must not be empty"),
        ({"geocoding": False}, r"Unknown organization settings: \['geocoding'\]"),
        ({"display_meter_units": "therms"}, "display_meter_units must be a dict"),
    ],
)
def test_update_organization_settings_validates_before_reading(
    seed_client: MockedSeedClient, changes: dict[str, Any], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        seed_client.update_organization_settings(changes)

    seed_client.client.get.assert_not_called()
    seed_client.client.put.assert_not_called()


def test_update_organization_settings_refuses_when_a_setting_is_missing(seed_client: MockedSeedClient) -> None:
    seed_client.client.org_id = 1
    current = organization()
    del current["require_2fa"]
    seed_client.client.get.return_value = current

    with pytest.raises(SEEDError, match=r"saving would reset them: \['require_2fa'\]") as raised:
        seed_client.update_organization_settings({"geocoding_enabled": False})

    seed_client.client.put.assert_not_called()
    assert_no_credentials(raised.value)


@pytest.mark.parametrize(
    ("value", "problem"),
    [
        pytest.param(float("nan"), "Out of range float", id="nan"),
        pytest.param(Decimal(3), "Decimal is not JSON serializable", id="decimal"),
    ],
)
def test_update_organization_settings_refuses_a_value_it_cannot_send_before_reading(
    seed_client: MockedSeedClient, value: Any, problem: str
) -> None:
    with pytest.raises(ValueError, match=f"changes must hold only values that can be sent as JSON: .*{problem}"):
        seed_client.update_organization_settings({"ubid_threshold": value})

    seed_client.client.get.assert_not_called()


def test_update_organization_settings_sends_axis_options_as_column_ids(seed_client: MockedSeedClient) -> None:
    seed_client.client.org_id = 1
    seed_client.client.put.return_value = SAVED
    after_options = [{"id": 41, "column_name": "site_eui"}, {"id": 40, "column_name": "gross_floor_area"}]
    seed_client.client.get.side_effect = [organization(), organization(default_reports_x_axis_options=after_options)]

    # The column objects GET returns are accepted as well as IDs.
    result = seed_client.update_organization_settings(
        {"default_reports_x_axis_options": [{"id": 40, "column_name": "gross_floor_area"}, 41]}
    )

    assert seed_client.client.put.call_args.kwargs["json"]["organization"]["default_reports_x_axis_options"] == [40, 41]
    # SEED returns the options as column objects, in its own order; that is not an ignored change.
    assert result["ignored"] == []


def test_update_organization_settings_expects_seeds_sign_up_line(seed_client: MockedSeedClient) -> None:
    seed_client.client.org_id = 1
    seed_client.client.put.return_value = SAVED
    saved = "Welcome to SEED.\n\nSign up here: {{sign_up_link}}"
    seed_client.client.get.side_effect = [organization(), organization(new_user_email_content=saved)]

    result = seed_client.update_organization_settings({"new_user_email_content": "Welcome to SEED."})

    assert result["ignored"] == []


def test_get_valid_meter_types_and_units(seed_client: MockedSeedClient) -> None:
    units = {"energy": {"Natural Gas": ["therms"]}, "water": {"Potable Indoor": ["Gallons (US)"]}}
    seed_client.client.list.return_value = units

    assert seed_client.get_valid_meter_types_and_units() == units
    seed_client.client.list.assert_called_once_with(endpoint="valid_meter_types_and_units", data_name="all")


# --- column list profiles ------------------------------------------------------------


def test_get_column_list_profile(seed_client: MockedSeedClient) -> None:
    profile = {"id": 3, "name": "Populated", "columns": []}
    seed_client.client.get.return_value = profile

    assert seed_client.get_column_list_profile(3) == profile
    seed_client.client.get.assert_called_once_with(3, endpoint="column_list_profiles", data_name="data")


def test_show_populated_columns(seed_client: MockedSeedClient) -> None:
    profile = {"id": 3, "name": "Populated", "columns": [{"id": 12}]}
    seed_client.client.put.return_value = profile

    assert seed_client.show_populated_columns(3, 2) == profile
    seed_client.client.put.assert_called_once_with(
        None,
        required_pk=False,
        endpoint="column_list_profiles_pk_show_populated",
        data_name="data",
        json={"cycle_id": 2, "inventory_type": "Property"},
        url_args={"PK": 3},
    )


def test_show_populated_columns_rejects_an_unknown_inventory_type(seed_client: MockedSeedClient) -> None:
    with pytest.raises(ValueError, match="inventory_type must be"):
        seed_client.show_populated_columns(3, 2, inventory_type="Taxlot")

    seed_client.client.put.assert_not_called()


def test_trigger_show_only_populated_keeps_its_behavior_without_printing(
    seed_client: MockedSeedClient, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_client.client.list.return_value = [{"id": 3, "name": "Populated"}]
    seed_client.client.put.return_value = {"id": 3, "name": "Populated", "columns": []}

    result = seed_client.trigger_show_only_populated(2, "Populated", inventory_type="Taxlot")

    assert result == {"id": 3, "name": "Populated", "columns": []}
    assert capsys.readouterr().out == ""
    # SEED treats any inventory type but "Property" as "Tax Lot", as it always has.
    assert seed_client.client.put.call_args.kwargs["json"] == {"cycle_id": 2, "inventory_type": "Tax Lot"}


# --- accountability hierarchy ----------------------------------------------------------


def test_add_access_level_instance(seed_client: MockedSeedClient) -> None:
    seed_client.client.org_id = 1
    tree = {"access_level_names": ["Army", "Installation"], "access_level_tree": []}
    seed_client.client.post.return_value = tree

    assert seed_client.add_access_level_instance("7", "Fort Carson") == tree  # ty: ignore[invalid-argument-type]
    seed_client.client.post.assert_called_once_with(
        endpoint="organizations_access_level_add_instance",
        data_name="all",
        json={"parent_id": 7, "name": "Fort Carson"},
        url_args={"PK": 1},
    )


def test_rename_access_level_instance(seed_client: MockedSeedClient) -> None:
    seed_client.client.org_id = 1
    seed_client.client.put.return_value = {"status": "success"}

    assert seed_client.rename_access_level_instance(5, "Army") == {"status": "success"}
    seed_client.client.put.assert_called_once_with(
        None,
        required_pk=False,
        endpoint="organizations_access_level_edit_instance",
        data_name="all",
        json={"name": "Army"},
        url_args={"ORG_ID": 1, "PK": 5},
    )


@pytest.mark.parametrize("method", ["add_access_level_instance", "rename_access_level_instance"])
def test_access_level_instance_names_must_not_be_blank(seed_client: MockedSeedClient, method: str) -> None:
    with pytest.raises(ValueError, match="name must not be blank"):
        getattr(seed_client, method)(5, " ")

    seed_client.client.post.assert_not_called()
    seed_client.client.put.assert_not_called()


# --- URLs on the wire ----------------------------------------------------------------


def wire_client() -> SeedClient:
    seed_client = SeedClient.__new__(SeedClient)
    seed_client.client = SEEDReadWriteClient(1, username="user@example.org", api_key="test-key", base_url="https://example.org")
    return seed_client


def json_response(method: str, url: str, body: Any) -> requests.Response:
    response = requests.Response()
    response.status_code = 200
    response.headers["Content-Type"] = "application/json"
    response._content = json.dumps(body).encode()
    response.request = requests.Request(method, url).prepare()
    return response


@pytest.mark.parametrize(
    ("verb", "call", "url"),
    [
        (
            "put",
            lambda client: client.rename_access_level_instance(5, "Army"),
            "https://example.org/api/v3/organizations/1/access_levels/5/edit_instance/",
        ),
        (
            "post",
            lambda client: client.add_access_level_instance(5, "Fort Carson"),
            "https://example.org/api/v3/organizations/1/access_levels/add_instance/",
        ),
        (
            "post",
            lambda client: client.update_columns("PropertyState", {12: {"display_name": "RPUID"}}),
            "https://example.org/api/v3/columns/update_multiple/",
        ),
        (
            "get",
            lambda client: client.get_matching_criteria_columns(),
            "https://example.org/api/v3/organizations/1/matching_criteria_columns/",
        ),
        (
            "get",
            lambda client: client.get_valid_meter_types_and_units(),
            "https://example.org/api/v3/properties/valid_meter_types_and_units/",
        ),
        (
            "get",
            lambda client: client.get_organization_access_level_descendant_tree(),
            "https://example.org/api/v3/organizations/1/access_levels/descendant_tree/",
        ),
        (
            "put",
            lambda client: client.show_populated_columns(3, 2),
            "https://example.org/api/v3/column_list_profiles/3/show_populated/",
        ),
    ],
)
def test_new_endpoints_resolve_to_seed_urls(verb: str, call: Any, url: str) -> None:
    body = {"status": "success", "data": {"id": 3}, "access_level_names": []}
    with mock.patch(f"pyseed.apibase.requests.{verb}", return_value=json_response(verb.upper(), url, body)) as request:
        call(wire_client())

    assert request.call_args.args == (url,)
    assert request.call_args.kwargs["params"]["organization_id"] == 1


def test_save_settings_resolves_to_its_seed_url() -> None:
    url = "https://example.org/api/v3/organizations/1/save_settings/"
    current = organization()
    get_url = "https://example.org/api/v3/organizations/1/"
    get_response = json_response("GET", get_url, {"status": "success", "organization": current})
    with (
        mock.patch("pyseed.apibase.requests.get", return_value=get_response),
        mock.patch("pyseed.apibase.requests.put", return_value=json_response("PUT", url, {"status": "success"})) as put,
    ):
        wire_client().update_organization_settings({"max_data_charted": 6000})

    assert put.call_args.args == (url,)
    assert put.call_args.kwargs["json"]["organization"]["max_data_charted"] == 6000


def test_a_failed_settings_save_does_not_put_credentials_in_the_error() -> None:
    # The save request carries every credential, and a SEEDError normally lists its request.
    url = "https://example.org/api/v3/organizations/1/save_settings/"
    get_url = "https://example.org/api/v3/organizations/1/"
    get_response = json_response("GET", get_url, {"status": "success", "organization": organization()})
    denied = json_response("PUT", url, {"status": "error", "message": "Permission denied"})
    denied.status_code = 403
    with (
        mock.patch("pyseed.apibase.requests.get", return_value=get_response),
        mock.patch("pyseed.apibase.requests.put", return_value=denied),
        pytest.raises(SEEDError) as raised,
    ):
        wire_client().update_organization_settings({"display_decimal_places": 3})

    assert raised.value.error == "Permission denied"
    assert raised.value.status_code == 403
    # Raised outside the except block, so the original error (with the request) is not attached.
    assert raised.value.__cause__ is None
    assert raised.value.__context__ is None
    for key in ORGANIZATION_SECRET_SETTINGS:
        assert f"secret {key}" not in str(raised.value)
        assert f"secret {key}" not in repr(raised.value.args)


def failed_settings_save(answer: dict[str, Any], changes: dict[str, Any] | None = None, status_code: int = 400) -> SEEDError:
    """Return the error update_organization_settings raises when SEED answers the save with ``answer``."""
    url = "https://example.org/api/v3/organizations/1/save_settings/"
    get_url = "https://example.org/api/v3/organizations/1/"
    get_response = json_response("GET", get_url, {"status": "success", "organization": organization()})
    failed = json_response("PUT", url, answer)
    failed.status_code = status_code
    with (
        mock.patch("pyseed.apibase.requests.get", return_value=get_response),
        mock.patch("pyseed.apibase.requests.put", return_value=failed),
        pytest.raises(SEEDError) as raised,
    ):
        wire_client().update_organization_settings(changes or {"display_decimal_places": 3})
    return raised.value


def assert_no_credentials(error: SEEDError, *credentials: str) -> None:
    stored = [f"secret {key}" for key in ORGANIZATION_SECRET_SETTINGS]
    for credential in (*credentials, *stored):
        assert credential not in str(error)
        assert credential not in repr(error.args)
        assert credential not in repr(vars(error))
    # The error keeps only plain values: not the original exception, its request, or its answer.
    assert error.kwargs == {}
    assert getattr(error, "__notes__", None) is None
    for value in (*error.args, *vars(error).values()):
        assert value is None or isinstance(value, (str, int, dict)), value
    # No py-seed frame kept by the traceback may hold the credentials read from SEED, though
    # the caller's own changes may stay. This module's frames hold credential-bearing answers
    # on purpose, so they are skipped.
    traceback = error.__traceback__
    while traceback is not None:
        frame = traceback.tb_frame
        if Path(frame.f_code.co_filename).resolve() != THIS_FILE:
            for credential in stored:
                assert credential not in repr(frame.f_locals), frame.f_code.co_name
        traceback = traceback.tb_next


@pytest.mark.parametrize(
    ("answer", "credentials"),
    [
        # Without a message, py-seed puts the whole response into the error.
        pytest.param({"status": "error", "organization": organization()}, (), id="whole response"),
        # Only the whole-response rule catches this: a sub-organization's credentials are
        # not among the ones the message is searched for.
        pytest.param(
            {"status": "error", "organization": {"id": 1, "sub_orgs": [{"id": 2, "mapquest_api_key": "child key"}]}},
            ("child key",),
            id="whole response with a sub-organization's credential",
        ),
        pytest.param({"status": "error", "message": "secret mapquest_api_key is not a valid key"}, (), id="message"),
        pytest.param({"status": "error", "message": {"at_organization_token": "secret at_organization_token"}}, (), id="message not text"),
    ],
)
def test_a_failed_settings_save_leaves_out_an_answer_that_could_hold_credentials(
    answer: dict[str, Any], credentials: tuple[str, ...]
) -> None:
    error = failed_settings_save(answer)

    assert error.error == _WITHHELD_ANSWER
    assert error.status_code == 400
    assert error.verb == "PUT"
    assert error.url == "https://example.org/api/v3/organizations/1/save_settings/"
    assert error.__context__ is None
    assert_no_credentials(error, *credentials)


def test_a_failed_settings_save_leaves_out_a_message_with_a_replaced_credential() -> None:
    # The request no longer holds the stored credential, so only the organization read before the save does.
    error = failed_settings_save({"status": "error", "message": "secret mapquest_api_key was rejected"}, {"mapquest_api_key": "new key"})

    assert error.error == _WITHHELD_ANSWER
    assert_no_credentials(error, "new key")


@pytest.mark.parametrize(
    ("credential", "echo"),
    [
        # SEED trims every credential but the password before using it.
        pytest.param("  new key  ", "new key", id="trimmed"),
        pytest.param('new\\key"', repr('new\\key"'), id="repr"),
        pytest.param('new\\key"', json.dumps('new\\key"'), id="json"),
    ],
)
def test_a_failed_settings_save_leaves_out_a_message_with_a_new_credential(credential: str, echo: str) -> None:
    error = failed_settings_save({"status": "error", "message": f"mapquest_api_key: {echo} is not valid"}, {"mapquest_api_key": credential})

    assert error.error == _WITHHELD_ANSWER
    assert_no_credentials(error, credential, echo)


def test_a_failed_settings_save_keeps_seeds_message_without_credentials() -> None:
    error = failed_settings_save({"status": "error", "message": "ubid_threshold must be a float between 0 and 1"})

    assert error.error == "ubid_threshold must be a float between 0 and 1"
    assert_no_credentials(error)


def test_a_failed_settings_save_without_an_answer_keeps_pyseeds_message() -> None:
    url = "https://example.org/api/v3/organizations/1/save_settings/"
    get_url = "https://example.org/api/v3/organizations/1/"
    get_response = json_response("GET", get_url, {"status": "success", "organization": organization()})
    failed = requests.Response()
    failed.status_code = 502
    failed.headers["Content-Type"] = "text/html"
    failed._content = b""
    failed.request = requests.Request("PUT", url).prepare()
    with (
        mock.patch("pyseed.apibase.requests.get", return_value=get_response),
        mock.patch("pyseed.apibase.requests.put", return_value=failed),
        pytest.raises(SEEDError) as raised,
    ):
        wire_client().update_organization_settings({"display_decimal_places": 3})

    assert raised.value.error == "SEED returned status code: 502"
    assert_no_credentials(raised.value)


SAVE_SETTINGS_URL = "https://example.org/api/v3/organizations/1/save_settings/"
LEFT_OUT = "The details are left out because they could include the organization's credentials"


def organization_response() -> requests.Response:
    return json_response("GET", "https://example.org/api/v3/organizations/1/", {"status": "success", "organization": organization()})


def cut_off(response: requests.Response) -> requests.Response:
    """Return ``response`` without its last byte, so it is not valid JSON but still holds the credentials."""
    response._content = response.content[:-1]
    with pytest.raises(requests.JSONDecodeError) as raised:
        response.json()
    # requests keeps the text it could not parse on its exception.
    assert "secret mapquest_api_key" in raised.value.doc
    return response


def failed_settings_update(get: list[Any], put: Any, changes: dict[str, Any] | None = None) -> tuple[SEEDError, mock.MagicMock]:
    """Return the error update_organization_settings raises, and the mocked PUT, for these GET and PUT side effects."""
    with (
        mock.patch("pyseed.apibase.requests.get", side_effect=get),
        mock.patch("pyseed.apibase.requests.put", side_effect=put) as put_mock,
        pytest.raises(SEEDError) as raised,
    ):
        wire_client().update_organization_settings(changes or {"display_decimal_places": 3})
    assert raised.value.__cause__ is None
    assert raised.value.__context__ is None
    return raised.value, put_mock


def assert_without_an_answer(error: SEEDError, verb: str) -> None:
    """Check an error py-seed wrote itself because SEED did not answer or its answer could not be read."""
    assert error.status_code is None
    assert error.caller == "SeedClient.update_organization_settings"
    assert error.verb == verb
    assert error.url is None


def test_a_settings_save_that_fails_to_connect_leaves_out_the_request() -> None:
    raised: list[requests.ConnectionError] = []

    def refuse(url: str, **kwargs: Any) -> requests.Response:
        # Like requests' HTTPAdapter, keep the prepared request, body included, on the exception.
        exc = requests.ConnectionError("Connection aborted.", request=requests.Request("PUT", url, json=kwargs["json"]).prepare())
        raised.append(exc)
        raise exc

    error, _ = failed_settings_update([organization_response()], refuse)

    # The exception requests raised held every credential in the request it sent.
    request = raised[0].request
    assert isinstance(request, requests.PreparedRequest)
    assert isinstance(request.body, bytes)
    assert all(f"secret {key}" in request.body.decode() for key in ORGANIZATION_SECRET_SETTINGS)
    assert error.error == (f"Could not tell whether SEED saved the organization's settings (ConnectionError). {LEFT_OUT}")
    assert_without_an_answer(error, "PUT")
    assert_no_credentials(error)


def test_a_settings_save_whose_answer_is_not_json_leaves_out_the_answer() -> None:
    # An answer that echoes the organization, cut off.
    answer = cut_off(json_response("PUT", SAVE_SETTINGS_URL, {"status": "success", "organization": organization()}))

    error, put = failed_settings_update([organization_response()], [answer])

    put.assert_called_once()
    assert error.error == (f"Could not tell whether SEED saved the organization's settings (JSONDecodeError). {LEFT_OUT}")
    assert_without_an_answer(error, "PUT")
    assert_no_credentials(error)


@pytest.mark.parametrize(
    ("failure", "name"),
    [
        pytest.param(lambda: requests.ConnectionError("Connection aborted."), "ConnectionError", id="connection"),
        pytest.param(lambda: cut_off(organization_response()), "JSONDecodeError", id="not json"),
    ],
)
def test_a_settings_update_that_cannot_read_the_organization_saves_nothing(failure: Any, name: str) -> None:
    error, put = failed_settings_update([failure()], None)

    put.assert_not_called()
    assert error.error == f"Could not read the organization's settings, so none were saved ({name}). {LEFT_OUT}"
    assert_without_an_answer(error, "GET")
    assert_no_credentials(error)


@pytest.mark.parametrize(
    ("failure", "name"),
    [
        pytest.param(lambda: requests.ConnectionError("Connection aborted."), "ConnectionError", id="connection"),
        pytest.param(lambda: cut_off(organization_response()), "JSONDecodeError", id="not json"),
    ],
)
def test_a_settings_update_that_cannot_read_the_settings_back_says_they_were_saved(failure: Any, name: str) -> None:
    # Replacing a credential puts the stored one in ``before``, which must not stay in the frame.
    error, put = failed_settings_update(
        [organization_response(), failure()],
        [json_response("PUT", SAVE_SETTINGS_URL, {"status": "success"})],
        {"mapquest_api_key": "new key"},
    )

    put.assert_called_once()
    assert error.error == f"SEED saved the organization's settings, but they could not be read back ({name}). {LEFT_OUT}"
    assert_without_an_answer(error, "GET")
    assert_no_credentials(error)


READ_FAILED = "Could not read the organization's settings, so none were saved"
READ_BACK_FAILED = "SEED saved the organization's settings, but they could not be read back"


def read_failure(phase: str, failure: Any, changes: dict[str, Any] | None = None) -> tuple[SEEDError, mock.MagicMock]:
    """Return the error, and the mocked PUT, when the read in ``phase`` gets ``failure``."""
    if phase == "read":
        return failed_settings_update([failure], None, changes)
    return failed_settings_update([organization_response(), failure], [json_response("PUT", SAVE_SETTINGS_URL, SAVED)], changes)


@pytest.mark.parametrize("phase", ["read", "read back"])
@pytest.mark.parametrize(
    "answer",
    [
        pytest.param({"status": "error", "message": "Permission denied"}, id="message"),
        pytest.param({"status": "error", "message": "secret mapquest_api_key is not allowed"}, id="message with a credential"),
        # Without a message, py-seed puts the whole response into the error.
        pytest.param({"status": "error", "organization": organization()}, id="whole response"),
    ],
)
def test_a_settings_read_that_seed_refuses_keeps_only_the_status(phase: str, answer: dict[str, Any]) -> None:
    refused = json_response("GET", "https://example.org/api/v3/organizations/1/", answer)
    refused.status_code = 403
    # Replacing a credential puts the stored one in ``before``, which must not stay in the frame.
    error, put = read_failure(phase, refused, {"mapquest_api_key": "new key"})

    assert put.call_count == (0 if phase == "read" else 1)
    outcome = READ_FAILED if phase == "read" else READ_BACK_FAILED
    assert error.error == f"{outcome}. {_WITHHELD_ANSWER}"
    assert error.status_code == 403
    assert error.verb == "GET"
    assert_no_credentials(error)


ORGANIZATION_URL = "https://example.org/api/v3/organizations/1/"


@pytest.mark.parametrize("phase", ["read", "read back"])
@pytest.mark.parametrize(
    "answer",
    [
        # Without an organization, py-seed returns the whole answer.
        pytest.param({"status": "success"}, id="no organization"),
        pytest.param({"status": "success", "organization": organization(id=2)}, id="another organization"),
        pytest.param({"status": "success", "organization": [organization()]}, id="a list"),
    ],
)
def test_a_settings_read_that_is_not_the_organization_is_not_used(phase: str, answer: dict[str, Any]) -> None:
    error, put = read_failure(phase, json_response("GET", ORGANIZATION_URL, answer), {"mapquest_api_key": "new key"})

    assert put.call_count == (0 if phase == "read" else 1)
    outcome = READ_FAILED if phase == "read" else READ_BACK_FAILED
    assert error.error == f"{outcome} (SEED's answer was not the organization). {LEFT_OUT}"
    assert_without_an_answer(error, "GET")
    assert_no_credentials(error)


def test_a_write_only_change_is_not_reported_as_saved_when_the_read_back_is_not_the_organization() -> None:
    # Write-only settings are not compared after the save, so only the read-back check notices.
    error, put = read_failure("read back", json_response("GET", ORGANIZATION_URL, {"status": "success"}), {"query_threshold": 10})

    put.assert_called_once()
    assert error.error == f"{READ_BACK_FAILED} (SEED's answer was not the organization). {LEFT_OUT}"


@pytest.mark.parametrize("phase", ["read", "read back"])
@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        pytest.param(
            {"default_reports_x_axis_options": [{"column_name": "gross_floor_area"}]},
            "SEED's default_reports_x_axis_options are not column IDs or columns with an id",
            id="axis option without an id",
        ),
        pytest.param(
            {"default_reports_y_axis_options": "40"},
            "SEED's default_reports_y_axis_options are not column IDs or columns with an id",
            id="axis options not a list",
        ),
        pytest.param(
            {"display_meter_water_units": ["Gallons (US)"]},
            "SEED's display_meter_water_units is not a dict of meter type to unit",
            id="meter units not a dict",
        ),
    ],
)
def test_a_settings_read_with_settings_seed_does_not_send_is_not_used(phase: str, overrides: dict[str, Any], reason: str) -> None:
    answer = json_response("GET", ORGANIZATION_URL, {"status": "success", "organization": organization(**overrides)})

    # Replacing a credential puts the stored one in ``before``, which must not stay in the frame.
    error, put = read_failure(phase, answer, {"mapquest_api_key": "new key"})

    assert put.call_count == (0 if phase == "read" else 1)
    outcome = READ_FAILED if phase == "read" else READ_BACK_FAILED
    assert error.error == f"{outcome} ({reason}). {LEFT_OUT}"
    assert_without_an_answer(error, "GET")
    assert_no_credentials(error)


def no_content_response(content_type: str | None) -> requests.Response:
    """An empty HTTP 204 answer to the save, which SEED never sends."""
    response = requests.Response()
    response.status_code = 204
    if content_type:
        response.headers["Content-Type"] = content_type
    response._content = b""
    response.request = requests.Request("PUT", SAVE_SETTINGS_URL).prepare()
    return response


def empty_200_response(content_type: str | None) -> requests.Response:
    """An empty HTTP 200 answer to the save, such as a proxy might send."""
    response = no_content_response(content_type)
    response.status_code = 200
    return response


def html_response(method: str, url: str) -> requests.Response:
    """A 200 answer that is not JSON, such as a proxy's sign-in page."""
    response = requests.Response()
    response.status_code = 200
    response.headers["Content-Type"] = "text/html"
    response._content = b"<html><body>Sign in</body></html>"
    response.request = requests.Request(method, url).prepare()
    return response


@pytest.mark.parametrize("phase", ["read", "read back"])
def test_a_settings_read_answered_with_a_page_is_not_taken_for_the_organization(phase: str) -> None:
    error, put = read_failure(phase, html_response("GET", "https://example.org/api/v3/organizations/1/"))

    assert put.call_count == (0 if phase == "read" else 1)
    outcome = READ_FAILED if phase == "read" else READ_BACK_FAILED
    assert error.error == f"{outcome} (SEED's answer was not the organization). {LEFT_OUT}"
    assert "Sign in" not in str(error)
    assert_without_an_answer(error, "GET")
    assert_no_credentials(error)


@pytest.mark.parametrize(
    "changes",
    [
        pytest.param({"display_decimal_places": 3}, id="readable setting"),
        # Write-only settings are not read back, so nothing else would notice.
        pytest.param({"query_threshold": 10}, id="write-only setting"),
    ],
)
@pytest.mark.parametrize(
    "answer",
    [
        pytest.param(lambda: html_response("PUT", SAVE_SETTINGS_URL), id="page"),
        pytest.param(lambda: json_response("PUT", SAVE_SETTINGS_URL, {"detail": "accepted"}), id="json without success"),
        # py-seed makes up {"status": "success"} for a 204 that says it is JSON.
        pytest.param(lambda: no_content_response("application/json"), id="no content, json"),
        pytest.param(lambda: no_content_response(None), id="no content"),
        # py-seed's response check turns these 200s into errors, which SEED never sends.
        pytest.param(lambda: empty_200_response(None), id="empty 200"),
        pytest.param(lambda: empty_200_response("text/html"), id="empty 200, html"),
        pytest.param(lambda: json_response("PUT", SAVE_SETTINGS_URL, "ok"), id="json text"),
        pytest.param(lambda: json_response("PUT", SAVE_SETTINGS_URL, None), id="json null"),
    ],
)
def test_a_settings_save_that_seed_does_not_confirm_is_not_reported_as_saved(answer: Any, changes: dict[str, Any]) -> None:
    error, put = failed_settings_update([organization_response()], [answer()], changes)

    put.assert_called_once()
    assert (
        error.error == f"Could not tell whether SEED saved the organization's settings (SEED's answer did not confirm the save). {LEFT_OUT}"
    )
    assert "Sign in" not in str(error)
    assert_without_an_answer(error, "PUT")
    assert_no_credentials(error)


@pytest.mark.parametrize(
    ("options", "sent"),
    [
        (["40", "42"], [40, 42]),
        ([40, 40], [40, 40]),
        ([{"id": 40}, "42"], [40, 42]),
    ],
)
def test_update_organization_settings_normalizes_axis_option_ids(
    seed_client: MockedSeedClient, options: list[Any], sent: list[int]
) -> None:
    seed_client.client.org_id = 1
    seed_client.client.put.return_value = SAVED
    after_options = [{"id": column_id} for column_id in sorted(set(sent))]
    seed_client.client.get.side_effect = [organization(), organization(default_reports_x_axis_options=after_options)]

    result = seed_client.update_organization_settings({"default_reports_x_axis_options": options})

    assert seed_client.client.put.call_args.kwargs["json"]["organization"]["default_reports_x_axis_options"] == sent
    assert result["ignored"] == []


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ([{"column_name": "site_eui"}], "must be column IDs or columns with an id, not {'column_name': 'site_eui'}"),
        (["site_eui"], "must be column IDs or columns with an id, not 'site_eui'"),
        ([True], "must be column IDs or columns with an id, not True"),
        ([4.5], "must be column IDs or columns with an id, not 4.5"),
        # A string used to be read one character at a time, so "40" became [4, 0].
        ("40", "must be a list of column IDs or columns, not str"),
        (40, "must be a list of column IDs or columns, not int"),
    ],
)
def test_update_organization_settings_rejects_bad_axis_options_before_reading(
    seed_client: MockedSeedClient, options: Any, message: str
) -> None:
    with pytest.raises(ValueError, match=re.escape(f"Report axis options {message}")):
        seed_client.update_organization_settings({"default_reports_y_axis_options": options})

    seed_client.client.get.assert_not_called()


@pytest.mark.parametrize(
    ("key", "sent", "stored"),
    [
        ("new_user_email_content", "", "Welcome to SEED. {{sign_up_link}}"),
        ("new_user_email_from", "", "info@seed-platform.org"),
        ("new_user_email_signature", None, "The SEED Team"),
        ("mapquest_api_key", None, ""),
        ("better_analysis_api_key", "  new-key  ", "new-key"),
    ],
)
def test_update_organization_settings_expects_the_values_seed_substitutes(
    seed_client: MockedSeedClient, key: str, sent: Any, stored: str
) -> None:
    seed_client.client.org_id = 1
    seed_client.client.put.return_value = SAVED
    seed_client.client.get.side_effect = [organization(), organization(**{key: stored})]

    result = seed_client.update_organization_settings({key: sent})

    assert result["ignored"] == []


@pytest.mark.parametrize("switch_on", ["read", "save"])
def test_a_settings_update_keeps_the_organization_it_began_with(switch_on: str) -> None:
    seed_client = wire_client()

    def switch() -> None:
        # Another thread sharing the client moves it to another organization, as
        # get_org_by_name(..., set_org_id=True) does.
        seed_client.client.org_id = 2

    def read(_url: str, **_kwargs: Any) -> requests.Response:
        if switch_on == "read":
            switch()
        return organization_response()

    def save(url: str, **_kwargs: Any) -> requests.Response:
        if switch_on == "save":
            switch()
        return json_response("PUT", url, SAVED)

    with (
        mock.patch("pyseed.apibase.requests.get", side_effect=read) as get,
        mock.patch("pyseed.apibase.requests.put", side_effect=save) as put,
    ):
        result = seed_client.update_organization_settings({"display_decimal_places": 3})

    assert put.call_args.args == (SAVE_SETTINGS_URL,)
    assert put.call_args.kwargs["params"]["organization_id"] == 1
    assert [call.args for call in get.call_args_list] == [(ORGANIZATION_URL,), (ORGANIZATION_URL,)]
    assert [call.kwargs["params"]["organization_id"] for call in get.call_args_list] == [1, 1]
    # The read-back was organization 1's answer, and the shared client is left as the other thread set it.
    assert result["after"] == {"display_decimal_places": "current display_decimal_places"}
    assert seed_client.client.org_id == 2
    assert "_get_result" not in vars(seed_client.client)
