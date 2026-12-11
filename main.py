#!/usr/bin/env python3
"""
gdb_convert.py - Matching-driven conversion into a template File Geodatabase (main script).

Modules:  logger.py (logging + report)   checks.py (value + geometry checks)
Config :  a YAML file holds ALL inputs and the PLACEMENT (column position) of the Excel fields.

Run:      python main.py config.yaml

Flow, for every source dataset found:
    1. Is there a match for it in the Excel?            no  -> log + skip
    2. Are there entities (features) to convert?        no  -> log + skip
    3. Does the relevant target layer exist in the template?   no -> log issue + skip
    4. Copy the template to a new GDB (once, on first need) and convert/append.
    5. Log every issue and every success; print a summary at the end.

Dependencies (open source): pip install geopandas pyogrio shapely pyproj pandas openpyxl pyyaml
"""
from __future__ import annotations

import os
import shutil
import sys
from collections import defaultdict
from pathlib import Path

import geopandas as gpd
import pandas as pd
import pyogrio

from checks import (build_attribute_table, check_crs_and_reproject, check_geometry_compatibility,
                    clean_cell, fix_geometries, validate_field_mappings)
from handle_config import COLUMN_KEYS, Config, load_valid_config
from logger import Report, get_logger, setup_logging

SOURCE_EXTENSIONS = {".shp", ".gpkg", ".geojson", ".json", ".fgb"}
log = get_logger()


def index_to_col(idx: int) -> str:
    n, s = idx + 1, ""
    while n:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


# --------------------------------------------------------------------------- #
# Inputs: Matching table, template, sources
# --------------------------------------------------------------------------- #
def read_matching(cfg: Config) -> dict:
    """-> {(src_layer, tgt_layer): [(src_field, tgt_field), ...]}
    Columns are located by POSITION (cfg.columns), never by header text."""

    # Reading the matching table
    df = pd.read_excel(cfg.matching, sheet_name=cfg.sheet, header=None,
                       skiprows=cfg.first_data_row - 1, dtype=str, engine="openpyxl")

    # For logging purposes: saves the match between the columns
    placed = ", ".join(f"{k}={index_to_col(i)}" for k, i in cfg.columns.items())
    log.info("Matching loaded: %d data rows from row %d | placement: %s", len(df), cfg.first_data_row, placed)

    if df.empty:
        raise ValueError(f"No data rows found in the sheet from row {cfg.first_data_row}")

    # Check amount of columns
    need = max(cfg.columns.values())
    if df.shape[1] <= need:
        raise ValueError(f"Sheet has {df.shape[1]} column(s) (A..{index_to_col(df.shape[1] - 1)}) but the "
                         f"placement needs column {index_to_col(need)} - check matching.columns")

    # Retrieve only the needed data, empty / placeholder cells become None
    df = df.iloc[:, [cfg.columns[k] for k in COLUMN_KEYS]].copy()
    df.columns = list(COLUMN_KEYS)
    df = df.apply(lambda col: col.map(lambda v: clean_cell(v, cfg.ignore_values)))

    # If there are cells to fill with the previous value (name in merged cells will need to be filed for example)
    if cfg.ffill_layers:
        df[["src_layer", "tgt_layer"]] = df[["src_layer", "tgt_layer"]].ffill()

    # Collects the transform fields data of each pair of source and target layer together
    # Ex: {src_layer_lower: {tgt_layer: [(src_f, tgt_f), ...]}}
    layer_map: dict = defaultdict(list)
    # Reads every row
    for row in df.itertuples(index=False):
        # If crucial data is missing in the row
        if not row.src_layer or not row.tgt_layer:
            continue

        # Adds the match to the mapping dict
        src_name = row.src_layer.lower()
        if src_name not in layer_map:
            layer_map[src_name] = {}

        tgt_name = row.tgt_layer.lower()
        if  tgt_name not in layer_map.get(src_name, {}):
            layer_map[src_name][tgt_name] = []

        # Collect unique source-target field mappings
        field_pair = (row.src_field, row.tgt_field)
        if field_pair  not in layer_map[src_name].get(tgt_name, {}):
            layer_map[src_name][tgt_name].append(field_pair)

    # Got no data to match
    if not layer_map:
        raise ValueError("Matching table has no usable layer rows - check sheet / first_data_row / columns.")

    log.info("Matching parsed: %d source layers, %d layer pairs, %d field mappings",
             len(layer_map),
             sum(len(v) for v in layer_map.values()),
             sum(len(e) for v in layer_map.values() for e in v.values()))    # Return the matching criteria
    return layer_map


def read_template(template: Path) -> dict:
    """-> {layer_name_lower: {"name", "geometry_type", "crs", "fields", "dtypes"}}"""
    layers = {}
    # Get information on each layer
    for name, _ in pyogrio.list_layers(template):
        info = pyogrio.read_info(template, layer=name)
        layers[name.lower()] = {
            "name": name, "geometry_type": info.get("geometry_type"), "crs": info.get("crs"),
            "fields": list(info["fields"]), "dtypes": list(info["dtypes"]),
        }
    if not layers:
        raise ValueError("Template GDB contains no layers.")

    log.info("Template layers (%d): %s", len(layers), [v["name"] for v in layers.values()])
    return layers


def discover_sources(source: Path, exclude: Path | None = None) -> list[Path]:
    exclude = exclude.resolve() if exclude else None
    # Find the files to convert, if file is a directory will look for all the files to convert
    if source.suffix.lower() == ".gdb" or Path(source).is_file():
        found = [source]
    else:
        found = []
        for root, dirs, files in os.walk(source):
            # Looking for files in directories
            for d in list(dirs):
                if d.lower().endswith(".gdb"):
                    dirs.remove(d)  # never descend into a GDB
                    # skips the output GDB, so the new GDB is never read as a source
                    if exclude is None or (Path(root) / d).resolve() != exclude:
                        found.append(Path(root) / d)
            # If file is relevant (has geographic data) will add it to the list
            found += [Path(root) / f for f in files if Path(f).suffix.lower() in SOURCE_EXTENSIONS]

    if not found:
        raise FileNotFoundError(f"No supported source data found under {source}")
    log.info("Found %d source dataset(s)", len(found))
    return sorted(found)


