"""
validations.py - value (attribute) checks and geometry checks used by the conversion.

Excel cell cleaning, field-mapping validation (incl. type match), building the attributes
Geometry-type compatibility, CRS / reprojection, validity repair
Rules of the template (text length, required fields, domains) and the check of the written output
"""
from __future__ import annotations

from pathlib import Path

import geopandas as gpd
import numpy as np
import pandas as pd
import pyogrio
import shapely
from pyproj import CRS
from pyproj.transformer import TransformerGroup

from process.logger import Report

# Rough extent of the Israel TM Grid (EPSG:2039) in metres: (min_x, min_y, max_x, max_y).
# Only a sanity check: data far outside it nearly always has a wrong (or wrongly assumed) CRS.
ISRAEL_TM_BOUNDS = (0, 300_000, 350_000, 900_000)
# The EPSG code that ISRAEL_TM_BOUNDS is written for: the extent check runs only when the target CRS is this one.
# Change both together to check another country / CRS (set to None inorder to turn the extent check off).
EXTENT_CHECK_EPSG = 2039
# Fields the geodatabase maintains by itself: never "required" from the mapping
SYSTEM_FIELDS = {"objectid", "fid", "shape", "globalid", "shape_length", "shape_area"}
# System fields that must not be NULL in the written output
FILLED_BY_GDB = {"globalid", "shape_length", "shape_area"}


def clean_cell(value, ignore: set[str]) -> str | None:
    """Strip an Excel cell; return None for empty / ignored placeholder values."""
    if value is None or (isinstance(value, float) and np.isnan(value)):
        return None
    s = str(value).strip()
    return None if s.lower() in ignore else s


def kind(dtype) -> str:
    """dtype -> int / float / datetime / bool / string (object and anything else count as string)."""
    d = str(dtype).lower()
    if d.startswith(("int", "uint")):
        return "int"
    if d.startswith("float"):
        return "float"
    if d.startswith("datetime"):
        return "datetime"
    if d.startswith("bool"):
        return "bool"
    return "string"


def compare_types(src_kind: str, tgt_kind: str) -> bool:
    """Can a source field type (from `kind`) be written into a target field type (from `kind`)?

    True  - the values are copied or converted; the ones that do not fit become NULL later, in cast_series.
            This includes text -> int / float, which may not work for every value (the caller warns).
    False - date <-> number / bool: can never be converted in a meaningful way (the mapping is skipped).
    """
    # A date can only come from text (which may hold a date), or go to text, or stay a date
    if "datetime" in (src_kind, tgt_kind):
        return src_kind == tgt_kind or "string" in (src_kind, tgt_kind)
    # Every other combination is allowed
    return True


def validate_field_mappings(src: pd.DataFrame, tgt_fields: dict, pairs: list[tuple[str, str]],
                            tgt_name: str, report: Report) -> list[tuple[str, str, str]]:
    """
    Keeps the only mappings where the source field exists in the source, the target field exists
    in the template (case-insensitive) and the types can be converted (date <-> number cannot).
    A different but convertible type is NOT skipped: the values are cast one by one later,
    and the ones that do not fit become NULL (reported). Skipped mappings are reported as warnings.

    Args:
        src: the source layer.
        tgt_fields: {lower_name: (real_name, dtype)} of the template layer.
        pairs: [(source_field, target_field), ...] from the Excel.
        tgt_name: target layer name, for messages.
        report: report object for logging

    Returns:
        [(src_col, tgt_field, tgt_dtype), ...] using the real (correctly cased) names.
    """
    src_lookup = {c.lower(): c for c in src.columns}
    valid = []
    for sf, tf in pairs:
        # Source field not exists
        if sf.lower() not in src_lookup:
            report.warning(f"[{tgt_name}] source field '{sf}' not found in source layer - mapping skipped")
            continue
        # Target field not exists
        if tf.lower() not in tgt_fields:
            report.warning(f"[{tgt_name}] target field '{tf}' not found in template - mapping skipped")
            continue
        # Validates convertion fields type
        src_col = src_lookup[sf.lower()]
        real_tf, dtype = tgt_fields[tf.lower()]
        src_kind, tgt_kind = kind(src[src_col].dtype), kind(dtype)
        if not compare_types(src_kind, tgt_kind):
            report.warning(f"[{tgt_name}] type mismatch {src_col} ({src[src_col].dtype}) -> "
                           f"{real_tf} ({dtype}) - mapping skipped")
            continue
        if src_kind == "string" and tgt_kind in ("int", "float"):
            # Allowed, but text is not always a number: the values that are not become NULL in cast_series
            report.warning(f"[{tgt_name}] {src_col} (text) -> {real_tf} ({dtype}): text into a number "
                           f"might not work for every value (the ones that fail become NULL)")
        elif src_kind != tgt_kind and tgt_kind != "string" and (src_kind, tgt_kind) != ("int", "float"):
            report.log.info("[%s] %s (%s) -> %s (%s): types differ, values are cast (failed ones become NULL)",
                            tgt_name, src_col, src[src_col].dtype, real_tf, dtype)
        valid.append((src_col, real_tf, str(dtype)))
    return valid


