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
    4. Copy the template to a TEMPORARY GDB (once, on first need) and convert/append.
    5. Log every issue and every success; remove the template layers that got no data.
    6. Verify what was written, then replace the real output with the temporary GDB.

Dependencies (open source): pip install geopandas pyogrio shapely pyproj pandas openpyxl pyyaml fiona
"""
from __future__ import annotations

import os
import shutil
import xml.etree.ElementTree as ET
from collections import defaultdict
from pathlib import Path

import geopandas as gpd
import pandas as pd
import pyogrio
from openpyxl.utils import get_column_letter

from config.handle_config import COLUMN_KEYS, Config
from process.logger import Report, get_logger
from process.validations import (SYSTEM_FIELDS, align_to_template, build_attribute_table, check_crs_and_reproject,
                                 check_encoding, check_geometry_compatibility, check_template_rules, clean_cell,
                                 fix_geometries, validate_field_mappings, verify_output_layer)

SOURCE_EXTENSIONS = {".shp", ".gpkg", ".geojson", ".json", ".fgb", ".dbf", ".csv"}
log = get_logger()


def read_matching(cfg: Config, report: Report) -> dict:
    """Read the matching Excel into a dict.
    Columns are located by POSITION (cfg.columns), never by header text.
    Rows that cannot be used are reported as warnings (with their Excel row number).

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

    # Retrieve only the needed data
    df = df.iloc[:, [cfg.columns[k] for k in COLUMN_KEYS]].copy()
    df.columns = list(COLUMN_KEYS)

    # If there are cells to fill with the previous value (name in merged cells will need to be filled for example)
    # Done BEFORE the cleaning, so only really blank cells are filled - a placeholder like '-' is never replaced
    if cfg.ffill_layers:
        df[["src_layer", "tgt_layer"]] = df[["src_layer", "tgt_layer"]].ffill()

    # Empty / placeholder cells become None
    df = df.apply(lambda col: col.map(lambda v: clean_cell(v, cfg.ignore_values)))
    # (apply turns None back into NaN, and NaN is "truthy" - the checks below need a real None)
    df = df.astype(object).where(df.notna(), None)

    # Collects the transform fields data of each pair of source and target layer together
    # Ex: {src_layer_lower: {tgt_layer_lower: [(src_f, tgt_f), ...]}}
    layer_map: dict = defaultdict(lambda: defaultdict(list))
    # Reads every row (row.Index counts from the first data row)
    for row in df.itertuples():
        excel_row = cfg.first_data_row + row.Index

        # If crucial data is missing in the row
        if not row.src_layer or not row.tgt_layer:
            # A row with some content but no layer pair is lost - tell the user (empty rows stay silent)
            if any((row.src_layer, row.src_field, row.tgt_layer, row.tgt_field)):
                report.warning(f"Excel row {excel_row}: source or target layer is missing - row ignored "
                               f"(merged layer cells? set matching.ffill_layers: true)")
            continue

        # Adds the match to the mapping dict (the entries are created on first use)
        fields = layer_map[row.src_layer.lower()][row.tgt_layer.lower()]

        # A field mapping needs BOTH field names
        if bool(row.src_field) != bool(row.tgt_field):
            report.warning(f"Excel row {excel_row}: only one field name is filled "
                           f"('{row.src_field}' -> '{row.tgt_field}') - field mapping ignored")
            continue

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


def read_template_rules(template: Path) -> dict:
    """Read the field rules of the template that pyogrio does not report: text length, required
    (non-nullable) fields, coded-value domains and subtype codes. They are stored as XML in the
    hidden GDB_Items table of the geodatabase.

    Returns:
        {layer name lower: {"lengths": {field: max chars}, "required": {field}, "domains": {field: {codes}}}}
        An empty dict when the metadata cannot be read: the rule checks are then skipped (logged).
    """
    try:
        items = pyogrio.read_dataframe(template, layer="GDB_Items", read_geometry=False, LIST_ALL_TABLES="YES")
        domains = {}   # domain name -> set of codes
        layers = {}    # layer name lower -> rules
        for name, xml in zip(items["Name"], items["Definition"]):
            if not xml or not name:
                continue
            root = ET.fromstring(xml)

            # A coded-value domain item
            codes = {c.findtext("Code") for c in root.iter("CodedValue")}
            if codes:
                domains[name] = codes

            # A feature class / table item: look at every field definition
            fields = list(root.iter("GPFieldInfoEx"))
            if not fields:
                continue
            rules = {"lengths": {}, "required": set(), "domains": {}, "_domain_names": {}}
            for fld in fields:
                fname = fld.findtext("Name")
                if fld.findtext("FieldType") == "esriFieldTypeString" and int(fld.findtext("Length") or 0) > 0:
                    rules["lengths"][fname] = int(fld.findtext("Length"))
                if fld.findtext("IsNullable") == "false" and fname.lower() not in SYSTEM_FIELDS:
                    rules["required"].add(fname)
                if fld.findtext("DomainName"):
                    rules["_domain_names"][fname] = fld.findtext("DomainName")
            # Subtype codes behave like a coded domain on the subtype field
            sub_field, sub_codes = root.findtext("SubtypeFieldName"), {c.text for c in root.iter("SubtypeCode")}
            if sub_field and sub_codes:
                rules["domains"][sub_field] = sub_codes
            layers[name.lower()] = rules

        # Domains can appear after the layer that uses them, so they are linked at the end
        for rules in layers.values():
            for fname, dname in rules.pop("_domain_names").items():
                if dname in domains:
                    rules["domains"][fname] = domains[dname]

        log.info("Template rules read: %d text length limit(s), %d required field(s), %d domain field(s)",
                 sum(len(r["lengths"]) for r in layers.values()), sum(len(r["required"]) for r in layers.values()),
                 sum(len(r["domains"]) for r in layers.values()))
        return layers
    except Exception as exc:  # noqa: BLE001 (optional metadata: never stop the run because of it)
        log.info("Template rules (text length / required fields / domains) not read, checks skipped: %s", exc)
        return {}


