"""This module tests :mod:`census_trade.incremental`: comparing a fresh pull with an extract."""

from __future__ import annotations  # For postponed evaluation of annotations

from typing import (
    TYPE_CHECKING,  # For imports needed only by the type checker
    Any,  # For the keyword arguments of a query
)

import pandas as pd  # For the text columns compared and the stored CSV
import pytest  # For parametrisation and raises
from wrapkit.incremental import SchemaChangeError  # For the column-change error

from census_trade.incremental import _differs  # For the column comparison under test
from tests.conftest import (
    _client,  # For a client with canned answers
    _FakeResponse,  # For one canned answer
    _record,  # For made-up records
    _table_client,  # For a client that answers from records, like the API
)

if TYPE_CHECKING:
    from pathlib import Path  # For the temporary CSV path


def test_differs_blank_equals_missing() -> None:
    """This function checks that blank and missing text compare equal either way round; values do not."""
    fresh = pd.Series(["", None, "KG", "KG"], dtype=object)
    prior = pd.Series([None, "", "KG", "T"], dtype=object)
    assert _differs(fresh, prior).tolist() == [False, False, False, True]


def _pull(
    path: Path,
    extra: str,
    value: str,
    status: str | None,
    *,
    tidy: bool,
    month: str = "2024-01",
) -> pd.DataFrame:
    """This function runs ``update_csv`` on one made-up month whose ``extra`` variable is ``status``."""
    rows = [
        ["CTY_CODE", "GEN_VAL_MO", "GEN_QY1_MO", extra, "I_COMMODITY", "time"],
        ["5520", value, "5", status, "090111", month],
    ]
    client, _ = _client({("imports/hs", "*"): _FakeResponse(200, rows)})
    return client.update_csv(
        path,
        "imports/hs",
        variables=f"CTY_CODE,GEN_VAL_MO,GEN_QY1_MO,{extra}",
        commodity="090111",
        start=month,
        tidy=tidy,
    )


@pytest.mark.parametrize("tidy", [False, True])
@pytest.mark.parametrize(
    ("extra", "before", "after"),
    [
        ("LAST_UPDATE", "2024-03-07", "2024-06-06"),
        ("GEN_QY1_MO_FLAG", "-", None),
    ],
)
def test_revised_month_replaces_the_stored_one(
    tmp_path: Path, extra: str, before: str, after: str | None, *, tidy: bool
) -> None:
    """This function checks that a revision that also changes its update date or flag is stored once."""
    path = tmp_path / "coffee.csv"
    count = 2 if tidy else 1  # one row per measure in the tidy shape
    assert len(_pull(path, extra, "1000", before, tidy=tidy)) == count
    assert not _pull(path, extra, "1200", after, tidy=tidy).empty
    stored = pd.read_csv(path)
    assert len(stored) == count
    assert 1200 in set(stored["value" if tidy else "GEN_VAL_MO"])
    assert 1000 not in set(stored["value" if tidy else "GEN_VAL_MO"])
    # The same answer again changes nothing.
    written = path.read_bytes()
    assert _pull(path, extra, "1200", after, tidy=tidy).empty
    assert path.read_bytes() == written


@pytest.mark.parametrize("tidy", [False, True])
def test_status_change_alone(tmp_path: Path, *, tidy: bool) -> None:
    """This function checks that a changed flag is a revision and a changed ``LAST_UPDATE`` is not."""
    flags = tmp_path / "flags.csv"
    _pull(flags, "GEN_QY1_MO_FLAG", "1000", "-", tidy=tidy)
    assert not _pull(flags, "GEN_QY1_MO_FLAG", "1000", "A", tidy=tidy).empty
    dates = tmp_path / "dates.csv"
    _pull(dates, "LAST_UPDATE", "1000", "2024-03-07", tidy=tidy)
    assert _pull(dates, "LAST_UPDATE", "1000", "2024-06-06", tidy=tidy).empty


@pytest.mark.parametrize("tidy", [False, True])
def test_update_csv_refuses_a_file_with_repeated_rows(
    tmp_path: Path, *, tidy: bool
) -> None:
    """This function checks that a file holding two versions of a month raises and is left untouched."""
    path = tmp_path / "coffee.csv"
    _pull(path, "LAST_UPDATE", "1000", "2024-03-07", tidy=tidy)
    column = "last_update" if tidy else "LAST_UPDATE"
    stored = pd.read_csv(path, dtype=str)
    pd.concat([stored, stored.assign(**{column: "2024-06-06"})]).to_csv(
        path, index=False
    )
    before = path.read_bytes()
    # The repeated month need not be one of those fetched.
    with pytest.raises(ValueError, match="delete the file"):
        _pull(path, "LAST_UPDATE", "5", "2024-06-06", tidy=tidy, month="2024-02")
    assert path.read_bytes() == before


