"""Tests for :mod:`census_trade.cli`: the Fire commands, code arguments and CLI logging."""

from __future__ import annotations

import logging
import sys
from typing import TYPE_CHECKING

import colorlog
import fire
import pandas as pd
import pytest

from census_trade.cli import (
    _CLI_HANDLER_FLAG,
    _CODE_PARAMS,
    _Cli,
    _code_text,
    _configure_logging,
    _keep_codes_as_text,
    main,
)
from tests.conftest import _DATA_ROUTES, _client

if TYPE_CHECKING:
    from pathlib import Path


def _cli(tmp_path: Path) -> _Cli:
    """Return a CLI facade wired to the fake API."""
    cli = _Cli.__new__(_Cli)
    cli._ct, _ = _client(_DATA_ROUTES)
    return cli


def test_cli_listing(tmp_path: Path) -> None:
    """Listing commands render text."""
    cli = _cli(tmp_path)
    assert "imports/hs" in fire.Fire(cli, command=["endpoints"])
    assert "GEN_VAL_MO" in fire.Fire(cli, command=["variables", "imports/hs"])
    text = fire.Fire(
        cli,
        command=["get-data", "imports/hs", "--start", "2024-01", "--countries-only"],
    )
    assert "VIETNAM" in text
    assert "NORTH AMERICA" not in text


def test_cli_bare_year_end_covers_the_whole_year(tmp_path: Path) -> None:
    """``--end 2024`` (an int after Fire's parsing) runs through 2024-12."""
    ct, session = _client(_DATA_ROUTES)
    cli = _Cli.__new__(_Cli)
    cli._ct = ct
    fire.Fire(
        cli, command=["get-data", "imports/hs", "--start", "2023", "--end", "2024"]
    )
    assert [dict(p)["time"] for _, p in session.calls] == [
        "from 2023-01 to 2023-12",
        "from 2024-01 to 2024-12",
    ]


def test_cli_writers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Writers report the file; bare names go to outputs/."""
    monkeypatch.chdir(tmp_path)
    cli = _cli(tmp_path)
    status = fire.Fire(
        cli,
        command=[
            "to-csv",
            "coffee.csv",
            "--endpoint",
            "imports/hs",
            "--commodity",
            "090111",
            "--start",
            "2024-01",
        ],
    )
    assert "outputs" in status
    assert (tmp_path / "outputs" / "coffee.csv").exists()
    target = tmp_path / "sub" / "coffee.parquet"
    target.parent.mkdir()
    status = fire.Fire(
        cli,
        command=[
            "to-parquet",
            str(target),
            "--endpoint",
            "imports/hs",
            "--start",
            "2024-01",
        ],
    )
    assert target.exists()


def test_main_reports_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Expected errors exit with code 1 and a one-line message."""
    monkeypatch.delenv("CENSUS_API_KEY", raising=False)
    monkeypatch.setattr(
        "sys.argv", ["census-trade", "get-data", "imports/hs", "--start", "2024-01"]
    )
    with pytest.raises(SystemExit) as info:
        main()
    assert info.value.code == 1
    assert "CENSUS_API_KEY" in capsys.readouterr().err


class _Recorder:
    """Stand-in client that records the keyword arguments the CLI passes on."""

    def __init__(self, calls: list[dict[str, object]]) -> None:
        """Keep the list that each call is appended to."""
        self.calls = calls

    def get_data(self, endpoint: str, **kwargs: object) -> pd.DataFrame:
        """Record the call and return an empty frame."""
        self.calls.append({"endpoint": endpoint, **kwargs})
        return pd.DataFrame()

    def to_csv(self, path: str, endpoint: str, **kwargs: object) -> str:
        """Record the call and return the path."""
        self.calls.append({"endpoint": endpoint, **kwargs})
        return path


def _recording_cli(calls: list[dict[str, object]]) -> _Cli:
    """Return a CLI facade whose client records each call's keyword arguments."""
    cli = _Cli.__new__(_Cli)
    cli._ct = _Recorder(calls)  # type: ignore[assignment]
    return cli


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        # An end-use code made only of zeros would otherwise become the int 0.
        (["get-data", "imports/enduse", "--commodity", "00000"], "00000"),
        (["get-data", "imports/hs", "--commodity", "090111"], "090111"),
        # The --flag=value form.
        (["get-data", "imports/enduse", "--commodity=00000"], "00000"),
        # The flag before the positional endpoint.
        (["get-data", "--commodity", "00000", "imports/enduse"], "00000"),
        # Positionally: endpoint, variables, commodity.
        (["get-data", "imports/enduse", "GEN_VAL_MO", "00000"], "00000"),
        # A comma list would otherwise become a tuple of ints.
        (["get-data", "imports/hs", "--commodity", "2709,2710"], "2709,2710"),
        (["get-data", "imports/hs", "--commodity", "0901,0902"], "0901,0902"),
        # A value already quoted for Fire keeps working.
        (["get-data", "imports/hs", "--commodity", '"090111"'], "090111"),
    ],
)
def test_cli_keeps_commodity_codes_as_text(command: list[str], expected: str) -> None:
    """Commodity codes reach the client exactly as typed."""
    calls: list[dict[str, object]] = []
    _keep_codes_as_text()
    fire.Fire(_recording_cli(calls), command=command)
    assert calls[-1]["commodity"] == expected


