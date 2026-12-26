"""This module provides the command-line interface for :mod:`census_trade`, powered by python-fire."""

from __future__ import annotations  # For postponed evaluation of annotations

import sys  # For the command-line arguments
from typing import Any  # For the keyword arguments passed through to the client

from wrapkit.cli import (  # Shared python-fire helpers.
    resolve_out,  # For routing bare filenames into outputs/
    run,  # For running a Fire command with error handling
    set_parse_fns,  # For keeping code arguments as text
)
from wrapkit.log import (  # Shared logging and key redaction.
    LOG_LEVELS,  # For the accepted log level names
    PlainFormatter,  # For the plain log-file formatter
    configure_logging,  # For attaching the CLI's log handlers
)
from wrapkit.snapshot import SnapshotMiss  # For a request a snapshot does not hold

from census_trade.client import CensusTrade, _log  # For the client and its logger

# Levels accepted by the CLI's ``--log-level`` flag.
_LOG_LEVELS = LOG_LEVELS

# Marks the handlers the CLI installs, so reconfiguring replaces them instead of
# stacking duplicates.
_CLI_HANDLER_FLAG = "_census_trade_cli_handler"

# The CLI's file-log formatter, under its earlier private name.
_PlainFormatter = PlainFormatter


def _configure_logging(level: str = "WARNING", log_file: str | None = None) -> None:
    """
    This function attaches the CLI's console (and optional file) handlers to the package logger.

    Only the command line calls this; the library itself never configures
    logging. The console handler writes colored records to stderr, so stdout
    keeps only the command's output and can still be piped. The file handler,
    when requested, appends every record down to DEBUG with full timestamps,
    whatever the console level. Calling it again replaces the handlers it added
    earlier rather than stacking duplicates.

    Args:
        level (str): Console threshold, one of ``DEBUG``, ``INFO``, ``WARNING``
            or ``ERROR`` (case-insensitive); anything else raises
            ``ValueError``.
        log_file (str | None): Path of a log file to append to, or ``None`` for
            console logging only.
    """
    configure_logging(_log, level, log_file, flag=_CLI_HANDLER_FLAG)


