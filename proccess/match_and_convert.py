#!/usr/bin/env python3
"""
match_and_convert.py - Matching-driven conversion into a template File Geodatabase.

Modules:  logger.py (logging + report)   validations.py (value + geometry checks)   handle_config.py (YAML config)
Config :  a YAML file holds ALL inputs and the PLACEMENT (column position) of the Excel fields.
Entry  :  main.py loads the config and calls `convert`.

Flow, for every source dataset found:
    1. Is there a match for it in the Excel?            no  -> log + skip
    2. Are there entities (features) to convert?        no  -> log + skip
    3. Does the relevant target layer exist in the template?   no -> log issue + skip
    4. Copy the template to a new GDB (once, on first need) and convert/append.
    5. Log every issue and every success; remove the template layers that got no data.

Dependencies (open source): pip install geopandas pyogrio shapely pyproj pandas openpyxl pyyaml fiona
"""
from __future__ import annotations

import os
import shutil
from collections import defaultdict
from pathlib import Path

import geopandas as gpd
import pandas as pd
import pyogrio
from openpyxl.utils import get_column_letter

from config.handle_config import COLUMN_KEYS, Config
from proccess.logger import Report, get_logger
from proccess.validations import (build_attribute_table, check_crs_and_reproject, check_geometry_compatibility,
                                  clean_cell, fix_geometries, validate_field_mappings)

SOURCE_EXTENSIONS = {".shp", ".gpkg", ".geojson", ".json", ".fgb"}
log = get_logger()


def read_matching(cfg: Config) -> dict:
    """Read the matching Excel into a dict.
    Columns are located by POSITION (cfg.columns), never by header text.

    Returns:
        {source layer name lowered: {target layer name lowered: [(source field, target field), ...]}}
    """

    # Reading the matching table
    df = pd.read_excel(cfg.matching, sheet_name=cfg.sheet, header=None,
                       skiprows=cfg.first_data_row - 1, dtype=str, engine="openpyxl")

    # For logging purposes: saves the match between the columns
    placed = ", ".join(f"{k}={get_column_letter(i + 1)}" for k, i in cfg.columns.items())
    log.info("Matching loaded: %d data rows from row %d | placement: %s", len(df), cfg.first_data_row, placed)

    if df.empty:
        raise ValueError(f"No data rows found in the sheet from row {cfg.first_data_row}")

    # Check amount of columns
    need = max(cfg.columns.values())
    if df.shape[1] <= need:
        raise ValueError(f"Sheet has {df.shape[1]} column(s) (A..{get_column_letter(df.shape[1])}) but the "
                         f"placement needs column {get_column_letter(need + 1)} - check matching.columns")

    # Retrieve only the needed data, empty / placeholder cells become None
    df = df.iloc[:, [cfg.columns[k] for k in COLUMN_KEYS]].copy()
    df.columns = list(COLUMN_KEYS)
    df = df.apply(lambda col: col.map(lambda v: clean_cell(v, cfg.ignore_values)))

    # If there are cells to fill with the previous value (name in merged cells will need to be filled for example)
    if cfg.ffill_layers:
        df[["src_layer", "tgt_layer"]] = df[["src_layer", "tgt_layer"]].ffill()

    # Collects the transform fields data of each pair of source and target layer together
    # Ex: {src_layer_lower: {tgt_layer_lower: [(src_f, tgt_f), ...]}}
    layer_map: dict = defaultdict(lambda: defaultdict(list))
    # Reads every row
    for row in df.itertuples(index=False):
        # If crucial data is missing in the row
        if not row.src_layer or not row.tgt_layer:
            continue

        # Adds the match to the mapping dict (the entries are created on first use)
        fields = layer_map[row.src_layer.lower()][row.tgt_layer.lower()]

        # Collect unique source-target field mappings
        field_pair = (row.src_field, row.tgt_field)
        if row.src_field and row.tgt_field and field_pair not in fields:
            fields.append(field_pair)

    # Got no data to match
    if not layer_map:
        raise ValueError("Matching table has no usable layer rows - check sheet / first_data_row / columns.")

    layer_map = {src: dict(targets) for src, targets in layer_map.items()}  # plain dicts: no accidental new keys
    log.info("Matching parsed: %d source layers, %d layer pairs, %d field mappings",
             len(layer_map),
             sum(len(v) for v in layer_map.values()),
             sum(len(e) for v in layer_map.values() for e in v.values()))
    # Return the matching criteria
    return layer_map


def read_template(template: Path) -> dict:
    """Read the structure of every layer in the template GDB.

    Returns:
        {layer name lower: {"name": layer name, "geometry_type":.., "crs":..., "fields":[], "dtypes":[]}}
    """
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
    """Finds the datasets to convert. Source may be a single file, a .gdb,
        or a directory searched recursively for .gdb folders and files with a supported extension.
        Excluding the output GDB, is never returned as a source.

        Return:
             List of paths of the sources
    """
    exclude = exclude.resolve() if exclude else None
    # Find the files to convert, if file is a directory will look for all the files to convert
    if source.suffix.lower() == ".gdb" or source.is_file():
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


