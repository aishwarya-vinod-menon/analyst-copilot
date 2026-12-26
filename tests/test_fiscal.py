"""Fiscal-year labels: the J&J bug (a year ending 2023-01-01 is FY2022) must stay fixed."""
from datetime import date

import pytest

from facts import fiscal_year_of


@pytest.mark.parametrize("end, fy", [
    (date(2022, 12, 31), 2022),   # calendar year
    (date(2023, 1, 1), 2022),     # J&J: 52/53-week year ending in the first days of January
    (date(2024, 1, 7), 2023),
    (date(2024, 1, 8), 2024),     # past the first week: belongs to the new year
    (date(2025, 6, 30), 2025),    # Microsoft: July-June year, labelled by its end
    (date(2023, 1, 28), 2023),    # Best Buy: year ends late January, labelled by its end
])
def test_fiscal_year_of(end, fy):
    assert fiscal_year_of(end) == fy
