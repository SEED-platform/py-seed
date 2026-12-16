import pytest

from pyseed.meter_unit_factors import FAHRENHEIT_FACTORS, KBTU_FACTORS, KGAL_FACTORS
from pyseed.meter_utils import (
    annual_energy_from_meter_data,
    meter_conversion_factor,
    meter_country,
    meter_unit_factors,
    meter_unit_kind,
    meter_usage_needs_country,
)


def test_annual_energy_from_meter_data_converts_fuels_and_selects_year() -> None:
    result = annual_energy_from_meter_data(
        {
            "meters": [
                {"alias": "Electric - Grid", "type": "Electric - Grid"},
                {"alias": "Natural Gas", "type": "Natural Gas"},
            ],
            "usage": {
                "readings": [
                    {"year": 2020, "Electric - Grid": 1000, "Natural Gas": 3412},
                    {"year": 2021, "Electric - Grid": 1200, "Natural Gas": 3412},
                ]
            },
        },
        year=2020,
    )

    assert result["year"] == 2020
    assert result["energy_kbtu"]["electricity"] == pytest.approx(3412)
    assert result["energy_kbtu"]["natural_gas"] == pytest.approx(3412)
    assert result["energy_kbtu"]["total"] == pytest.approx(6824)


def test_annual_energy_from_meter_data_uses_latest_year_when_omitted() -> None:
    result = annual_energy_from_meter_data(
        {
            "meters": [{"alias": "Electric", "type": "Electric - Grid"}],
            "readings": [{"year": 2020, "Electric": 1}, {"year": 2021, "Electric": 2}],
        }
    )

    assert result["year"] == 2021
    assert "No meter year was supplied; the latest available year was selected." in result["warnings"]
    # "Electric" is itself a SEED meter type.
    assert result["energy_kbtu"]["electricity"] == pytest.approx(2 * 3.412)


ELECTRIC_FIELD = "Electric - Grid - Portfolio Manager - 1"
GAS_FIELD = "Natural Gas - Portfolio Manager - 2"
METERS = [
    {"type": "Electric - Grid", "source": "Portfolio Manager", "source_id": "1", "alias": "Main electric"},
    {"type": "Natural Gas", "source": "Portfolio Manager", "source_id": "2", "alias": "Boiler gas"},
]


def seed_year_usage(readings: list[dict], units: dict[str, str]) -> dict:
    """A SEED ``interval="Year"`` meter usage answer, with ``units`` as ``{field: display unit}``."""
    column_defs = [{"field": "year", "_filter_type": "datetime"}]
    column_defs += [{"field": field, "displayName": f"{field} ({unit})", "_filter_type": "reading"} for field, unit in units.items()]
    return {"readings": readings, "column_defs": column_defs}


@pytest.mark.parametrize(
    ("electric_unit", "electric", "gas_unit", "gas", "kbtu"),
    [
        # SEED's own defaults: its kWh factor is 3.41.
        ("kWh (thousand Watt-hours)", 1000, "kBtu (thousand Btu)", 5000, 3410 + 5000),
        ("MWh (million Watt-hours)", 1, "therms", 50, 3412 + 5000),
        # An organization showing gas in MBtu: its yearly total of 5 is 5,000 kBtu, not 5.
        ("kBtu (thousand Btu)", 3412, "MBtu/MMBtu (million Btu)", 5, 3412 + 5000),
        ("GJ", 1, "GJ", 1, 947.82 * 2),
    ],
)
def test_annual_energy_converts_seeds_display_units_back_to_kbtu(
    electric_unit: str, electric: float, gas_unit: str, gas: float, kbtu: float
) -> None:
    usage = seed_year_usage(
        [{"year": 2022, ELECTRIC_FIELD: electric, GAS_FIELD: gas}], {ELECTRIC_FIELD: electric_unit, GAS_FIELD: gas_unit}
    )

    result = annual_energy_from_meter_data({"meters": METERS, "usage": usage}, country="US")

    assert result["energy_kbtu"]["total"] == pytest.approx(kbtu)
    assert result["warnings"] == []
    assert [(used["field"], used["unit"]) for used in result["meters_used"]] == [
        (ELECTRIC_FIELD, electric_unit),
        (GAS_FIELD, gas_unit),
    ]


