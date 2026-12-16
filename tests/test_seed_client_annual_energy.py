"""
SEED Platform (TM), Copyright (c) Alliance for Energy Innovation, LLC, and other contributors.
See also https://github.com/seed-platform/py-seed/main/LICENSE
"""

from unittest import mock

import pytest

from pyseed.seed_client import SeedClient


def _make_client() -> SeedClient:
    # Bypass SeedClient.__init__ (which requires real connection config) since
    # get_annual_energy_from_meter_data only depends on get_meters, get_meter_data, and (for
    # country-dependent units) get_organization.
    return SeedClient.__new__(SeedClient)


def test_get_annual_energy_from_meter_data_uses_year_interval_and_forwards_exclusions() -> None:
    client = _make_client()
    meters = [{"alias": "Electric - Grid", "type": "Electric - Grid"}]
    usage = {"readings": [{"year": 2022, "Electric - Grid": 1000}]}

    client.get_meters = mock.MagicMock(return_value=meters)
    client.get_meter_data = mock.MagicMock(return_value=usage)

    with mock.patch("pyseed.seed_client.annual_energy_from_meter_data") as mock_normalize:
        mock_normalize.return_value = {"year": 2022, "energy_kbtu": {"total": 3412.0}}

        result = client.get_annual_energy_from_meter_data(123, year=2022, excluded_meter_ids=[5, 6])

    client.get_meters.assert_called_once_with(123)
    client.get_meter_data.assert_called_once_with(123, interval="Year", excluded_meter_ids=[5, 6])
    mock_normalize.assert_called_once_with({"meters": meters, "usage": usage}, year=2022, country=None)
    assert result == {"year": 2022, "energy_kbtu": {"total": 3412.0}}


def test_get_annual_energy_from_meter_data_defaults_excluded_meter_ids_and_year() -> None:
    client = _make_client()
    client.get_meters = mock.MagicMock(return_value=[])
    client.get_meter_data = mock.MagicMock(return_value={"readings": []})

    with mock.patch("pyseed.seed_client.annual_energy_from_meter_data") as mock_normalize:
        mock_normalize.return_value = {"year": 2021, "energy_kbtu": {"total": 0.0}}

        result = client.get_annual_energy_from_meter_data(123)

    client.get_meter_data.assert_called_once_with(123, interval="Year", excluded_meter_ids=[])
    mock_normalize.assert_called_once_with({"meters": [], "usage": {"readings": []}}, year=None, country=None)
    assert result == {"year": 2021, "energy_kbtu": {"total": 0.0}}


GAS_FIELD = "Natural Gas - Portfolio Manager - 7"


def _client_with_gas_in(unit: str, organization: object = None) -> tuple[SeedClient, mock.MagicMock]:
    """A client whose property has one gas meter, with 2022's usage of 10 in ``unit``, and its get_organization."""
    client = _make_client()
    client.get_meters = mock.MagicMock(
        return_value=[{"type": "Natural Gas", "source": "Portfolio Manager", "source_id": "7", "alias": "Boiler gas"}]
    )
    client.get_meter_data = mock.MagicMock(
        return_value={
            "readings": [{"year": 2022, GAS_FIELD: 10}],
            "column_defs": [{"field": "year"}, {"field": GAS_FIELD, "displayName": f"{GAS_FIELD} ({unit})"}],
        }
    )
    get_organization = mock.MagicMock(return_value=organization)
    client.get_organization = get_organization
    return client, get_organization


@pytest.mark.parametrize(("assumption", "kbtu"), [(1, 10260.0), (2, 10310.0), (None, 10260.0)])
def test_the_organizations_country_is_read_when_a_units_factor_depends_on_it(assumption: object, kbtu: float) -> None:
    # SEED's kcf factor is 1026 kBtu in the US and 1031 in Canada.
    client, get_organization = _client_with_gas_in("kcf (thousand cubic feet)", {"id": 1, "thermal_conversion_assumption": assumption})

    result = client.get_annual_energy_from_meter_data(123)

    get_organization.assert_called_once_with(brief=False)
    assert result["energy_kbtu"]["natural_gas"] == pytest.approx(kbtu)
    assert not any("country" in warning for warning in result["warnings"])


def test_the_organization_is_not_read_when_no_units_factor_depends_on_the_country() -> None:
    client, get_organization = _client_with_gas_in("therms")

    result = client.get_annual_energy_from_meter_data(123)

    get_organization.assert_not_called()
    assert result["energy_kbtu"]["natural_gas"] == pytest.approx(1000.0)


def test_a_given_country_is_used_without_reading_the_organization() -> None:
    client, get_organization = _client_with_gas_in("kcf (thousand cubic feet)")

    result = client.get_annual_energy_from_meter_data(123, country="CAN")

    get_organization.assert_not_called()
    assert result["energy_kbtu"]["natural_gas"] == pytest.approx(10310.0)


def test_an_organization_with_an_unknown_thermal_conversion_assumption_is_refused() -> None:
    client, _ = _client_with_gas_in("kcf (thousand cubic feet)", {"id": 1, "thermal_conversion_assumption": 3})

    with pytest.raises(ValueError, match=r"must be 1 \(US\) or 2 \(Canada\)") as raised:
        client.get_annual_energy_from_meter_data(123)

    # The full organization holds decrypted credentials: no frame of the error keeps it.
    traceback = raised.value.__traceback__
    while traceback is not None:
        assert not any(isinstance(value, dict) and "id" in value for value in traceback.tb_frame.f_locals.values())
        traceback = traceback.tb_next


def test_the_organization_is_not_read_for_a_country_dependent_unit_of_another_fuel() -> None:
    # Propane in US gallons is 92.0 kBtu in the US and 90.81 in Canada, but only electricity and
    # natural gas are counted.
    client, get_organization = _client_with_gas_in("therms")
    propane = "Propane - Portfolio Manager - 3"
    client.get_meter_data = mock.MagicMock(
        return_value={
            "readings": [{"year": 2022, GAS_FIELD: 10, propane: 4}],
            "column_defs": [
                {"field": GAS_FIELD, "displayName": f"{GAS_FIELD} (therms)"},
                {"field": propane, "displayName": f"{propane} (Gallons (US))"},
            ],
        }
    )

    result = client.get_annual_energy_from_meter_data(123)

    get_organization.assert_not_called()
    assert result["energy_kbtu"]["natural_gas"] == pytest.approx(1000.0)