def cast_series(s: pd.Series, dtype: str, tgt_name: str, field: str, report: Report) -> pd.Series:
    """Cast a column to the template dtype, value by value.
    Anything to text always works. For numbers / dates the conversion is tried and the values that
    do not fit (text that is not a number, 3.7 into an integer field, a number outside the integer
    range...) become NULL; they are counted in report.values_lost and reported as one warning.

    Arg:
        s: the series to convert
        dtype: the wanted type for the field
        tgt_name: the target layer name, for looging
        field: the field's name, for logging
        report: The report object
    Returns:
        The converted series
    """
    k = kind(dtype)

    # TEXT target: every value can be written as text, only the empty values stay empty
    if k == "string":
        return s.map(lambda v: None if pd.isna(v) else str(v))

    # DATE target: errors="coerce" turns a value that is not a date into NaT instead of raising an error
    if k == "datetime":
        out = pd.to_datetime(s, errors="coerce")
    else:
        # NUMBER / BOOL targets: first read everything as a float number (text that is not a number becomes NaN).
        # Float is the common starting point also because an integer column holding nulls is read as float.
        num_input = s
        if kind(s.dtype) == "string":
            # TEXT source: tidy the text first so " 12 " and "12,5" (a single decimal comma) are read as numbers.
            # (a text like "1,234" is read as 1.234: with one comma the decimal comma is assumed)
            num_input = s.astype("string").str.strip().str.replace(r"^(-?\d*),(\d+)$", r"\1.\2", regex=True)
        num = pd.to_numeric(num_input, errors="coerce").astype("float64")
        if k == "float":
            out = num.astype(dtype)
        elif k == "int":
            # An integer field accepts only whole numbers (3.0 yes, 3.7 no) inside the range of its size
            info = np.iinfo(dtype)
            whole_and_in_range = (num % 1 == 0) & (num >= info.min) & (num <= info.max)
            out = num.where(whole_and_in_range).astype("Int64")  # "Int64" keeps the nulls
        else:  # bool: only 0 / 1 / True / False are accepted
            out = num.where(num.isin([0, 1])).astype("boolean")

    # A value that was filled before the conversion but is empty now was lost in the conversion
    # (values that were already empty are not counted)
    lost = int((out.isna() & s.notna()).sum())
    if lost:
        report.warning(f"[{tgt_name}] {field}: {lost} value(s) could not be converted to {dtype} (set to NULL)")
        report.values_lost += lost
    return out

def build_attribute_table(src: pd.DataFrame, valid_field_mapping: list[tuple[str, str, str]],
                          tgt_name: str, report: Report) -> pd.DataFrame:
    """Apply the validated mappings: rename + cast.
        Several sources -> one target fills nulls in order.

        Args:
            src: the original dataframe
            valid_field_mapping: list of the matched fields
            tgt_name: the target layer name, for logging
            report: the report object

        Returns:
            The final attribute table for the target layer
    """
    out = pd.DataFrame(index=src.index)
    for sf, tf, dtype in valid_field_mapping:
        series = cast_series(src[sf], dtype, tgt_name, tf, report)
        if tf in out.columns:
            report.warning(f"[{tgt_name}] target field '{tf}' fed by several source fields (nulls filled in order)")
            series = out[tf].combine_first(series)
        out[tf] = series
    return out


