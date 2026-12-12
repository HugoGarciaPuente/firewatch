"""FWI frente a la tabla de referencia de Van Wagner y Pickett (1985)."""

import pytest

from firewatch.ml.fwi import FwiState, fwi_series

# Seis días de abril con los valores publicados (FFMC, DMC, DC, ISI, BUI, FWI).
REFERENCE = [
    ((17.0, 42, 25, 0.0), (87.7, 8.5, 19.0, 10.9, 8.5, 10.1)),
    ((20.0, 21, 25, 2.4), (86.2, 10.4, 23.6, 8.8, 10.4, 9.3)),
    ((8.5, 40, 17, 0.0), (87.0, 11.8, 26.1, 6.5, 11.7, 7.6)),
    ((6.5, 25, 6, 0.0), (88.8, 13.2, 28.2, 4.9, 13.1, 6.2)),
    ((13.0, 34, 24, 0.0), (89.1, 15.4, 31.5, 12.6, 15.3, 14.8)),
    ((6.0, 40, 22, 0.4), (88.7, 16.5, 33.5, 10.7, 16.4, 13.5)),
]


def test_matches_the_published_reference_table():
    weather = [w for w, _ in REFERENCE]
    rows = fwi_series(*zip(*weather, strict=True), [4] * len(weather))
    for row, (_, expected) in zip(rows, REFERENCE, strict=True):
        got = tuple(round(row[k], 1) for k in ("ffmc", "dmc", "dc", "isi", "bui", "fwi"))
        assert got == expected


def test_heavy_rain_resets_the_codes():
    state = FwiState()
    for _ in range(40):
        dry = state.step(temp=34, rh=15, wind=20, rain=0, month=7)
    wet = state.step(temp=18, rh=90, wind=5, rain=60, month=7)
    assert wet["ffmc"] < dry["ffmc"] - 30
    assert wet["dmc"] < dry["dmc"] / 2
    assert wet["dc"] < dry["dc"]
    assert wet["fwi"] < 1 < dry["fwi"]


@pytest.mark.parametrize("rh", [0.0, 100.0, 140.0])
def test_extreme_humidity_stays_in_range(rh):
    row = FwiState().step(temp=25, rh=rh, wind=10, rain=0, month=8)
    assert 0.0 <= row["ffmc"] <= 101.0
    assert all(value >= 0 for value in row.values())