# --------------------------------------------------------------------------- #
# One source layer -> one target layer
# --------------------------------------------------------------------------- #
def convert_pair(src, src_name: str, fields: list, tgt: dict, out_gdb: Path,
                 assume_crs: str | None, report: Report) -> None:
    name = tgt["name"]
    has_geom = tgt["geometry_type"] is not None
    tgt_fields = {f.lower(): (f, d) for f, d in zip(tgt["fields"], tgt["dtypes"])}

    # value checks (field exists + types match, anything may become a string)
    valid = validate_field_mappings(src, tgt_fields, fields, name, report)
    log.info("  [%s] %d/%d field mappings valid", name, len(valid), len(fields))
    attrs = build_attribute_table(src, valid, name, report)

    # geometry checks
    if has_geom:
        if not isinstance(src, gpd.GeoDataFrame):
            raise ValueError("target has geometry but source is a table")
        check_geometry_compatibility(src, tgt["geometry_type"])
        gdf = gpd.GeoDataFrame(attrs, geometry=src.geometry.values, crs=src.crs)
        gdf = check_crs_and_reproject(gdf, tgt["crs"], assume_crs, name, report)
        to_write = fix_geometries(gdf, tgt["geometry_type"], name, report)
        log.info("  [%s] dtypes: %s", name, dict(to_write.dtypes))
    else:
        to_write = attrs

    if to_write.empty:
        report.warning(f"[{name}] nothing left to write after checks")
        return

    # write + verify
    before = int(pyogrio.read_info(out_gdb, layer=name)["features"])
    pyogrio.write_dataframe(to_write, out_gdb, layer=name, driver="OpenFileGDB", append=True)
    after = int(pyogrio.read_info(out_gdb, layer=name)["features"])
    if after - before != len(to_write):
        report.error(f"[{name}] count mismatch: wrote {len(to_write)}, layer grew by {after - before}")
    else:
        report.success(f"{src_name} -> {name}: {len(to_write)} features (layer total {after})",
                       layer=name, n_features=len(to_write))


def drop_unused_layers(gdb: Path, used: set[str], report: Report) -> None:
    """Delete every layer of the output GDB that received no features."""
    try:
        import fiona
    except ImportError:
        report.warning("unused layers were NOT deleted: fiona is not installed (pip install fiona)")
        return

    for name in fiona.listlayers(str(gdb)):
        if name not in used:
            fiona.remove(str(gdb), driver="OpenFileGDB", layer=name)
            log.info("Removed unused layer: %s", name)

# --------------------------------------------------------------------------- #
# Main flow
# --------------------------------------------------------------------------- #
def convert(cfg: Config, report: Report) -> None:

    def ensure_output() -> None:
        nonlocal out_ready
        if out_ready:
            return
        if cfg.output.exists():
            shutil.rmtree(cfg.output)
        shutil.copytree(cfg.template, cfg.output)
        out_ready = True
        log.info("Template copied to new GDB: %s", cfg.output)

    # Dict of the relevant layers and the pairs of fields
    layer_map = read_matching(cfg)
    # Dict of each layer in the template and it's information
    template_layers = read_template(cfg.template)
    # List of files to convert
    sources = discover_sources(cfg.source, exclude=cfg.output)

    out_ready = False  # the new GDB is created lazily, only when there is something to convert
    seen_src_layers = set()

    for path in sources:
        # Finds all the layers in this file/gdb
        try:
            layers = [n for n, _ in pyogrio.list_layers(path)]
        except Exception as exc:  # noqa: BLE001
            report.error(f"cannot open {path}", exc)
            continue
        log.info("Source %s | layers: %s", path.name, layers)

        for lyr in layers:
            key = lyr.lower()
            label = f"{path.name}:{lyr}"

            # STEP 1 - is there a match in the Excel?
            if key not in layer_map.keys() or not layer_map.get(key):
                report.skip(f"{path.name} - no match in Excel for {lyr}")
                continue
            else:
                seen_src_layers.add(lyr)

            # STEP 2 - are there entities to convert?
            try:
                src = pyogrio.read_dataframe(path, layer=lyr)
            except Exception as exc:  # noqa: BLE001
                report.error(f"{label} - failed reading", exc)
                continue
            if src.empty:
                report.skip(f"{label} - matched, but the layer has no entities")
                continue

            # STEP 3 - does the relevant target layer exist in the template?
            # STEP 4 - copy template to a new GDB (once) and convert
            for tgt_name, fields in layer_map[key].items():
                tgt = template_layers.get(tgt_name)
                if not tgt:
                    report.error(f"{label} - target layer '{tgt_name}' does not exist in the template")
                    continue

                ensure_output()  # creates the new GDB on the first valid target only
                log.info("Converting %s -> %s: %d entities", label, tgt["name"], len(src))
                try:
                    convert_pair(src, lyr, fields, tgt, cfg.output, cfg.assume_crs, report)
                except Exception as exc:  # noqa: BLE001
                    report.error(f"{label} -> {tgt['name']} failed", exc)
    # Remove the template layers that got no data
    if out_ready:
        drop_unused_layers(cfg.output, set(report.written), report)


def main() -> int:
    # Set the config path (first argument, or config.yaml next to this script)
    config_path = Path(os.path.join(os.path.dirname(__file__), "config.yaml"))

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