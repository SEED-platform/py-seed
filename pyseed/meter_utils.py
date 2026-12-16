"""Utilities for SEED meter data: unit conversion for writing readings, and normalizing usage responses."""

from __future__ import annotations

import math
from typing import Any

from pyseed.meter_unit_factors import COUNTRY_BY_THERMAL_CONVERSION_ASSUMPTION, FAHRENHEIT_FACTORS, KBTU_FACTORS, KGAL_FACTORS

# py-seed's earlier kWh factor, kept for meter usage answers that do not name their units;
# SEED's own kWh factor is 3.41 (see pyseed.meter_unit_factors).
KBTU_PER_KWH = 3.412

# The unit SEED stores each kind of meter's readings in.
METER_STORAGE_UNITS = {"energy": "kBtu", "water": "kGal", "temperature": "F"}

# SEED meter types without conversion factors: their readings are not converted by SEED's importers.
METER_TYPES_WITHOUT_FACTORS = ("Cost", "Custom Meter")


def meter_country(thermal_conversion_assumption: int) -> str:
    """Return the factor table country ("US" or "CAN") for an organization's ``thermal_conversion_assumption``.

    Raises:
        ValueError: If the value is not one SEED defines (1 for US, 2 for Canada).
    """
    country = COUNTRY_BY_THERMAL_CONVERSION_ASSUMPTION.get(thermal_conversion_assumption)
    if isinstance(thermal_conversion_assumption, bool) or country is None:
        raise ValueError(f"thermal_conversion_assumption must be 1 (US) or 2 (Canada), not {thermal_conversion_assumption!r}")
    return country


def meter_unit_kind(meter_type: str) -> str:
    """Return the kind of a SEED meter type: "energy", "water", or "temperature".

    The kind decides the unit SEED stores readings in (see ``METER_STORAGE_UNITS``).

    Raises:
        ValueError: If SEED has no conversion factors for the type, such as ``"Cost"``, or does not know it.
    """
    if meter_type in KBTU_FACTORS["US"]:
        return "energy"
    if meter_type in KGAL_FACTORS:
        return "water"
    if meter_type in FAHRENHEIT_FACTORS:
        return "temperature"
    if meter_type in METER_TYPES_WITHOUT_FACTORS:
        raise ValueError(f"SEED has no unit conversion factors for {meter_type!r} meters")
    known = sorted([*KBTU_FACTORS["US"], *KGAL_FACTORS, *FAHRENHEIT_FACTORS])
    raise ValueError(f"Unknown SEED meter type {meter_type!r}; expected one of {known}")


def meter_unit_factors(meter_type: str, *, country: str) -> dict[str, float]:
    """Return SEED's conversion factors for a meter type: ``{source unit: factor}``.

    A reading in a source unit times its factor is the value SEED stores (kBtu, kGal, or
    degrees Fahrenheit, by the type's kind). A few of SEED's factors are wrong; see
    ``pyseed.meter_unit_factors``.

    Args:
        meter_type (str): SEED's display name for the meter type, such as ``"Electric - Grid"``.
        country (str): ``"US"`` or ``"CAN"``, from the organization's ``thermal_conversion_assumption``
            (see ``meter_country``). Only energy factors differ by country.

    Raises:
        ValueError: If the type has no factors or the country is not "US" or "CAN".
    """
    if country not in KBTU_FACTORS:
        raise ValueError(f'country must be "US" or "CAN", not {country!r}')
    kind = meter_unit_kind(meter_type)
    if kind == "energy":
        return dict(KBTU_FACTORS[country][meter_type])
    if kind == "water":
        return dict(KGAL_FACTORS[meter_type])
    return dict(FAHRENHEIT_FACTORS[meter_type])


def meter_conversion_factor(meter_type: str, unit: str, *, country: str) -> float:
    """Return the factor that converts usage in ``unit`` to the value SEED stores for ``meter_type``.

    SEED's readings API stores readings as sent, so a reading written through it must be
    ``usage * factor``, sent with ``source_unit=unit`` and ``conversion_factor=factor``, as SEED's
    own importers do. A few of SEED's factors are wrong (the water MGal units and Canadian
    propane MBtu/MMBtu; see ``pyseed.meter_unit_factors``); convert usage in those units to kGal
    or kBtu first to store correct values.

    Args:
        meter_type (str): SEED's display name for the meter type, such as ``"Natural Gas"``.
        unit (str): SEED's exact name for the source unit, such as ``"therms"``.
        country (str): ``"US"`` or ``"CAN"`` (see ``meter_country``).

    Raises:
        ValueError: If the type has no factors, the country is unknown, or SEED does not define
            ``unit`` for the type; the message lists the units it does define.
    """
    factors = meter_unit_factors(meter_type, country=country)
    if unit not in factors:
        raise ValueError(f"SEED has no {unit!r} unit for {meter_type!r} meters; expected one of {list(factors)}")
    return factors[unit]