def check_encoding(src: pd.DataFrame, label: str, report: Report) -> None:
    """Warn when the text looks wrongly decoded. Hebrew shapefiles are often cp1255, and when the
    encoding is guessed wrong the Hebrew letters turn into runs of accented Latin letters or
    into the Unicode 'replacement character'. Nothing is changed, the fix is options.encoding."""
    suspicious = [c for c in src.select_dtypes(include="object").columns
                  if src[c].astype(str).str.contains(r"\ufffd|[\u00e0-\u00fa]{3,}", regex=True).any()]
    if suspicious:
        report.warning(f"{label} - text in {suspicious} looks wrongly decoded "
                       f"(Hebrew data? try options.encoding: cp1255)")



def check_template_rules(attrs: pd.DataFrame, tgt: dict, report: Report) -> pd.DataFrame:
    """Apply the rules the template layer carries but GDAL does not enforce when writing.
    (read from the template by read_inputs.read_template_rules; empty when they could not be read)

    - text longer than the target field length: truncated + warning
    - required (non-nullable) fields that are NULL or not mapped: warning
    - values that are not in a coded-value domain / subtype of the target field: warning
    Only the text truncation changes data. Values are never translated or invented.

    Args:
        attrs: the table that is about to be written (attribute columns, may also hold the geometry).
        tgt: the template layer info, holding the rules in "lengths", "required" and "domains".
        report: the report object.
    Returns:
        The same table (with the long texts truncated).
    """
    name = tgt["name"]
    # Field names in the rules come from the template, the table's names are matched case-insensitively
    cols = {c.lower(): c for c in attrs.columns}

    # RULE 1 - text length: cut every text to the length of the target field
    for field, limit in tgt["lengths"].items():
        col = cols.get(field.lower())
        if col is not None:  # a field that was not mapped has nothing to cut
            too_long = attrs[col].str.len() > limit
            if too_long.any():
                report.warning(f"[{name}] {col}: {int(too_long.sum())} text value(s) longer than "
                               f"{limit} characters (truncated)")
                attrs[col] = attrs[col].str.slice(0, limit)

    # RULE 2 - required fields: only reported, a missing value cannot be invented
    for field in tgt["required"]:
        col = cols.get(field.lower())
        # a required field that is not mapped at all is NULL in every feature
        nulls = len(attrs) if col is None else int(attrs[col].isna().sum())
        if nulls:
            how = "not mapped" if col is None else "NULL"
            report.warning(f"[{name}] required field '{field}' is {how} in {nulls} feature(s)")

    # RULE 3 - domains / subtypes: values must be one of the allowed codes, only reported (never translated)
    for field, codes in tgt["domains"].items():
        col = cols.get(field.lower())
        if col is not None:
            # compared as text, because the codes were read from the XML as text
            values = attrs[col].dropna().astype(str)
            bad = values[~values.isin(codes)]
            if len(bad):
                report.warning(f"[{name}] {col}: {len(bad)} value(s) are not valid domain / subtype codes, "
                               f"e.g. {sorted(set(bad))[:3]}")
    return attrs


