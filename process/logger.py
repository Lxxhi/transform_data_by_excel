"""
logger.py - logging and the run report (successes / warnings / errors / skipped).

Usage:
    from logger import setup_logging, get_logger, Report
"""
from __future__ import annotations

import logging
import sys
import traceback
from collections import defaultdict
from pathlib import Path

# The name for the logger in the run
LOGGER_NAME = "gdb_convert"


def where(exc: BaseException) -> str:
    """Locate an exception inside the project's own code.

    Returns 'file.py:123 in function() -> offending line' for the last traceback frame that lives in
    this folder. Falls back to the last frame overall (e.g. when the error was raised inside a library).
    """
    frames = traceback.extract_tb(exc.__traceback__)
    if not frames:
        return "unknown location"
    here = Path(__file__).resolve().parent
    own = [f for f in frames if Path(f.filename).resolve().is_relative_to(here)]
    frame = (own or frames)[-1]
    return f"{Path(frame.filename).name}:{frame.lineno} in {frame.name}() -> {frame.line}"


def setup_logging(log_file: Path | None = None) -> logging.Logger:
    """Configure console logging, plus file logging when a path is given.

    Args:
        log_file: path of the log file (overwritten on every run), or None for console only.

    Returns:
        The configured logger.
    """
    logger = logging.getLogger(LOGGER_NAME)
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    fmt = logging.Formatter("%(asctime)s | %(levelname)-7s | %(message)s", "%H:%M:%S")

    # Console
    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(fmt)
    logger.addHandler(console)

    # File
    if log_file:
        fh = logging.FileHandler(log_file, mode="w", encoding="utf-8")
        fh.setFormatter(fmt)
        logger.addHandler(fh)

    return logger


def get_logger() -> logging.Logger:
    """Return the project logger (call setup_logging first to configure it)."""
    return logging.getLogger(LOGGER_NAME)


class Report:
    """Collects what happened during the run and prints a final summary.

    Attributes:
        written: features written per target layer, {layer_name: count}.
        difference_in_features: net change in feature count caused by the geometry fixes
            (negative = features dropped, positive = multipart features split into more rows).
        values_lost: attribute values set to NULL because they did not fit the target type.
    """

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
        """Record a successful conversion; `layer` and `n_features` update the written counters."""
        self.successes.append(msg)
        if layer:
            self.written[layer] += n_features
        self.log.info("OK    %s", msg)

    def warning(self, msg: str) -> None:
        """Record something that was handled but the user should know about."""
        self.warnings.append(msg)
        self.log.warning(msg)

    def error(self, msg: str, exc: BaseException | None = None) -> None:
        """Record a failure. When `exc` is given, its message and code location are added
        and the full traceback is written to the console and the log file."""
        if exc is not None:
            msg = f"{msg}: {exc} [{where(exc)}]"
        self.errors.append(msg)
        self.log.error(msg, exc_info=exc)

    def skip(self, msg: str) -> None:
        """Record something intentionally not converted (no match, no features...)."""
        self.skipped.append(msg)
        self.log.info("SKIP  %s", msg)

    # --- result ----------------------------------------------------------- #
    @property
    def has_errors(self) -> bool:
        return bool(self.errors)

    def summary(self) -> None:
        """Log the final counters and every recorded error."""
        self.log.info("=" * 70)
        self.log.info("SUMMARY")
        self.log.info("  successes : %d  | features written: %s", len(self.successes), dict(self.written) or "none")
        self.log.info("  warnings  : %d  | difference in features: %+d | values lost in cast: %d",
                      len(self.warnings), self.difference_in_features, self.values_lost)
        self.log.info("  skipped   : %d", len(self.skipped))
        self.log.info("  errors    : %d", len(self.errors))
        for e in self.errors:
            self.log.info("    ERROR -> %s", e)
        self.log.info("RESULT: %s", "COMPLETED WITH ERRORS" if self.errors else "COMPLETED SUCCESSFULLY")