def test_annual_energy_matches_usage_to_meters_by_seeds_field_name_not_their_alias() -> None:
    # SEED names usage fields "{type} - {source} - {source_id}", whatever a meter's alias is.
    usage = seed_year_usage(
        [{"year": 2022, ELECTRIC_FIELD: 1, GAS_FIELD: 2}], {ELECTRIC_FIELD: "MWh (million Watt-hours)", GAS_FIELD: "therms"}
    )

    with_meters = annual_energy_from_meter_data({"meters": METERS, "usage": usage})
    without_meters = annual_energy_from_meter_data({"meters": [], "usage": usage})

    for result in (with_meters, without_meters):
        assert result["energy_kbtu"] == {"electricity": 3412.0, "natural_gas": 200.0, "total": 3612.0}
        assert [used["meter_type"] for used in result["meters_used"]] == ["Electric - Grid", "Natural Gas"]


@pytest.mark.parametrize("reverse", [False, True], ids=["listed", "reversed"])
@pytest.mark.parametrize(
    ("electric_alias", "gas_alias"),
    [(GAS_FIELD, "Boiler gas"), ("Main electric", ELECTRIC_FIELD), (GAS_FIELD, ELECTRIC_FIELD), ("Natural Gas", "Electric - Grid")],
)
def test_annual_energy_ignores_an_alias_that_reads_like_another_meters_field(electric_alias: str, gas_alias: str, reverse: bool) -> None:
    meters = [{**METERS[0], "alias": electric_alias}, {**METERS[1], "alias": gas_alias}]
    if reverse:
        meters.reverse()
    usage = seed_year_usage(
        [{"year": 2022, ELECTRIC_FIELD: 100, GAS_FIELD: 1000}],
        {ELECTRIC_FIELD: "kBtu (thousand Btu)", GAS_FIELD: "kBtu (thousand Btu)"},
    )

    result = annual_energy_from_meter_data({"meters": meters, "usage": usage})

    assert result["energy_kbtu"] == {"electricity": 100.0, "natural_gas": 1000.0, "total": 1100.0}
    assert [used["meter_type"] for used in result["meters_used"]] == ["Electric - Grid", "Natural Gas"]


def test_annual_energy_ignores_an_alias_that_reads_like_the_field_of_a_meter_not_listed() -> None:
    meters = [{**METERS[0], "alias": GAS_FIELD}]
    usage = seed_year_usage([{"year": 2022, GAS_FIELD: 1000}], {GAS_FIELD: "kBtu (thousand Btu)"})

    result = annual_energy_from_meter_data({"meters": meters, "usage": usage})

    assert result["energy_kbtu"] == {"electricity": 0.0, "natural_gas": 1000.0, "total": 1000.0}


def test_an_alias_does_not_hide_that_a_gas_unit_needs_the_country() -> None:
    # kcf has a factor for natural gas, which differs by country, and none for electricity.
    meters = [{**METERS[0], "alias": GAS_FIELD}, METERS[1]]
    usage = seed_year_usage([{"year": 2022, GAS_FIELD: 1}], {GAS_FIELD: "kcf (thousand cubic feet)"})

    assert meter_usage_needs_country({"meters": meters, "usage": usage})