def convert_pair(src, src_name: str, fields: list, tgt: dict, out_gdb: Path,
                 assume_crs: str | None, report: Report) -> None:
    """Convert one source layer into one target layer and append it to the output GDB.

    Args:
        src: the source layer (GeoDataFrame, or a plain DataFrame for a table).
        src_name: source layer name, for messages.
        fields: List of matching fields, from function read_matching
                [(source_field, target_field), ...].
        tgt: template layer info (see read_template).
        out_gdb: the output GDB.
        assume_crs: CRS to assume for a source that has none.
        report: the run report.

    Returns:
        None, Fills the output gdb with the converted data.
    """
    name = tgt["name"]
    has_geom = tgt["geometry_type"] is not None
    tgt_fields = {f.lower(): (f, d) for f, d in zip(tgt["fields"], tgt["dtypes"])}

    # Value checks (field exists + types match, anything may become a string)
    valid = validate_field_mappings(src, tgt_fields, fields, name, report)
    log.info("  [%s] %d/%d field mappings valid", name, len(valid), len(fields))
    attrs = build_attribute_table(src, valid, name, report)

    # Geometry checks
    if has_geom:
        if not isinstance(src, gpd.GeoDataFrame):
            raise ValueError("target has geometry but source is a table")
        check_geometry_compatibility(src, tgt["geometry_type"])
        gdf = gpd.GeoDataFrame(attrs, geometry=src.geometry.values, crs=src.crs)
        gdf = check_crs_and_reproject(gdf, tgt["crs"], assume_crs, name, report)
        to_write = fix_geometries(gdf, tgt["geometry_type"], name, report)
    else:
        to_write = attrs

    if to_write.empty:
        report.warning(f"[{name}] nothing left to write after checks")
        return

    # Write + verify (the layer must grow by exactly the number of rows written)
    before = int(pyogrio.read_info(out_gdb, layer=name)["features"])
    pyogrio.write_dataframe(to_write, out_gdb, layer=name, driver="OpenFileGDB", append=True)
    after = int(pyogrio.read_info(out_gdb, layer=name)["features"])
    if after - before != len(to_write):
        report.error(f"[{name}] count mismatch: wrote {len(to_write)}, layer grew by {after - before}")
    else:
        report.success(f"{src_name} -> {name}: {len(to_write)} features (layer total {after})",
                       layer=name, n_features=len(to_write))


def create_output_gdb(template: Path, output: Path) -> None:
    """Copy the template to a new GDB at `output` (an existing one is replaced)."""
    if output.exists():
        shutil.rmtree(output)
    shutil.copytree(template, output)
    log.info("Template copied to new GDB: %s", output)


def drop_unused_layers(gdb: Path, used: set[str], report: Report) -> None:
    """Delete every layer of the output GDB that received no features.
        A failure is reported but never aborts the run: the output is still valid,
            just with extra empty layers.
    """
    try:
        import fiona
        for name in fiona.listlayers(str(gdb)):
            if name not in used:
                fiona.remove(str(gdb), driver="OpenFileGDB", layer=name)
                log.info("Removed unused layer: %s", name)
    except ImportError:
        report.warning("unused layers were NOT deleted: fiona is not installed (pip install fiona)")
    except Exception as exc:  # noqa: BLE001
        report.error("could not delete the unused layers", exc)


# Main flow
def convert(cfg: Config, report: Report) -> None:
    """Run the whole conversion.
        Finds the right match between the source and the target, creates an output GDB and convert into it.
        Will try to delete any unsued layers in thr output from the template.
    Args:
        cfg: Config object with the given data.
        report: Report object.

    Returns:
        None, Fills the output gdb with the converted data.
        """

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

            # STEP 1 - Finding the relevant match
            if key not in layer_map:
                report.skip(f"{label} - no match in Excel")
                continue
            seen_src_layers.add(key)

            # STEP 2 - Getting the entities to convert
            try:
                src = pyogrio.read_dataframe(path, layer=lyr)
            except Exception as exc:  # noqa: BLE001
                report.error(f"{label} - failed reading", exc)
                continue
            if src.empty:
                report.skip(f"{label} - matched, but the layer has no entities")
                continue

            # STEP 3 - Finds the needed template and convert into it
            for tgt_name, fields in layer_map[key].items():
                tgt = template_layers.get(tgt_name)
                if not tgt:
                    report.error(f"{label} - target layer '{tgt_name}' does not exist in the template")
                    continue

                # creates the new GDB on the first valid target only
                if not out_ready:
                    create_output_gdb(cfg.template, cfg.output)
                    out_ready = True

                log.info("Converting %s -> %s: %d entities", label, tgt["name"], len(src))
                try:
                    convert_pair(src, lyr, fields, tgt, cfg.output, cfg.assume_crs, report)
                except Exception as exc:  # noqa: BLE001
                    report.error(f"{label} -> {tgt['name']} failed", exc)

    # Remove the template layers that got no data
    if out_ready:
        drop_unused_layers(cfg.output, set(report.written), report)