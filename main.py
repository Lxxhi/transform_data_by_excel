from __future__ import annotations
import os
import sys
from pathlib import Path

from proccess.match_and_convert import convert
from config.handle_config import load_valid_config
from proccess.logger import Report, setup_logging


def main() -> int:
    # Set the config path (first argument, or config.yaml next to this script)
    config_path = Path(os.path.join(os.path.dirname(__file__), "config/config.yaml"))

    # Tring to load the needed config
    try:
        cfg = load_valid_config(config_path)
    except Exception as exc:  # noqa: BLE001
        print(f"Config error: {exc}", file=sys.stderr)
        return 2

    # Locating the output path
    cfg.output.parent.mkdir(parents=True, exist_ok=True)
    setup_logging(cfg.log_file or cfg.output.with_suffix(".log"))

    report = Report()
    try:
        convert(cfg, report)
    except Exception as exc:  # noqa: BLE001
        report.error("aborted", exc)
    report.summary()
    return 1 if report.has_errors else 0


if __name__ == "__main__":
    sys.exit(main())