def align_to_template(df: pd.DataFrame, tgt: dict) -> pd.DataFrame:
    """Give the table exactly the template's fields, in the template's order (+ the geometry).

    Needed because appending to an existing layer can fill the fields by POSITION and not by name:
    with the columns in the Excel order the values could land in the wrong fields.
    Template fields that got no data are added as empty (NULL) columns of the right type.

    Args:
        df: the table that is about to be written (DataFrame, or GeoDataFrame for a layer with geometry).
        tgt: the template layer info (uses "fields" and "dtypes").
    Returns:
        A new table with the template's fields in the template's order, and the same geometry.
    """
    # The type of the NULL column that stands in for a field without data
    # (an "empty" column must still have the field's type, or the writer would not accept it)
    empty_types = {"int": "Int64", "float": "float64", "datetime": "datetime64[ns]", "bool": "boolean"}

    out = {}
    # Walk over the TEMPLATE fields: this fixes both the order and the set of columns
    for field, dtype in zip(tgt["fields"], tgt["dtypes"]):
        if field in df.columns:
            out[field] = df[field]  # a mapped field: keep its values
        else:
            # an unmapped field: all NULL (text fields use the default 'object' type)
            out[field] = pd.Series(None, index=df.index, dtype=empty_types.get(kind(dtype), object))

    # The geometry is not a template "field": it is carried over untouched
    if isinstance(df, gpd.GeoDataFrame):
        return gpd.GeoDataFrame(out, geometry=df.geometry.values, crs=df.crs, index=df.index)
    return pd.DataFrame(out, index=df.index)


def geom_family(geometry_type: str | None) -> tuple[str | None, bool, bool]:
    """ Finds information about the given geometry type

    Args:
        geometry_type: the geometry type

    Returns:
        Tuple with (family, is_multi, has_z)
        The family is 'point', 'line' or 'polygon' (None when unknown).
        Example: 'MultiPolygon Z' -> ('polygon', True, True)
    """
    if not geometry_type:
        return None, False, False
    g = geometry_type.upper().replace(" ", "")
    if "POINT" in g:
        family = "point"
    elif "LINE" in g or "CURVE" in g:
        family = "line"
    elif "POLYGON" in g or "SURFACE" in g:
        family = "polygon"
    else:
        family = None
    return family, g.startswith("MULTI"), g.endswith(("Z", "ZM"))


def flatten_geom(geom) -> list:
    """Return the simple geometries inside `geom` as one flat list, however deeply nested.

    Example: GeometryCollection[ MultiPoint[a, b], Line ]  ->  [a, b, Line]
    (shapely.make_valid can return such nested collections for broken polygons).
    """
    if geom is None or geom.is_empty:
        return []
    if not hasattr(geom, "geoms"):  # Point, LineString, Polygon... hold no sub-geometries
        return [geom]
    parts = []
    for sub_geom in geom.geoms:  # MultiXxx and GeometryCollection hold sub-geometries
        parts.extend(flatten_geom(sub_geom))
    return parts


def coerce_geometry(g, family: str, multi: bool, z: bool) -> list:
    """Repair a geometry and convert it to the target geometry family.

    Keeps only the parts of the target family and sets Z / 2D.
    Returns a list:
        - multi target  -> one combined multi geometry
        - single target -> one geometry per part (the caller turns each into its own feature)
        - empty list    -> nothing usable (empty geometry, or no part of the target family)
    """
    if g is None or g.is_empty:
        return []
    if not g.is_valid:
        g = shapely.make_valid(g)

    # Keep the simple parts of the target family: the family name is part of the type name
    # ('point' in 'Point', 'line' in 'LineString' / 'LinearRing', 'polygon' in 'Polygon')
    parts = [p for p in flatten_geom(g) if family in p.geom_type.lower()]
    if not parts:
        return []

    # multi target: combine all the parts into ONE geometry; single target: keep the parts separate
    if multi:
        if family == "point":
            parts = [shapely.geometry.MultiPoint(parts)]
        elif family == "line":
            parts = [shapely.geometry.MultiLineString(parts)]
        else:
            parts = [shapely.geometry.MultiPolygon(parts)]
    return [shapely.force_3d(p) if z else shapely.force_2d(p) for p in parts]


