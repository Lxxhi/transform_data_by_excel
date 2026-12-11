"""
gdb_log.py - logging and run report (successes / issues / skipped) for the GDB conversion.

Usage:
    from gdb_log import setup_logging, get_logger, Report
"""
from __future__ import annotations

import logging
import sys
from collections import defaultdict
from pathlib import Path
import traceback

LOGGER_NAME = "gdb_convert"


def where(exc: BaseException) -> str:
    """Last frame of the traceback -> 'file.py:123 in function() -> offending line'"""
    frame = traceback.extract_tb(exc.__traceback__)[-1]
    return f"{Path(frame.filename).name}:{frame.lineno} in {frame.name}() -> {frame.line}"

def setup_logging(log_file: Path | None = None) -> logging.Logger:
    """Console + optional file logging.
        Args:
            log_file (Path | None): Path to the log file
        Returns:
            the logger
            """

    logger = logging.getLogger(LOGGER_NAME)
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    fmt = logging.Formatter("%(asctime)s | %(levelname)-7s | %(message)s", "%H:%M:%S")

    # Set console for log info
    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(fmt)
    logger.addHandler(console)

    # Set a file for log info
    if log_file:
        fh = logging.FileHandler(log_file, mode="w", encoding="utf-8")
        fh.setFormatter(fmt)
        logger.addHandler(fh)

    return logger


def get_logger() -> logging.Logger:
    return logging.getLogger(LOGGER_NAME)


class Report:
    """Collects what happened during the run and prints a final summary."""

    def __init__(self) -> None:
        self.log = get_logger()
        self.successes: list[str] = []
        self.warnings: list[str] = []
        self.errors: list[str] = []
        self.skipped: list[str] = []
        self.written: dict[str, int] = defaultdict(int)
        self.difference_in_features = 0
        self.values_lost = 0

    # --- recording -------------------------------------------------------- #
    def success(self, msg: str, layer: str | None = None, n_features: int = 0) -> None:
        self.successes.append(msg)
        if layer:
            self.written[layer] += n_features
        self.log.info("OK    %s", msg)

    def warning(self, msg: str) -> None:
        self.warnings.append(msg)
        self.log.warning(msg)

    def error(self, msg: str, exc: BaseException | None = None) -> None:
        if exc is not None:
            msg = f"{msg}: {exc} [{where(exc)}]"
        self.errors.append(msg)
        self.log.error(msg, exc_info=exc)  # full traceback goes to the console and the log file

    def skip(self, msg: str) -> None:
        self.skipped.append(msg)
        self.log.info("SKIP  %s", msg)

    # --- result ----------------------------------------------------------- #
    @property
    def has_errors(self) -> bool:
        return bool(self.errors)

    def summary(self) -> None:
        self.log.info("=" * 70)
        self.log.info("SUMMARY")
        self.log.info("  successes : %d  | features written: %s", len(self.successes), dict(self.written) or "none")
        self.log.info("  warnings  : %d  | difference in features: %d | values lost in cast: %d",
                      len(self.warnings), self.difference_in_features, self.values_lost)
        self.log.info("  skipped   : %d", len(self.skipped))
        self.log.info("  errors    : %d", len(self.errors))
        for e in self.errors:
            self.log.info("    ERROR -> %s", e)
        self.log.info("RESULT: %s", "COMPLETED WITH ERRORS" if self.errors else "COMPLETED SUCCESSFULLY")