def read_template(template: Path) -> dict:
    """Read the structure of every layer in the template GDB.

    Returns:
        {layer name lower: {"name": layer name, "geometry_type":..., "crs":..., "fields":[], "dtypes":[],
                            "lengths": {}, "required": set(), "domains": {}}}
    """
    layers = {}
    rules = read_template_rules(template)
    no_rules = {"lengths": {}, "required": set(), "domains": {}}
    # Get information on each layer
    for name, _ in pyogrio.list_layers(template):
        info = pyogrio.read_info(template, layer=name)
        layers[name.lower()] = {
            "name": name, "geometry_type": info.get("geometry_type"), "crs": info.get("crs"),
            "fields": list(info["fields"]), "dtypes": list(info["dtypes"]),
            **rules.get(name.lower(), no_rules),
        }
    if not layers:
        raise ValueError("Template GDB contains no layers.")

    log.info("Template layers (%d): %s", len(layers), [v["name"] for v in layers.values()])
    return layers


def discover_sources(source: Path, exclude: list[Path] | None = None) -> list[Path]:
    """Finds the datasets to convert. Source may be a single file, a .gdb,
        or a directory searched recursively for .gdb folders and files with a supported extension.
        The paths in `exclude` (the output GDB and its temporary copy) are never returned as a source.

        Return:
             List of paths of the sources
    """
    exclude = {p.resolve() for p in (exclude or [])}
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
                    if (Path(root) / d).resolve() not in exclude:
                        found.append(Path(root) / d)
            # If file is relevant (has geographic data) will add it to the list
            found += [Path(root) / f for f in files if Path(f).suffix.lower() in SOURCE_EXTENSIONS]

    if not found:
        raise FileNotFoundError(f"No supported source data found under {source}")
    log.info("Found %d source dataset(s)", len(found))
    return sorted(found)


def convert_pair(src, src_name: str, fields: list, tgt: dict, out_gdb: Path,
                 target_crs: str, assume_crs: str | None, report: Report) -> set[str]:
    """Convert one source layer into one target layer and append it to the output GDB.

    Args:
        src: the source layer (GeoDataFrame, or a plain DataFrame for a table).
        src_name: source layer name, for messages.
        fields: List of matching fields, from function read_matching
                [(source_field, target_field), ...].
        tgt: template layer info (see read_template).
        out_gdb: the output GDB.
        target_crs: the CRS the output must have (EPSG:2039 by default).
        assume_crs: CRS to assume for a source that has none.
        report: the run report.

    Returns:
        The lower-case names of the source fields that were carried over (used to report the others).
        Fills the output gdb with the converted data.
    """
    name = tgt["name"]
    has_geom = tgt["geometry_type"] is not None
    tgt_fields = {f.lower(): (f, d) for f, d in zip(tgt["fields"], tgt["dtypes"])}

    # Value checks (field exists + types can be converted, anything may become a string)
    valid = validate_field_mappings(src, tgt_fields, fields, name, report)
    log.info("  [%s] %d/%d field mappings valid", name, len(valid), len(fields))
    if not valid:
        if fields:  # the Excel lists fields but none of them can be used: almost surely a mistake
            raise ValueError("none of the field mappings is valid - no attribute would be carried over")
        report.warning(f"[{name}] no field mappings in the Excel for this pair - only the geometry is written")
    attrs = build_attribute_table(src, valid, name, report)

    # Geometry checks
    if has_geom:
        if not isinstance(src, gpd.GeoDataFrame):
            raise ValueError("target has geometry but source is a table")
        check_geometry_compatibility(src, tgt["geometry_type"])
        gdf = gpd.GeoDataFrame(attrs, geometry=src.geometry.values, crs=src.crs)
        gdf = check_crs_and_reproject(gdf, target_crs, assume_crs, name, report)
        to_write = fix_geometries(gdf, tgt["geometry_type"], name, report)
    else:
        to_write = attrs

    if to_write.empty:
        report.warning(f"[{name}] nothing left to write after checks")
        return {sf.lower() for sf, _, _ in valid}

    # Template rules (text length, required fields, domains), checked on what is really going to be written
    to_write = check_template_rules(to_write, tgt, report)
    to_write = align_to_template(to_write, tgt)  # same fields, same order as the template layer

    # Write + verify (the layer must grow by exactly the number of rows written)
    before = int(pyogrio.read_info(out_gdb, layer=name)["features"])
    pyogrio.write_dataframe(df=to_write, path=str(out_gdb), layer=name, driver="OpenFileGDB", append=True)
    after = int(pyogrio.read_info(out_gdb, layer=name)["features"])
    if after - before != len(to_write):
        # The layer does hold data, so it is registered as used: it must not be deleted with the empty layers
        report.written[name] += after - before
        report.error(f"[{name}] count mismatch: wrote {len(to_write)}, layer grew by {after - before}")
    else:
        report.success(f"{src_name} -> {name}: {len(to_write)} features (layer total {after})",
                       layer=name, n_features=len(to_write))
    return {sf.lower() for sf, _, _ in valid}


