"""Tests for the organization setup methods: cycles, columns, organization settings,
column list profiles, and the accountability hierarchy."""

import json
import logging
from datetime import date
from typing import Any
from unittest import mock

import pytest
import requests

from pyseed.exceptions import SEEDError
from pyseed.seed_client import (
    ORGANIZATION_SECRET_SETTINGS,
    ORGANIZATION_SETTINGS,
    SeedClient,
)
from pyseed.seed_client_base import SEEDReadWriteClient
from tests.mocks import MockedSeedClient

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
    # SEED keeps the old unit when the new one is not one of its choices.
    seed_client.client.get.side_effect = [organization(), organization()]

    result = seed_client.update_organization_settings({"display_units_eui": "kBtu/sf/yr"})

    assert result["ignored"] == ["display_units_eui"]
    assert result["after"] == {"display_units_eui": "current display_units_eui"}


def test_update_organization_settings_sends_write_only_settings_without_reading_them_back(seed_client: MockedSeedClient) -> None:
    seed_client.client.org_id = 1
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

    with pytest.raises(SEEDError, match=r"saving would reset them: \['require_2fa'\]"):
        seed_client.update_organization_settings({"geocoding_enabled": False})

    seed_client.client.put.assert_not_called()


def test_update_organization_settings_sends_axis_options_as_column_ids(seed_client: MockedSeedClient) -> None:
    seed_client.client.org_id = 1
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
    after_options = [{"id": column_id} for column_id in sorted(set(sent))]
    seed_client.client.get.side_effect = [organization(), organization(default_reports_x_axis_options=after_options)]

    result = seed_client.update_organization_settings({"default_reports_x_axis_options": options})

    assert seed_client.client.put.call_args.kwargs["json"]["organization"]["default_reports_x_axis_options"] == sent
    assert result["ignored"] == []


@pytest.mark.parametrize("options", [[{"column_name": "site_eui"}], ["site_eui"], [True], [4.5]])
def test_update_organization_settings_rejects_bad_axis_options_before_reading(seed_client: MockedSeedClient, options: list[Any]) -> None:
    with pytest.raises(ValueError, match="Report axis options must be column IDs"):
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
    seed_client.client.get.side_effect = [organization(), organization(**{key: stored})]

    result = seed_client.update_organization_settings({key: sent})

    assert result["ignored"] == []