def _number(value: Any, field: str) -> float:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{field} must be a finite number")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be a finite number") from exc
    if not math.isfinite(number):
        raise ValueError(f"{field} must be a finite number")
    return number


def _meter_types_by_field(meters: Any) -> dict[str, str]:
    """{usage field: meter type} for a meter list, by SEED's field name and by the type alone.

    Aliases are left out. SEED never names a usage field by one, and they are free text, so an
    alias that reads like another meter's field would count that meter's usage as the wrong fuel.
    """
    meter_types: dict[str, str] = {}
    for meter in meters if isinstance(meters, list) else []:
        if not isinstance(meter, dict) or not meter.get("type"):
            continue
        meter_type = str(meter["type"])
        meter_types[meter_type] = meter_type
        # SEED names a meter's usage field "{type} - {source} - {source_id}", with "None" for a missing part.
        meter_types[f"{meter_type} - {meter.get('source')} - {meter.get('source_id')}"] = meter_type
    return meter_types


# Every SEED meter type, longest first, so a usage field's type can be read from its name.
_METER_TYPES_LONGEST_FIRST = sorted(
    {*KBTU_FACTORS["US"], *KGAL_FACTORS, *FAHRENHEIT_FACTORS, *METER_TYPES_WITHOUT_FACTORS}, key=len, reverse=True
)


def _meter_type_of_field(field: str, meter_types: dict[str, str]) -> str | None:
    if field in meter_types:
        return meter_types[field]
    return next((meter_type for meter_type in _METER_TYPES_LONGEST_FIRST if f"{field} - ".startswith(f"{meter_type} - ")), None)


def _fuel(meter_type: str) -> str | None:
    """The fuel total a meter type counts toward, if any."""
    folded = meter_type.casefold()
    if folded.startswith("electric"):
        return "electricity"
    if "natural gas" in folded:
        return "natural_gas"
    return None


def _usage_units(usage: Any) -> dict[str, str]:
    """{usage field: unit} from SEED's column_defs, whose displayName is "{field} ({unit})"."""
    units: dict[str, str] = {}
    column_defs = usage.get("column_defs") if isinstance(usage, dict) else None
    for column in column_defs if isinstance(column_defs, list) else []:
        if not isinstance(column, dict):
            continue
        field, name = column.get("field"), column.get("displayName")
        if isinstance(field, str) and isinstance(name, str) and name.startswith(f"{field} (") and name.endswith(")"):
            units[field] = name[len(field) + 2 : -1]
    return units


def meter_usage_needs_country(meter_data: dict[str, Any]) -> bool:
    """Whether converting a SEED meter usage answer's electric and gas readings to kBtu depends on the country.

    That is, whether SEED's US and Canadian factors differ for a unit the answer gives
    electricity or natural gas in (see ``annual_energy_from_meter_data``).
    """
    meter_types = _meter_types_by_field(meter_data.get("meters"))
    for field, unit in _usage_units(meter_data.get("usage", meter_data)).items():
        meter_type = _meter_type_of_field(field, meter_types)
        if meter_type is None or _fuel(meter_type) is None:
            continue
        if KBTU_FACTORS["US"].get(meter_type, {}).get(unit) != KBTU_FACTORS["CAN"].get(meter_type, {}).get(unit):
            return True
    return False


def _selected_reading(usage: Any, year: int | None, warnings: list[str]) -> dict[str, Any]:
    """The answer's reading for ``year``, or its latest one, noting in ``warnings`` when it picked the latest."""
    readings = usage.get("readings") if isinstance(usage, dict) else None
    if not isinstance(readings, list) or not readings:
        raise ValueError("SEED meter response did not include annual readings")
    valid_readings = [row for row in readings if isinstance(row, dict)]
    if not valid_readings:
        raise ValueError("SEED meter response did not include valid annual readings")
    if year is None:
        if len(valid_readings) > 1:
            warnings.append("No meter year was supplied; the latest available year was selected.")
        return max(valid_readings, key=lambda row: _number(row.get("year"), "reading.year"))
    matches = [row for row in valid_readings if _number(row.get("year"), "reading.year") == year]
    if not matches:
        raise ValueError(f"No annual meter reading was available for year {year}")
    return matches[0]