class _Cli:
    """
    This class is a command-line facade over :class:`CensusTrade`.

    python-fire turns each method into a subcommand and each parameter into a
    flag. Methods return display-ready text, because Fire would otherwise print a
    returned DataFrame's attributes instead of its rows.

    The constructor's parameters become global flags, accepted with any
    command: ``--log-level`` and ``--log-file``.
    """

    def __init__(
        self,
        log_level: str = "WARNING",
        log_file: str | None = None,
    ) -> None:
        """
        This method sets up CLI logging and the default client.

        Tests replace ``_ct`` with a mocked client.

        Args:
            log_level (str): Console log threshold: ``DEBUG``, ``INFO``,
                ``WARNING`` (default, quiet) or ``ERROR``. Log lines go to
                stderr, so command output on stdout stays clean.
            log_file (str | None): Append a full DEBUG log with timestamps to
                this file. A bare filename is written into ``outputs/``.
        """
        _configure_logging(log_level, self._resolve_out(log_file) if log_file else None)
        self._ct = CensusTrade()

    def endpoints(self) -> str:
        """
        This method prints the supported endpoints.

        Returns:
            str: The endpoints rendered as text.
        """
        return self._ct.endpoints().to_string(index=False)

    def variables(self, endpoint: str) -> str:
        """
        This method prints an endpoint's variables.

        Args:
            endpoint (str): An endpoint such as ``imports/hs``.

        Returns:
            str: The variables rendered as text.
        """
        return self._ct.variables(endpoint).to_string(index=False)

    @staticmethod
    def _resolve_out(path: str) -> str:
        """
        This method routes a bare filename into the ``outputs/`` folder.

        Args:
            path (str): The destination path given on the command line.

        Returns:
            str: ``outputs/<name>`` for a bare filename, else the path unchanged.
        """
        return resolve_out(path)

    def get_data(
        self,
        endpoint: str,
        variables: str | None = None,
        commodity: str | None = None,
        level: str | None = None,
        country: str | None = None,
        start: str = "2014-01",
        end: str | None = None,
        countries_only: bool = False,
        tidy: bool = False,
    ) -> str:
        """
        This method fetches rows and prints them.

        Args:
            endpoint (str): An endpoint such as ``imports/hs``.
            variables (str | None): Comma-separated variables; omit for defaults.
            commodity (str | None): Classification code, e.g. ``090111``.
            level (str | None): Classification level, e.g. ``HS6``.
            country (str | None): Partner country code.
            start (str): First month, ``YYYY-MM`` (or ``YYYY``, ``YYYY-Qn``:
                its first month).
            end (str | None): Last month, ``YYYY-MM``, inclusive (or ``YYYY``,
                ``YYYY-Qn``: through its last month).
            countries_only (bool): Drop regional groupings and totals.
            tidy (bool): Long ``date`` / dimensions / ``value`` / ``unit`` rows.

        Returns:
            str: The rows rendered as text.
        """
        frame = self._ct.get_data(
            endpoint,
            variables=variables,
            commodity=None if commodity is None else str(commodity),
            level=level,
            country=None if country is None else str(country),
            start=str(start),
            end=None if end is None else str(end),
            countries_only=countries_only,
            tidy=tidy,
        )
        return frame.to_string(index=False)

    def _write(self, writer: str, path: str, endpoint: str, **kwargs: Any) -> str:
        """
        This method calls one of the client's writers and reports what was written.

        Args:
            writer (str): Name of the writer method, e.g. ``to_csv``.
            path (str): Destination path (bare names go to ``outputs/``).
            endpoint (str): An endpoint such as ``imports/hs``.
            **kwargs (Any): Passed to :meth:`CensusTrade.get_data`.

        Returns:
            str: A status line naming the file.
        """
        target = self._resolve_out(path)
        for key in ("commodity", "country", "start", "end"):
            if kwargs.get(key) is not None:
                kwargs[key] = str(kwargs[key])
        written = getattr(self._ct, writer)(target, endpoint, **kwargs)
        return f"Wrote {written}"

    def to_csv(
        self,
        path: str,
        endpoint: str,
        variables: str | None = None,
        commodity: str | None = None,
        level: str | None = None,
        country: str | None = None,
        start: str = "2014-01",
        end: str | None = None,
        countries_only: bool = False,
        tidy: bool = False,
    ) -> str:
        """
        This method fetches rows and writes them to CSV.

        Args:
            path (str): Destination file (a bare name goes to ``outputs/``).
            endpoint (str): An endpoint such as ``imports/hs``.
            variables (str | None): Comma-separated variables; omit for defaults.
            commodity (str | None): Classification code.
            level (str | None): Classification level.
            country (str | None): Partner country code.
            start (str): First month, ``YYYY-MM`` (or ``YYYY``, ``YYYY-Qn``:
                its first month).
            end (str | None): Last month, ``YYYY-MM``, inclusive (or ``YYYY``,
                ``YYYY-Qn``: through its last month).
            countries_only (bool): Drop regional groupings and totals.
            tidy (bool): Long ``date`` / dimensions / ``value`` / ``unit`` rows.

        Returns:
            str: A status line naming the file.
        """
        return self._write(
            "to_csv",
            path,
            endpoint,
            variables=variables,
            commodity=commodity,
            level=level,
            country=country,
            start=start,
            end=end,
            countries_only=countries_only,
            tidy=tidy,
        )

    def to_parquet(
        self,
        path: str,
        endpoint: str,
        variables: str | None = None,
        commodity: str | None = None,
        level: str | None = None,
        country: str | None = None,
        start: str = "2014-01",
        end: str | None = None,
        countries_only: bool = False,
        tidy: bool = False,
    ) -> str:
        """
        This method fetches rows and writes them to Parquet.

        Args:
            path (str): Destination file (a bare name goes to ``outputs/``).
            endpoint (str): An endpoint such as ``imports/hs``.
            variables (str | None): Comma-separated variables; omit for defaults.
            commodity (str | None): Classification code.
            level (str | None): Classification level.
            country (str | None): Partner country code.
            start (str): First month, ``YYYY-MM`` (or ``YYYY``, ``YYYY-Qn``:
                its first month).
            end (str | None): Last month, ``YYYY-MM``, inclusive (or ``YYYY``,
                ``YYYY-Qn``: through its last month).
            countries_only (bool): Drop regional groupings and totals.
            tidy (bool): Long ``date`` / dimensions / ``value`` / ``unit`` rows.

        Returns:
            str: A status line naming the file.
        """
        return self._write(
            "to_parquet",
            path,
            endpoint,
            variables=variables,
            commodity=commodity,
            level=level,
            country=country,
            start=start,
            end=end,
            countries_only=countries_only,
            tidy=tidy,
        )

    def update_csv(
        self,
        path: str,
        endpoint: str,
        variables: str | None = None,
        commodity: str | None = None,
        level: str | None = None,
        country: str | None = None,
        start: str = "2014-01",
        end: str | None = None,
        countries_only: bool = False,
        tidy: bool = False,
    ) -> str:
        """
        This method creates or updates a CSV with new and revised rows (upsert on the row key).

        Args:
            path (str): The CSV (a bare name goes to ``outputs/``).
            endpoint (str): An endpoint such as ``imports/hs``.
            variables (str | None): Comma-separated variables; omit for defaults.
            commodity (str | None): Classification code.
            level (str | None): Classification level.
            country (str | None): Partner country code.
            start (str): First month, ``YYYY-MM`` (or ``YYYY``, ``YYYY-Qn``:
                its first month).
            end (str | None): Last month, ``YYYY-MM``, inclusive (or ``YYYY``,
                ``YYYY-Qn``: through its last month).
            countries_only (bool): Drop regional groupings and totals.
            tidy (bool): Long ``date`` / dimensions / ``value`` / ``unit`` rows.

        Returns:
            str: How many rows were added or revised, and where.
        """
        target = self._resolve_out(path)
        changed = self._ct.update_csv(
            target,
            endpoint,
            variables=variables,
            commodity=None if commodity is None else str(commodity),
            level=level,
            country=None if country is None else str(country),
            start=str(start),
            end=None if end is None else str(end),
            countries_only=countries_only,
            tidy=tidy,
        )
        return f"Wrote {len(changed):,} new/revised rows -> {target}"


