"""
validations.py - value (attribute) checks and geometry checks used by the conversion.

Excel cell cleaning, field-mapping validation (incl. type match), building the attributes
Geometry-type compatibility, CRS / reprojection, validity repair
"""
from __future__ import annotations

import geopandas as gpd
import numpy as np
import pandas as pd
import shapely
from pyproj import CRS

from proccess.logger import Report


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


def types_match(src_kind: str, tgt_kind: str) -> bool:
    """Same type, or anything -> string, or int -> float (lossless widening)."""
    return src_kind == tgt_kind or tgt_kind == "string" or (src_kind, tgt_kind) == ("int", "float")


def validate_field_mappings(src: pd.DataFrame, tgt_fields: dict, pairs: list[tuple[str, str]],
                            tgt_name: str, report: Report) -> list[tuple[str, str, str]]:
    """
    Keeps the only mappings where the source field exists in the source, the target field exists
    in the template (case-insensitive) and the field types match (converting into a string is allowed).
    Skipped mappings are reported as warnings.

    Args:
        src: the source layer.
        tgt_fields: {lower_name: (real_name, dtype)} of the template layer.
        pairs: [(source_field, target_field), ...] from the Excel.
        tgt_name: target layer name, for messages.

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
        if not types_match(kind(src[src_col].dtype), kind(dtype)):
            report.warning(f"[{tgt_name}] type mismatch {src_col} ({src[src_col].dtype}) -> "
                           f"{real_tf} ({dtype}) - mapping skipped")
            continue
        valid.append((src_col, real_tf, str(dtype)))
    return valid


def cast_series(s: pd.Series, dtype: str, tgt_name: str, field: str, report: Report) -> pd.Series:
    """Cast a column to the template dtype (types were already checked,
        so this is string conversion or widening).
    Integers outside the target's range become NULL and are counted in report.values_lost.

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
    if k == "string":
        return s.map(lambda v: None if pd.isna(v) else str(v))
    if k == "float":
        return s.astype(dtype)
    if k == "int":
        s = s.astype("Int64")
        info = np.iinfo(dtype)
        out_of_range = (s < info.min) | (s > info.max)
        lost = int(out_of_range.sum())
        if lost:
            report.warning(f"[{tgt_name}] {field}: {lost} value(s) out of range for {dtype} (set to NULL)")
            report.values_lost += lost
            s = s.mask(out_of_range)
    return s  # datetime / bool: same type, nothing to do


def build_attribute_table(src: pd.DataFrame, valid_field_mappig: list[tuple[str, str, str]],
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
    for sf, tf, dtype in valid_field_mappig:
        series = cast_series(src[sf], dtype, tgt_name, tf, report)
        if tf in out.columns:
            report.warning(f"[{tgt_name}] target field '{tf}' fed by several source fields (nulls filled in order)")
            series = out[tf].combine_first(series)
        out[tf] = series
    return out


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

    Only the geometry TYPES are compared (a fast, vectorised check), e.g. {'Point', 'MultiPoint'} -> point.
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


def check_crs_and_reproject(gdf: gpd.GeoDataFrame, tgt_crs_def, assume_crs: str | None,
                            tgt_name: str, report: Report) -> gpd.GeoDataFrame:
    """Make sure the source has a CRS (or assume one) and reproject to the template CRS when they differ."""
    tgt_crs = CRS.from_user_input(tgt_crs_def) if tgt_crs_def else None
    if gdf.crs is None:
        if assume_crs:
            report.warning(f"[{tgt_name}] source has no CRS - assuming {assume_crs}")
            gdf = gdf.set_crs(assume_crs)
        elif tgt_crs is not None:
            raise ValueError("source has no CRS (set options.assume_crs in the config)")
    if tgt_crs is None:
        report.warning(f"[{tgt_name}] template layer has no CRS - no reprojection done")
    elif gdf.crs is not None and not gdf.crs.equals(tgt_crs):
        report.log.info("[%s] reprojecting %s -> %s", tgt_name, gdf.crs.to_string(), tgt_crs.to_string())
        gdf = gdf.to_crs(tgt_crs)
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