def check_geometry_compatibility(src: gpd.GeoDataFrame, tgt_geometry_type: str) -> None:
    """Raise ValueError if the source holds no geometry of the target's family (point / line / polygon).

    Only the geometry TYPES are compared (a fast, vectorized check), e.g. {'Point', 'MultiPoint'} -> point.
    """
    family, _, _ = geom_family(tgt_geometry_type)
    if family is None:
        raise ValueError(f"unsupported target geometry type '{tgt_geometry_type}'")

    src_types = set(src.geom_type.dropna())
    if "GeometryCollection" in src_types:
        return  # may hold anything, coerce_geometry decides feature by feature
    if not any(family in t.lower() for t in src_types):  # 'point' in 'MultiPoint', 'line' in 'LineString'...
        raise ValueError(f"source geometries ({sorted(src_types)}) are not compatible "
                         f"with target type '{tgt_geometry_type}'")


def same_crs(a, b) -> bool:
    """True when two CRS definitions are the same CRS. The same CRS written as different WKT
    flavors does not always compare equal, so when the direct comparison fails the EPSG codes are compared."""
    a, b = CRS.from_user_input(a), CRS.from_user_input(b)
    if a.equals(b, ignore_axis_order=True):
        return True
    return a.to_epsg() is not None and a.to_epsg() == b.to_epsg()


def check_bounds(gdf: gpd.GeoDataFrame, tgt_name: str, report: Report) -> None:
    """Check that the (already reprojected) features lie inside the extent ISRAEL_TM_BOUNDS.
    All outside -> ValueError (almost surely a wrong source CRS, e.g. WGS84 data assumed to be ITM).
    Some outside -> warning with the count.

    Args:
        gdf: the layer, already in the target CRS.
        tgt_name: the target layer name, for messages.
        report: the report object.
    """
    # Features without a geometry have no bounds (NaN): they are left out of the check
    bounds = gdf[gdf.geometry.notna() & ~gdf.geometry.is_empty].bounds
    if bounds.empty:
        return

    # A feature is "inside" only when its WHOLE bounding box is inside the extent
    min_x, min_y, max_x, max_y = ISRAEL_TM_BOUNDS
    inside = (bounds.minx >= min_x) & (bounds.maxx <= max_x) & (bounds.miny >= min_y) & (bounds.maxy <= max_y)
    outside = int((~inside).sum())

    # Everything outside = the whole layer is in another CRS (stop). Only some = stray features (warn).
    if outside == len(bounds):
        raise ValueError("all features are outside the expected extent after reprojection - "
                         "wrong source CRS? (check the .prj or options.assume_crs)")
    if outside:
        report.warning(f"[{tgt_name}] {outside} feature(s) lie outside the expected extent")

def check_crs_and_reproject(gdf: gpd.GeoDataFrame, target_crs: str, assume_crs: str | None,
                            tgt_name: str, report: Report) -> gpd.GeoDataFrame:
    """Make sure the source has a CRS (or assume one), reproject to the TARGET CRS from the config
    (EPSG:2039 by default, whatever the template says) and check the result lies in Israel."""
    tgt_crs = CRS.from_user_input(target_crs)
    if gdf.crs is None:
        if not assume_crs:
            raise ValueError("source has no CRS (set options.assume_crs in the config)")
        report.warning(f"[{tgt_name}] source has no CRS - assuming {assume_crs}")
        gdf = gdf.set_crs(assume_crs)

    if not same_crs(gdf.crs, tgt_crs):
        # Log which transformation is used, and warn when a better one needs grid files that are missing
        group = TransformerGroup(gdf.crs, tgt_crs, always_xy=True)
        used = group.transformers[0].description if group.transformers else "unknown"
        report.log.info("[%s] reprojecting %s -> %s | transformation: %s",
                        tgt_name, gdf.crs.to_string(), tgt_crs.to_string(), used)
        if not group.best_available:
            report.warning(f"[{tgt_name}] the most accurate transformation needs grid files that are not "
                           f"installed - a less accurate one is used")
        gdf = gdf.to_crs(tgt_crs)

    if tgt_crs.to_epsg() == EXTENT_CHECK_EPSG:  # the extent check is written for Israel TM only
        check_bounds(gdf, tgt_name, report)
    return gdf