# --------------------------------------------------------------------------- #
# A query without rows (HTTP 204)
# --------------------------------------------------------------------------- #
_MONTHS = ("2024-01", "2024-02")


@pytest.mark.parametrize("tidy", [False, True])
@pytest.mark.parametrize("level", [None, "HS6"])
@pytest.mark.parametrize("months", [_MONTHS, _MONTHS[:1]])
def test_a_period_without_rows_changes_nothing(
    tmp_path: Path, months: tuple[str, ...], level: str | None, *, tidy: bool
) -> None:
    """This function checks that a month not published yet leaves a good file as it is, without an error."""
    client = _table_client([_record(m, c) for m in months for c in ("5520", "0003")])
    path = tmp_path / "coffee.csv"
    query: dict[str, Any] = {"commodity": "090111", "level": level, "tidy": tidy}
    client.update_csv(path, "imports/hs", start="2024-01", end="2024-02", **query)
    before = path.read_bytes()
    assert client.update_csv(path, "imports/hs", start="2024-03", **query).empty
    assert client.new_observations(path, "imports/hs", start="2024-03", **query).empty
    assert path.read_bytes() == before


def test_an_empty_answer_has_the_columns_of_a_full_one() -> None:
    """This function checks that a query without rows returns the predicates and ``time`` as columns too."""
    client = _table_client([_record("2024-01", DISTRICT="01")])
    query: dict[str, Any] = {
        "commodity": "090111",
        "level": "HS6",
        "predicates": {"DISTRICT": "01"},
    }
    full = client.get_data("imports/hs", start="2024-01", **query)
    empty = client.get_data("imports/hs", start="2024-02", **query)
    assert len(full) == 1
    assert empty.empty
    assert list(empty.columns) == list(full.columns)


def test_other_columns_are_not_called_repeated_rows(tmp_path: Path) -> None:
    """This function checks that a file with one more code is refused for its columns, not as damaged."""
    client = _table_client(
        [_record(m, DISTRICT=d) for m in _MONTHS for d in ("01", "10")]
    )
    path = tmp_path / "coffee.csv"
    wanted = ["CTY_CODE", "GEN_VAL_MO", "I_COMMODITY"]
    client.update_csv(
        path,
        "imports/hs",
        variables=[*wanted, "DISTRICT"],
        start="2024-01",
        end="2024-02",
    )
    before = path.read_bytes()
    totals = _table_client([_record(m) for m in _MONTHS])
    with pytest.raises(SchemaChangeError, match="DISTRICT") as info:
        totals.update_csv(path, "imports/hs", variables=wanted, start="2024-01")
    assert "delete" not in str(info.value)
    # The error names nothing that update_csv does not take.
    assert "allow_schema_change" not in str(info.value)
    # Without rows there is nothing to mix.
    assert totals.update_csv(
        path, "imports/hs", variables=wanted, start="2024-03"
    ).empty
    assert path.read_bytes() == before


@pytest.mark.parametrize("tidy", [False, True])
@pytest.mark.parametrize("later_level", [None, "HS6"])
def test_a_first_run_without_rows_does_not_block_later_ones(
    tmp_path: Path, later_level: str | None, *, tidy: bool
) -> None:
    """This function checks that a file started before the month was published takes the rows once it is."""
    records: list[dict[str, str]] = []
    client = _table_client(records)
    path = tmp_path / "coffee.csv"
    query: dict[str, Any] = {"commodity": "090111", "start": "2024-01", "tidy": tidy}
    for _ in range(2):  # still nothing on the second day
        assert client.update_csv(path, "imports/hs", level="HS6", **query).empty
    records.append(_record("2024-01"))
    added = client.update_csv(path, "imports/hs", level=later_level, **query)
    assert not added.empty
    assert len(pd.read_csv(path)) == len(added)
    assert client.update_csv(path, "imports/hs", level=later_level, **query).empty


def test_a_header_without_time_from_an_earlier_version_is_replaced(
    tmp_path: Path,
) -> None:
    """This function checks that the header that version 0.4.0 left after a run without rows is replaced."""
    client = _table_client([_record("2024-01")])
    path = tmp_path / "coffee.csv"
    path.write_text("date,CTY_CODE,CTY_NAME,GEN_VAL_MO,I_COMMODITY\n", encoding="utf-8")
    query: dict[str, Any] = {
        "commodity": "090111",
        "level": "HS6",
        "start": "2024-01",
    }
    assert len(client.new_observations(path, "imports/hs", **query)) == 1
    assert len(client.update_csv(path, "imports/hs", **query)) == 1
    stored = pd.read_csv(path, dtype=str)
    assert stored[["time", "CTY_CODE", "I_COMMODITY"]].to_numpy().tolist() == [
        ["2024-01", "5520", "090111"]
    ]
