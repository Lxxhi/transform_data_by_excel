"""
handle_config.py - load and validate the YAML config.

The YAML holds every input path, the PLACEMENT (column position) of the four matching fields in the
Excel sheet, and a few options. `load_valid_config` returns a `Config`, or raises a clear error.
"""
from __future__ import annotations

import yaml
import codecs
from pyproj import CRS
from pathlib import Path
from dataclasses import dataclass
from openpyxl.utils import column_index_from_string  # openpyxl is already needed to read the Excel

# The four fields read from the matching Excel (by column position, never by header text)
COLUMN_KEYS = ("src_layer", "src_field", "tgt_layer", "tgt_field")
# Excel cell values that are treated as empty (lower case); the config can add more
DEFAULT_IGNORE = {"", "nan", "none", "null", "-", "n/a", "na"}


# --------------------------------------------------------------------------- #
# Config (YAML)
# --------------------------------------------------------------------------- #
@dataclass
class Config:
    """Validated run configuration."""
    template: Path               # template .gdb (target structure)
    source: Path                 # a file, a .gdb, or a directory searched recursively
    matching: Path               # the matching Excel file
    output: Path                 # new .gdb to create
    sheet: str | int             # sheet name, or 0-based sheet index
    first_data_row: int          # 1-based Excel row number of the first data row
    columns: dict                # {"src_layer": 0-based index, ...}
    ffill_layers: bool           # fill blank / merged layer cells from the row above
    ignore_values: set           # lower-case cell values treated as empty
    target_crs: str              # CRS of the output (default EPSG:2039)
    assume_crs: str | None       # CRS for sources that have none
    encoding: str | None         # text encoding of shapefile sources (e.g. cp1255), None = automatic
    log_file: Path | None        # optional log file path


def col_to_index(value) -> int:
    """Excel placement -> 0-based index. Accepts a letter ('A', 'AB') or a 1-based number (1, '3').

    Examples: 'A' -> 0, 'b' -> 1, 'AA' -> 26, 3 -> 2.
    Raises ValueError for anything else (empty, 0, 'A1', True...).
    """
    # YAML turns a bare y / n / yes / no into True / False, which is never a column
    if isinstance(value, bool):
        raise ValueError(f"invalid column placement: {value!r}")

    text = str(value).strip().upper()
    try:
        number = int(text) if text.isdigit() else column_index_from_string(text)  # 1-based
    except ValueError:
        number = 0
    if number < 1:
        raise ValueError(f"invalid column placement: {value!r} (use a letter like 'B' or a number like 2)")
    return number - 1


def check_crs(value, label: str) -> str:
    """Make sure `value` is a CRS that pyproj understands ('EPSG:2039', a WKT...) and return it as text.
    Done when the config is loaded, so a typo fails at the start and not in the middle of a run."""
    try:
        CRS.from_user_input(value)
    except Exception as exc:  # noqa: BLE001 (pyproj raises its own error types)
        raise ValueError(f"'{label}' is not a valid CRS: {value!r}") from exc
    return str(value).strip()


def load_valid_config(path: Path) -> Config:
    """Read the YAML at `path`, validate it and return a Config object.
    Relative paths in the YAML are resolved relative to the YAML file's folder.

    Raises:
        FileNotFoundError, FileExistsError or ValueError on any missing or invalid setting.
    """

    def as_path(v, label, must_exist=False) -> Path:
        """Turns YAML value into a Path (relative to the YAML file)
        optionally: checks that the path exists."""
        if v is None or str(v).strip() == "":
            raise ValueError(f"'{label}' is missing in the config")
        p = Path(str(v)).expanduser()
        p = p if p.is_absolute() else (base / p)
        if must_exist and not p.exists():
            raise FileNotFoundError(f"'{label}' not found: {p}")
        return p

    # Validate path
    if not path.is_file():
        raise FileNotFoundError(f"Config file not found: {path}")

    with open(path, encoding="utf-8") as fh:
        raw = yaml.safe_load(fh) or {}

    # If config file is not set correctly
    if not isinstance(raw, dict):
        raise ValueError("Config root must be a mapping (key: value)")

    base = path.resolve().parent  # relative paths in the YAML are relative to the YAML file

    # Reads the expected params
    inputs = raw.get("inputs") or {}
    matching_data = raw.get("matching") or {}
    additional_data = raw.get("options") or {}

    # Find and validate the given params
    template = as_path(inputs.get("template"), "inputs.template", must_exist=True)
    if not (template.is_dir() and template.suffix.lower() == ".gdb"):
        raise ValueError(f"Template must be a .gdb folder: {template}")

    source = as_path(inputs.get("source"), "inputs.source", must_exist=True)

    matching_excel = as_path(inputs.get("matching"), "inputs.matching", must_exist=True)
    if not matching_excel.is_file():
        raise FileNotFoundError(f"Matching Excel not found: {matching_excel}")

    # Setting an output path (default: <source folder>/converted.gdb)
    if inputs.get("output"):
        output = as_path(inputs["output"], "inputs.output")
        if output.suffix.lower() != ".gdb":
            raise ValueError("inputs.output must end with .gdb")
    else:
        output = (source if (source.is_dir() and source.suffix.lower() != ".gdb") else source.parent) / "converted.gdb"

    # Validate path for output
    if output.exists() and not additional_data.get("overwrite", False):
        raise FileExistsError(f"{output} exists, set options.overwrite: true")

    # Validating columns for the matching process
    placement = matching_data.get("columns") or {}
    missing = [k for k in COLUMN_KEYS if k not in placement]
    if missing:
        raise ValueError(f"matching.columns needs exactly {list(COLUMN_KEYS)} but missing: {missing}")

    # Getting the columns names based on their placement in the Excel sheet
    columns = {k: col_to_index(placement[k]) for k in COLUMN_KEYS}
    # Each column can be used for one purpose
    if len(set(columns.values())) != len(columns):
        raise ValueError("matching.columns: each field must point to a different column")

    # Getting the relevant placement of the data
    first_row = int(matching_data.get("first_data_row", 2))
    if first_row < 1:
        raise ValueError("matching.first_data_row must be >= 1")

    # Optional settings
    ignore = additional_data.get("ignore_values") or []
    log_file = additional_data.get("log_file")
    if log_file:
        log_file = Path(str(log_file)).expanduser()
        if log_file.is_absolute():
            log_file = log_file
        else:
            log_file = (output.parent / log_file.with_suffix(".log") )
    else:
        log_file = None

    assume_crs = additional_data.get("assume_crs")
    target_crs = additional_data.get("assume_crs")
    encoding = additional_data.get("encoding")

    if encoding:
        try:
            codecs.lookup(str(encoding))  # raises LookupError for an unknown encoding name
        except LookupError as exc:
            raise ValueError(f"options.encoding is not a known text encoding: {encoding!r}") from exc

    # Returning the object with the relevant data for the process
    return Config(
        template=template,
        source=source,
        matching=matching_excel,
        output=output,
        sheet=matching_data.get("sheet", 0),
        first_data_row=first_row,
        columns=columns,
        ffill_layers=bool(matching_data.get("ffill_layers", True)),
        ignore_values=DEFAULT_IGNORE | {str(v).strip().lower() for v in ignore},
        target_crs=check_crs(target_crs, "options.target_crs") if target_crs else None,
        assume_crs=check_crs(assume_crs, "options.assume_crs") if assume_crs else None,
        encoding=str(encoding).strip() if encoding else None,
        log_file=log_file
    )