def _reading_in_kbtu(
    field: str,
    raw_value: Any,
    meter_types: dict[str, str],
    units: dict[str, str],
    country: str | None,
    notes: dict[str, str],
    left_out_fuels: set[str],
) -> dict[str, Any] | None:
    """A usage field's yearly total in kBtu, with its fuel, meter type, unit, and factor, or None to leave it out.

    ``notes`` collects why a field was left out or how it was read, once per reason, and
    ``left_out_fuels`` the fuels of electric and gas fields that were left out.
    """
    meter_type = _meter_type_of_field(field, meter_types)
    if meter_type is None:
        notes.setdefault(f"unmatched:{field}", f"Usage {field!r} matches no SEED meter type, so it is left out.")
        return None
    fuel = _fuel(meter_type)
    if fuel is None:
        return None
    value = _number(raw_value, f"meter reading {field!r}")
    unit = units.get(field)
    if unit is None and units:
        notes.setdefault(f"no-unit:{field}", f"SEED's answer names no unit for {field!r}, so it is left out.")
        left_out_fuels.add(fuel)
        return None
    if unit is None:
        notes.setdefault(
            "assumed",
            "SEED's answer does not name its units, so electricity is taken to be in kWh and natural gas in "
            "kBtu, SEED's default display units.",
        )
        unit = "kWh (thousand Watt-hours)" if fuel == "electricity" else "kBtu (thousand Btu)"
        factor: float | None = KBTU_PER_KWH if fuel == "electricity" else 1.0
    else:
        factor = KBTU_FACTORS[country or "US"].get(meter_type, {}).get(unit)
    if factor is None:
        notes.setdefault(
            f"no-factor:{field}",
            f"SEED gives {field!r} in {unit!r}, which has no kBtu factor for {meter_type} meters, so it is left out.",
        )
        left_out_fuels.add(fuel)
        return None
    if country is None and field in units and KBTU_FACTORS["CAN"].get(meter_type, {}).get(unit) != factor:
        notes.setdefault(
            "country",
            f"The organization's country was not given, so {unit!r} was converted with SEED's US factor; "
            "pass country to use its Canadian factors.",
        )
    return {"field": field, "fuel": fuel, "meter_type": meter_type, "unit": unit, "kbtu_factor": factor, "kbtu": value * factor}


def annual_energy_from_meter_data(
    meter_data: dict[str, Any],
    year: int | None = None,
    *,
    country: str | None = None,
) -> dict[str, Any]:
    """Convert an annual SEED meter usage answer into electricity and natural gas totals in kBtu.

    ``meter_data`` is ``{"meters": <get_meters>, "usage": <get_meter_data(interval="Year")>}``.
    SEED gives each meter's yearly total in the organization's display unit for the meter's
    type, which its ``column_defs`` name (``displayName`` is ``"{field} ({unit})"``), having
    divided the kBtu it stores by its factor for that unit. Each total is multiplied back by
    the same factor (``pyseed.meter_unit_factors``), so the kBtu match what SEED stores.
    ``country`` ("US" or "CAN", see ``meter_country``) picks the factor table; without it,
    US factors are used, with a warning when a unit's Canadian factor differs. A usage field
    is matched to its meter type by SEED's field name, ``"{type} - {source} - {source_id}"``,
    or by the type alone, and never by a meter's alias, which SEED does not name fields by.

    An answer without ``column_defs`` is taken to be in SEED's default display units, kWh for
    electricity (at py-seed's earlier 3.412 kBtu per kWh, not SEED's 3.41) and kBtu for natural
    gas, with a warning. When ``year`` is omitted, the latest available year is selected.

    Returns ``{"year", "energy_kbtu": {"electricity", "natural_gas", "total"}, "meters_used",
    "warnings"}``; ``meters_used`` lists each counted field with its meter type, unit, factor,
    and kBtu.

    Raises:
        ValueError: If the answer has no annual readings, or none for ``year``; a reading's year,
            or an electric or natural gas reading, is not a finite number; or ``country`` is not
            "US" or "CAN".
    """
    if country is not None and country not in KBTU_FACTORS:
        raise ValueError(f'country must be "US" or "CAN", not {country!r}')
    usage = meter_data.get("usage", meter_data)
    warnings: list[str] = []
    selected = _selected_reading(usage, year, warnings)

    meter_types = _meter_types_by_field(meter_data.get("meters"))
    units = _usage_units(usage)
    totals = {"electricity": 0.0, "natural_gas": 0.0}
    meters_used: list[dict[str, Any]] = []
    notes: dict[str, str] = {}
    left_out_fuels: set[str] = set()
    for field, raw_value in selected.items():
        if field == "year" or raw_value is None:
            continue
        used = _reading_in_kbtu(str(field), raw_value, meter_types, units, country, notes, left_out_fuels)
        if used is not None:
            totals[used.pop("fuel")] += used["kbtu"]
            meters_used.append(used)

    warnings.extend(notes.values())
    # A fuel whose usage was left out already has a warning saying why.
    if totals["electricity"] == 0 and "electricity" not in left_out_fuels:
        warnings.append("No electric meter usage was found for the selected year.")
    if totals["natural_gas"] == 0 and "natural_gas" not in left_out_fuels:
        warnings.append("No natural-gas meter usage was found for the selected year.")
    selected_year = int(_number(selected.get("year"), "reading.year"))
    return {
        "year": selected_year,
        "energy_kbtu": {**totals, "total": totals["electricity"] + totals["natural_gas"]},
        "meters_used": meters_used,
        "warnings": warnings,
    }