def test_cli_keeps_country_codes_and_writer_codes_as_text(tmp_path: Path) -> None:
    """Country codes and the writers' codes keep their leading zeros too."""
    calls: list[dict[str, object]] = []
    _keep_codes_as_text()
    cli = _recording_cli(calls)
    fire.Fire(cli, command=["get-data", "imports/hs", "--country", "0003"])
    assert calls[-1]["country"] == "0003"
    fire.Fire(
        cli,
        command=[
            "to-csv",
            str(tmp_path / "out.csv"),
            "--endpoint",
            "imports/enduse",
            "--commodity",
            "00000",
            "--country=2010,5700",
        ],
    )
    written = calls[-1]
    assert (written["commodity"], written["country"]) == ("00000", "2010,5700")


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("00000", "00000"),
        ('"0901"', "0901"),
        ("'0901'", "0901"),
        ("\"0901'", "\"0901'"),
        ('"', '"'),
        ("", ""),
    ],
)
def test_code_text_drops_one_pair_of_quotes(text: str, expected: str) -> None:
    """Only a matching pair of quotes around the whole value is removed."""
    assert _code_text(text) == expected


def test_every_command_with_codes_keeps_them_as_text() -> None:
    """Each command taking a code parameter gets the text parse function."""
    _keep_codes_as_text()
    for name in ("get_data", "to_csv", "to_parquet"):
        named = fire.decorators.GetParseFns(getattr(_Cli, name))["named"]
        assert named == dict.fromkeys(_CODE_PARAMS, _code_text)
    assert not fire.decorators.GetParseFns(_Cli.variables)["named"]


def test_main_keeps_codes_as_text(monkeypatch: pytest.MonkeyPatch) -> None:
    """The console entry point applies the code handling itself."""
    calls: list[dict[str, object]] = []
    monkeypatch.setattr("census_trade.cli.CensusTrade", lambda: _Recorder(calls))
    monkeypatch.setattr(
        "sys.argv",
        [
            "census-trade",
            "--log-level",
            "WARNING",
            "get-data",
            "--commodity",
            "00000",
            "imports/enduse",
            "--country=0003",
        ],
    )
    main()
    assert calls[-1]["commodity"] == "00000"
    assert calls[-1]["country"] == "0003"


def test_configure_logging_rejects_unknown_level() -> None:
    """A misspelled level is a clear error, not a silent default."""
    with pytest.raises(ValueError, match="log_level must be one of"):
        _configure_logging("loud")


def test_configure_logging_does_not_stack_handlers() -> None:
    """Reconfiguring replaces the CLI handlers instead of adding more."""
    _configure_logging("INFO")
    _configure_logging("DEBUG")
    log = logging.getLogger("census_trade")
    ours = [h for h in log.handlers if getattr(h, _CLI_HANDLER_FLAG, False)]
    assert len(ours) == 1
    assert log.level == logging.DEBUG


def test_configure_logging_console_goes_to_stderr(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Console log lines go to stderr so stdout stays pipeable."""
    _configure_logging("INFO")
    logging.getLogger("census_trade").info("hello from the log")
    captured = capsys.readouterr()
    assert "hello from the log" in captured.err
    assert "hello from the log" not in captured.out


def test_configure_logging_file_gets_debug(tmp_path: Path) -> None:
    """The log file records DEBUG lines even when the console is quieter."""
    log_file = tmp_path / "run.log"
    _configure_logging("WARNING", str(log_file))
    logging.getLogger("census_trade").debug("detail for the file")
    text = log_file.read_text(encoding="utf-8")
    assert "census_trade - DEBUG - detail for the file" in text


def _fail() -> None:
    """Raise an error, so a test can log a real traceback."""
    msg = "boom"
    raise RuntimeError(msg)


def test_log_file_tracebacks_have_no_color(tmp_path: Path) -> None:
    """A traceback in the log file is plain text, even when the console colors it."""
    log_file = tmp_path / "run.log"
    _configure_logging("DEBUG", str(log_file))
    log = logging.getLogger("census_trade")
    for handler in log.handlers:
        if isinstance(handler.formatter, colorlog.ColoredFormatter):
            handler.formatter.force_color = True
    try:
        _fail()
    except RuntimeError as exc:
        log.debug("it failed", exc_info=exc)
    text = log_file.read_text(encoding="utf-8")
    assert "RuntimeError: boom" in text
    assert "\x1b[" not in text


@pytest.mark.parametrize(
    "command",
    [
        ["--log-level", "info", "endpoints"],
        ["endpoints", "--log-level", "info"],
    ],
)
def test_cli_log_level_flag(
    command: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """--log-level works before or after the subcommand."""
    out = fire.Fire(_Cli, command=command)
    assert "imports/hs" in out
    assert logging.getLogger("census_trade").level == logging.INFO
    # Log lines (none at INFO for endpoints) never land on stdout.
    assert "INFO" not in capsys.readouterr().out


def test_main_writes_traceback_to_log_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On an expected error the log file keeps the full traceback."""
    log_file = tmp_path / "census.log"
    monkeypatch.delenv("CENSUS_API_KEY", raising=False)
    monkeypatch.setattr(
        sys,
        "argv",
        ["census-trade", "--log-file", str(log_file), "get-data", "imports/hs"],
    )
    with pytest.raises(SystemExit):
        main()
    text = log_file.read_text(encoding="utf-8")
    assert "Command failed" in text
    assert "Traceback" in text


def test_main_is_the_console_entry() -> None:
    """``census_trade.main`` is the console script's ``cli`` under its earlier name."""
    import census_trade
    from census_trade import cli as cli_module

    assert census_trade.main is cli_module.cli
    assert main is cli_module.cli


def test_python_dash_m(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``python -m census_trade`` runs the CLI."""
    import runpy

    monkeypatch.setattr("sys.argv", ["census-trade", "endpoints"])
    runpy.run_module("census_trade", run_name="__main__")
    assert "imports/hs" in capsys.readouterr().out