@pytest.mark.parametrize(("source", "source_id"), [(None, None), ("Manual Entry", None), ("Manual Entry", "")])
def test_annual_energy_matches_a_meter_without_a_source_or_source_id(source: str | None, source_id: str | None) -> None:
    # py-seed does not know this type, so without the meter list its usage would be read as plain "Electric".
    meter = {"type": "Electric - Storage", "source": source, "source_id": source_id, "alias": "Battery"}
    field = f"Electric - Storage - {source} - {source_id}"
    usage = seed_year_usage([{"year": 2022, field: 1}], {field: "kBtu (thousand Btu)"})

    warnings = annual_energy_from_meter_data({"meters": [meter], "usage": usage})["warnings"]

    assert any("no kBtu factor for Electric - Storage meters" in warning for warning in warnings)


@pytest.mark.parametrize(("country", "kbtu"), [("US", 1026.0), ("CAN", 1031.0)])
def test_annual_energy_uses_the_countrys_factors(country: str, kbtu: float) -> None:
    usage = seed_year_usage([{"year": 2022, GAS_FIELD: 1}], {GAS_FIELD: "kcf (thousand cubic feet)"})

    result = annual_energy_from_meter_data({"meters": METERS, "usage": usage}, country=country)

    assert result["energy_kbtu"]["natural_gas"] == pytest.approx(kbtu)
    assert not any("country" in warning for warning in result["warnings"])


def test_annual_energy_without_a_country_uses_us_factors_and_says_so_when_they_differ() -> None:
    differs = seed_year_usage([{"year": 2022, GAS_FIELD: 1}], {GAS_FIELD: "kcf (thousand cubic feet)"})
    same = seed_year_usage([{"year": 2022, GAS_FIELD: 1}], {GAS_FIELD: "therms"})

    differs_result = annual_energy_from_meter_data({"meters": METERS, "usage": differs})
    same_result = annual_energy_from_meter_data({"meters": METERS, "usage": same})

    assert differs_result["energy_kbtu"]["natural_gas"] == pytest.approx(1026.0)
    assert (
        "The organization's country was not given, so 'kcf (thousand cubic feet)' was converted with SEED's US "
        "factor; pass country to use its Canadian factors."
    ) in differs_result["warnings"]
    assert not any("country" in warning for warning in same_result["warnings"])
    assert meter_usage_needs_country({"meters": METERS, "usage": differs}) is True
    assert meter_usage_needs_country({"meters": METERS, "usage": same}) is False


def test_annual_energy_leaves_out_usage_it_cannot_convert_and_says_why() -> None:
    other_field = "Electricity - Manual Entry - 9"  # SEED's type is "Electric"
    water_field = "Potable Indoor - Manual Entry - 3"
    usage = seed_year_usage(
        [{"year": 2022, ELECTRIC_FIELD: 7, GAS_FIELD: 3, other_field: 4, water_field: 100}],
        {
            ELECTRIC_FIELD: "Wh (Watt-hours)",
            GAS_FIELD: "furlongs",
            other_field: "kBtu (thousand Btu)",
            water_field: "kGal (thousand gallons) (US)",
        },
    )

    result = annual_energy_from_meter_data({"meters": METERS, "usage": usage}, country="US")

    assert result["energy_kbtu"]["electricity"] == pytest.approx(7 * 0.00341)
    assert result["energy_kbtu"]["natural_gas"] == 0
    # Gas usage was in the answer but left out, so nothing says that none was found.
    assert result["warnings"] == [
        f"SEED gives {GAS_FIELD!r} in 'furlongs', which has no kBtu factor for Natural Gas meters, so it is left out.",
        f"Usage {other_field!r} matches no SEED meter type, so it is left out.",
    ]


def test_annual_energy_reports_each_counted_meter() -> None:
    usage = seed_year_usage(
        [{"year": 2022, ELECTRIC_FIELD: 1, GAS_FIELD: 50}], {ELECTRIC_FIELD: "MWh (million Watt-hours)", GAS_FIELD: "therms"}
    )

    result = annual_energy_from_meter_data({"meters": METERS, "usage": usage}, country="US")

    assert result["meters_used"] == [
        {
            "field": ELECTRIC_FIELD,
            "meter_type": "Electric - Grid",
            "unit": "MWh (million Watt-hours)",
            "kbtu_factor": 3412.0,
            "kbtu": 3412.0,
        },
        {"field": GAS_FIELD, "meter_type": "Natural Gas", "unit": "therms", "kbtu_factor": 100.0, "kbtu": 5000.0},
    ]


