"""
SEED Platform (TM), Copyright (c) Alliance for Energy Innovation, LLC, and other contributors.
See also https://github.com/seed-platform/py-seed/main/LICENSE
"""

import unittest
from pathlib import Path

import pytest

from pyseed.exceptions import InvalidGeometryError
from pyseed.utils import geojson_area, read_map_file


class UtilsTest(unittest.TestCase):
    def test_mapping_file(self):
        mappings = read_map_file(Path("tests/data/test-seed-data-mappings.csv"))
        assert len(mappings) == 14

        expected = {
            "from_field": "Sq. Ft",
            "from_units": "ft**2",
            "to_field": "gross_floor_area",
            "to_table_name": "PropertyState",
            "is_omitted": False,
        }
        assert mappings[5] == expected


def test_mapping_file_reads_the_omit_column(tmp_path: Path) -> None:
    mapfile = tmp_path / "mappings.csv"
    mapfile.write_text(
        "Raw Columns,units,SEED Table,SEED Columns,Omit\n"
        "Omitted,,PropertyState,omitted,True\n"
        "Kept,,PropertyState,kept,False\n"
        "Blank,,PropertyState,blank,\n"
        "Short,,PropertyState,short\n",
        encoding="utf-8",
    )

    assert [mapping["is_omitted"] for mapping in read_map_file(mapfile)] == [True, False, False, False]


@pytest.mark.parametrize(
    ("geometry", "message"),
    [
        (["not", "a", "dict"], "geometry must be a GeoJSON dict"),
        ({"type": "Polygon", "coordinates": "not a list"}, "coordinates must be a list or tuple"),
        ({"type": "Polygon", "coordinates": ["not a ring"]}, "coordinates must be a list or tuple"),
    ],
)
def test_geojson_area_rejects_wrong_types(geometry: object, message: str) -> None:
    with pytest.raises(InvalidGeometryError, match=message) as excinfo:
        geojson_area(geometry)

    # Callers that caught the ValueError raised by earlier releases keep working
    assert isinstance(excinfo.value, TypeError)
    assert isinstance(excinfo.value, ValueError)