def create_gdb(template: Path, output: Path) -> None:
    """Copy the template to a new GDB at `output` (an existing one is replaced)."""
    if output.exists():
        shutil.rmtree(output)
    shutil.copytree(template, output)
    log.info("Copied %s into: %s", template, output)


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
        Will try to delete any unused layers in the output from the template.
        The work is done in a temporary GDB that will be replaced by the real output only at the end.
    Args:
        cfg: Config object with the given data.
        report: Report object.

    Returns:
        None, Creates and fills the output gdb with the converted data.
        """

    # Dict of the relevant layers and the pairs of fields
    layer_map = read_matching(cfg, report)
    # Dict of each layer in the template and it's information
    template_layers = read_template(cfg.template)
    # The conversion is written here, next to the real output
    work_gdb = cfg.output.with_name(f"{cfg.output.stem}_tmp.gdb")
    # List of files to convert
    sources = discover_sources(cfg.source, exclude=[cfg.output, work_gdb, cfg.template])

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
                # The text encoding applies to shapefiles only (other formats are read as UTF-8 by GDAL)
                encoding = cfg.encoding if path.suffix.lower() == ".shp" else None
                src = pyogrio.read_dataframe(path, layer=lyr, encoding=encoding)
            except Exception as exc:  # noqa: BLE001
                report.error(f"{label} - failed reading", exc)
                continue
            if src.empty:
                report.skip(f"{label} - matched, but the layer has no entities")
                continue
            check_encoding(src, label, report)

            # STEP 3 - Finds the needed template and convert into it
            used_fields = set()  # source fields that reached at least one target layer
            for tgt_name, fields in layer_map[key].items():
                tgt = template_layers.get(tgt_name)
                if not tgt:
                    report.error(f"{label} - target layer '{tgt_name}' does not exist in the template")
                    continue

                # Creates the new GDB on the first valid target only
                if not out_ready:
                    create_gdb(cfg.template, work_gdb)
                    out_ready = True

                log.info("Converting %s -> %s: %d entities", label, tgt["name"], len(src))
                try:
                    used_fields |= convert_pair(src, lyr, fields, tgt, work_gdb,
                                                cfg.target_crs, cfg.assume_crs, report)
                except Exception as exc:  # noqa: BLE001
                    report.error(f"{label} -> {tgt['name']} failed", exc)

            # STEP 4 - Source attributes that did not reach any target layer are lost: say which
            geom_col = src.geometry.name if isinstance(src, gpd.GeoDataFrame) else None
            unmapped = [c for c in src.columns if c.lower() not in used_fields and c != geom_col]
            if unmapped:
                report.warning(f"{label} - source field(s) not carried to any target layer: {unmapped}")

    # Excel source layers that no source file contains (names are shown in lower case)
    for key in sorted(set(layer_map) - seen_src_layers):
        report.skip(f"Excel source layer '{key}' - no layer with this name in any source file")

    if not out_ready:
        report.error("nothing was converted: no source layer matched the Excel, or no target layer exists")
        return

    # Remove the template layers that got no data
    drop_unused_layers(work_gdb, set(report.written), report)

    # Check what was really written, then replace the real output
    for name in report.written:
        verify_output_layer(work_gdb, template_layers[name.lower()], cfg.target_crs, report)
    create_gdb(work_gdb, cfg.output)
    # Optional, removing the work gdb
    try:
        shutil.rmtree(work_gdb, ignore_errors=True)
    except Exception as err:
        pass