def test_annual_energy_counts_only_electric_types_as_electricity() -> None:
    # District Chilled Water - Electric is chilled water made with electricity, not electricity use.
    chilled = "District Chilled Water - Electric - Portfolio Manager - 5"
    usage = seed_year_usage(
        [{"year": 2022, ELECTRIC_FIELD: 1, chilled: 900}], {ELECTRIC_FIELD: "MWh (million Watt-hours)", chilled: "kBtu (thousand Btu)"}
    )

    result = annual_energy_from_meter_data({"meters": METERS, "usage": usage}, country="US")

    assert result["energy_kbtu"]["electricity"] == pytest.approx(3412.0)
    assert [used["field"] for used in result["meters_used"]] == [ELECTRIC_FIELD]


def test_only_electric_and_gas_units_can_need_the_country() -> None:
    propane = "Propane - Portfolio Manager - 3"
    usage = seed_year_usage([{"year": 2022, propane: 4}], {propane: "Gallons (US)"})

    assert KBTU_FACTORS["US"]["Propane"]["Gallons (US)"] != KBTU_FACTORS["CAN"]["Propane"]["Gallons (US)"]
    assert meter_usage_needs_country({"meters": [], "usage": usage}) is False


def test_annual_energy_leaves_out_a_field_its_column_defs_name_no_unit_for() -> None:
    usage = seed_year_usage([{"year": 2022, ELECTRIC_FIELD: 1, GAS_FIELD: 2}], {ELECTRIC_FIELD: "MWh (million Watt-hours)"})

    result = annual_energy_from_meter_data({"meters": METERS, "usage": usage}, country="US")

    assert result["energy_kbtu"]["natural_gas"] == 0
    assert f"SEED's answer names no unit for {GAS_FIELD!r}, so it is left out." in result["warnings"]


def test_annual_energy_without_column_defs_takes_seeds_default_display_units() -> None:
    result = annual_energy_from_meter_data({"meters": METERS, "usage": {"readings": [{"year": 2022, ELECTRIC_FIELD: 1000, GAS_FIELD: 5}]}})

    assert result["energy_kbtu"] == {"electricity": pytest.approx(3412.0), "natural_gas": 5.0, "total": pytest.approx(3417.0)}
    assert result["warnings"] == [
        "SEED's answer does not name its units, so electricity is taken to be in kWh and natural gas in kBtu, SEED's default display units."
    ]


def test_annual_energy_refuses_an_unknown_country() -> None:
    with pytest.raises(ValueError, match='country must be "US" or "CAN"'):
        annual_energy_from_meter_data({"readings": [{"year": 2022}]}, country="MX")


# --- unit conversion for writing readings -----------------------------------------------


@pytest.mark.parametrize(("assumption", "country"), [(1, "US"), (2, "CAN")])
def test_meter_country_maps_the_thermal_conversion_assumption(assumption: int, country: str) -> None:
    assert meter_country(assumption) == country


@pytest.mark.parametrize("assumption", [0, 3, True, None, "1"])
def test_meter_country_rejects_values_seed_does_not_define(assumption: object) -> None:
    with pytest.raises(ValueError, match=r"must be 1 \(US\) or 2 \(Canada\)"):
        meter_country(assumption)  # ty: ignore[invalid-argument-type]


@pytest.mark.parametrize(
    ("meter_type", "kind"),
    [
        ("Electric - Grid", "energy"),
        ("Natural Gas", "energy"),
        ("District Steam", "energy"),
        ("Potable Indoor", "water"),
        ("Potable: Mixed Indoor/Outdoor", "water"),
        ("Heating Degree Days", "temperature"),
    ],
)
def test_meter_unit_kind(meter_type: str, kind: str) -> None:
    assert meter_unit_kind(meter_type) == kind