#: CLI parameters that carry codes. python-fire parses each argument as a
#: Python literal when it can, so the end-use code ``00000`` (green coffee) would
#: arrive as the int ``0`` and ``2709,2710`` as the tuple ``(2709, 2710)``. Codes
#: such as ``090111`` only survived because Python rejects them as int literals.
_CODE_PARAMS = ("commodity", "country")


def _code_text(value: str) -> str:
    """
    This function returns a code argument as typed, minus one pair of enclosing quotes.

    This is the python-fire parse function for code parameters. Fire's own
    parser would turn the text into a Python literal; this keeps it as text. The
    usual Fire workaround of quoting a value (``--commodity '"00000"'``) keeps
    working: one pair of matching quotes around the whole value is dropped.

    Args:
        value (str): The argument's raw command-line text.

    Returns:
        str: The code text.
    """
    if len(value) > 1 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value


def _keep_codes_as_text() -> None:
    """
    This function makes the CLI pass code arguments on exactly as typed.

    Registers :func:`_code_text` as python-fire's parse function for each
    parameter in :data:`_CODE_PARAMS`, on every command that takes one, so Fire
    hands over the raw command-line text instead of a parsed literal and leading
    zeros survive. Fire applies it however the value is given: ``--commodity
    00000``, ``--commodity=00000`` or positionally, before or after other flags.
    Fire stores the setting on the method itself, so calling this again is
    harmless. :func:`main` calls it; tests that drive Fire directly call it too.
    """
    set_parse_fns(_Cli, dict.fromkeys(_CODE_PARAMS, _code_text))


#: Boolean CLI flags that :func:`main` pins to ``True`` when given bare, so that
#: ``--tidy`` or ``--countries-only`` before a positional argument does not
#: swallow the next word as its value. ``--tidy=False`` and ``--notidy`` still switch a flag off.
_BOOL_FLAGS = ("tidy", "countries_only")


def cli() -> None:
    """
    This function runs the Fire-generated command-line interface.

    This is the ``pycensustrade-client`` console script's entry point. It returns
    ``None``, so a successful command exits 0.

    For example::

        pycensustrade-client endpoints
        pycensustrade-client variables imports/hs
        pycensustrade-client to-csv coffee.csv --endpoint imports/hs --commodity 090111

    An expected error (missing key, unknown endpoint, API failure, a request
    that a replayed snapshot does not hold) prints a
    concise ``Error: ...`` message on stderr and exits with code 1 (a
    :class:`SystemExit`).
    """
    _keep_codes_as_text()
    # Fire is imported lazily inside run(). The traceback of an expected error
    # still goes to the log (shown with --log-level DEBUG and always written to
    # --log-file). Bare boolean flags are pinned so they work in any position.
    run(
        _Cli,
        name="pycensustrade-client",
        logger=_log,
        expected=(ValueError, RuntimeError, KeyError, SnapshotMiss),
        argv=sys.argv[1:],
        bool_flags=_BOOL_FLAGS,
    )


# The entry point's earlier name, still exported as ``census_trade.main``.
main = cli