def fix_geometries(gdf: gpd.GeoDataFrame, tgt_geometry_type: str, tgt_name: str,
                   report: Report) -> gpd.GeoDataFrame:
    """Repair invalid geometries and coerce them to the target type.

    - Features with no usable geometry are dropped.
    - Multipart features going into a single-part layer are split into one feature per part
      (the attributes are copied to every part).
    The net change in feature count is added to report.difference_in_features.
    """
    family, multi, z = geom_family(tgt_geometry_type)
    parts = pd.Series([coerce_geometry(g, family, multi, z) for g in gdf.geometry], index=gdf.index)

    # One row per part (empty lists explode to NaN and are removed)
    # (done on a plain DataFrame, then rebuilt, so the geometry column always has the geometry dtype)
    rows = pd.DataFrame(gdf.drop(columns=gdf.geometry.name)).assign(_geom=parts).explode("_geom")
    rows = rows[rows["_geom"].notna()].reset_index(drop=True)
    result = gpd.GeoDataFrame(rows.drop(columns="_geom"), geometry=list(rows["_geom"]), crs=gdf.crs)

    dropped = int((parts.map(len) == 0).sum())
    split = int((parts.map(len) > 1).sum())
    if dropped:
        report.warning(f"[{tgt_name}] dropped {dropped} feature(s): empty / wrong geometry type")
    if split:
        report.warning(f"[{tgt_name}] split {split} multipart feature(s) into single parts "
                       f"(attributes copied to each part)")
    report.difference_in_features += len(result) - len(gdf)
    return result


def verify_output_layer(gdb: Path, tgt: dict, target_crs: str, report: Report) -> None:
    """Re-open a written layer and check it against the template and the target CRS:
    geometry type, CRS, field names, geometry validity and the fields the geodatabase fills itself
    (GlobalID, Shape_Length, Shape_Area). Problems are reported, nothing is changed.

    Args:
        gdb: the output GDB (the temporary one, before it is published).
        tgt: the template layer info (see read_inputs.read_template).
        target_crs: the CRS the layer must have.
        report: the report object.
    """
    name = tgt["name"]
    has_geom = tgt["geometry_type"] is not None
    # Cheap checks first: they only read the layer's header (no features are loaded)
    info = pyogrio.read_info(gdb, layer=name)

    # CHECK 1 - geometry type: the layer must still be what the template defines
    if info.get("geometry_type") != tgt["geometry_type"]:
        report.error(f"[{name}] output geometry type is {info.get('geometry_type')}, "
                     f"template has {tgt['geometry_type']}")

    # CHECK 2 - CRS: the written layer must really be in the target CRS (tables have no CRS)
    if has_geom:
        if info.get("crs") is None:
            report.warning(f"[{name}] the output layer has no CRS defined (the template layer has none)")
        elif not same_crs(info["crs"], target_crs):
            report.error(f"[{name}] output CRS is {info['crs']}, expected {target_crs}")

    # CHECK 3 - fields: same names as the template (the order and case do not matter)
    if {f.lower() for f in info["fields"]} != {f.lower() for f in tgt["fields"]}:
        report.error(f"[{name}] output fields differ from the template fields")

    # The next checks need the real data, so the layer is read back from the GDB
    data = pyogrio.read_dataframe(gdb, layer=name)

    # CHECK 4 - geometry validity: the values that were stored (not the ones in memory) must be valid
    if has_geom:
        geoms = data.geometry[data.geometry.notna()]  # a missing geometry is not "invalid"
        invalid = int((~geoms.is_valid).sum())
        if invalid:
            report.error(f"[{name}] {invalid} invalid geometry/ies in the written layer")

    # CHECK 5 - system fields: GlobalID / Shape_Length / Shape_Area are expected to be filled by the writer
    for col in data.columns:
        if col.lower() in FILLED_BY_GDB and data[col].isna().any():
            report.warning(f"[{name}] {col} has NULL values in the output - fill it in ArcGIS Pro "
                           f"(Calculate Geometry Attributes / Add Global IDs)")
    report.log.info("VERIFY [%s] geometry type, CRS, fields, validity checked (%d features)", name, len(data))