@pytest.mark.parametrize("meter_type", ["Cost", "Custom Meter"])
def test_meter_unit_kind_refuses_types_seed_does_not_convert(meter_type: str) -> None:
    with pytest.raises(ValueError, match="no unit conversion factors"):
        meter_unit_kind(meter_type)


def test_meter_unit_kind_refuses_unknown_types_and_lists_the_known_ones() -> None:
    with pytest.raises(ValueError, match=r"Unknown SEED meter type 'Electricity'; expected one of \[.*'Electric - Grid'"):
        meter_unit_kind("Electricity")


@pytest.mark.parametrize(
    ("meter_type", "unit", "country", "factor"),
    [
        ("Electric - Grid", "kWh (thousand Watt-hours)", "US", 3.41),
        ("Electric", "kWh (thousand Watt-hours)", "CAN", 3.41),
        ("Natural Gas", "therms", "US", 100.0),
        ("Natural Gas", "kBtu (thousand Btu)", "US", 1.0),
        # SEED's own labels: "Mcf" is a million cubic feet, and its table has both values below.
        ("Natural Gas", "Mcf (million cubic feet)", "US", 1026000.0),
        # The Canadian table assigns cf and kcf twice; SEED's last assignment wins.
        ("Natural Gas", "cf (cubic feet)", "CAN", 1.03),
        ("Natural Gas", "kcf (thousand cubic feet)", "CAN", 1031.0),
        # SEED's Canadian propane MBtu factor is 100, not 1000 as in the US table.
        ("Propane", "MBtu/MMBtu (million Btu)", "CAN", 100.0),
        ("Propane", "MBtu/MMBtu (million Btu)", "US", 1000.0),
        # SEED's water table has US and UK million gallons this way round.
        ("Potable Indoor", "MGal (million gallons) (US)", "US", 1200.0),
        ("Potable Indoor", "MGal (million gallons) (UK)", "CAN", 1000.0),
        ("Potable: Mixed Indoor/Outdoor", "Gallons (US)", "US", 0.001),
        ("Average Temperature", "F (Fahrenheit)", "CAN", 1.0),
    ],
)
def test_meter_conversion_factor_matches_seed(meter_type: str, unit: str, country: str, factor: float) -> None:
    assert meter_conversion_factor(meter_type, unit, country=country) == factor


def test_meter_conversion_factor_lists_the_units_of_the_type() -> None:
    with pytest.raises(
        ValueError, match=r"SEED has no 'kWh' unit for 'Electric - Grid' meters; expected one of \[.*'kWh \(thousand Watt-hours\)'"
    ):
        meter_conversion_factor("Electric - Grid", "kWh", country="US")


def test_meter_conversion_factor_needs_a_known_country() -> None:
    with pytest.raises(ValueError, match='country must be "US" or "CAN"'):
        meter_conversion_factor("Electric - Grid", "kWh (thousand Watt-hours)", country="UK")
    with pytest.raises(TypeError):
        meter_conversion_factor("Electric - Grid", "kWh (thousand Watt-hours)", "US")  # ty: ignore[missing-argument, too-many-positional-arguments]


def test_meter_unit_factors_returns_a_copy() -> None:
    factors = meter_unit_factors("Natural Gas", country="US")
    factors["therms"] = 0.0

    assert meter_conversion_factor("Natural Gas", "therms", country="US") == 100.0


def test_factor_tables_have_no_default_entries_and_the_same_types_in_each_country() -> None:
    # "Default" is SEED's fallback for display units, not a meter type.
    for table in (KBTU_FACTORS["US"], KBTU_FACTORS["CAN"], KGAL_FACTORS, FAHRENHEIT_FACTORS):
        assert "Default" not in table
    assert set(KBTU_FACTORS["US"]) == set(KBTU_FACTORS["CAN"])
    assert len(KBTU_FACTORS["US"]) == 25
