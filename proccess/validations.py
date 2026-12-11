"""
gdb_checks.py - value (attribute) checks and geometry checks used by the conversion.

Sections
    1. VALUE CHECKS     : Excel cell cleaning, field-mapping validation (incl. type match), building the attributes
    2. GEOMETRY CHECKS  : geometry-type compatibility, CRS / reprojection, validity repair
"""
from __future__ import annotations

import geopandas as gpd
import numpy as np
import pandas as pd
import shapely
from pyproj import CRS

from logger import Report

# =========================================================================== #
# 1. VALUE CHECKS
# =========================================================================== #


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
    Keep only mappings where the source field exists in the source, the target field exists
    in the template (case-insensitive) and the field types match (converting into a string is allowed).
    Returns [(src_col, tgt_field, tgt_dtype), ...].

    tgt_fields: {lower_name: (real_name, dtype)}
    """
    src_lookup = {c.lower(): c for c in src.columns}
    valid = []
    for sf, tf in pairs:
        if sf.lower() not in src_lookup:
            report.warning(f"[{tgt_name}] source field '{sf}' not found in source layer - mapping skipped")
            continue
        if tf.lower() not in tgt_fields:
            report.warning(f"[{tgt_name}] target field '{tf}' not found in template - mapping skipped")
            continue
        src_col = src_lookup[sf.lower()]
        real_tf, dtype = tgt_fields[tf.lower()]
        if not types_match(kind(src[src_col].dtype), kind(dtype)):
            report.warning(f"[{tgt_name}] type mismatch {src_col} ({src[src_col].dtype}) -> "
                           f"{real_tf} ({dtype}) - mapping skipped")
            continue
        valid.append((src_col, real_tf, str(dtype)))
    return valid


def cast_series(s: pd.Series, dtype: str, tgt_name: str, field: str, report: Report) -> pd.Series:
    """Cast to the template dtype (types were already checked, so this is string conversion or widening)."""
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


def build_attribute_table(src: pd.DataFrame, valid: list[tuple[str, str, str]],
                          tgt_name: str, report: Report) -> pd.DataFrame:
    """Apply the validated mappings: rename + cast. Several sources -> one target fills nulls in order."""
    out = pd.DataFrame(index=src.index)
    for sf, tf, dtype in valid:
        series = cast_series(src[sf], dtype, tgt_name, tf, report)
        if tf in out.columns:
            report.warning(f"[{tgt_name}] target field '{tf}' fed by several source fields (nulls filled in order)")
            series = out[tf].combine_first(series)
        out[tf] = series
    return out


# =========================================================================== #
# 2. GEOMETRY CHECKS
# =========================================================================== #
_DIM = {"Point": 0, "LineString": 1, "LinearRing": 1, "Polygon": 2}
_MULTI_BUILDER = {0: shapely.multipoints, 1: shapely.multilinestrings, 2: shapely.multipolygons}


def geom_family(geometry_type: str | None):
    """Template geometry type string -> (dimension 0/1/2 or None, is_multi, has_z)."""
    if not geometry_type:
        return None, False, False
    g = geometry_type.upper().replace(" ", "")
    dim = (0 if "POINT" in g else 1 if ("LINE" in g or "CURVE" in g)
           else 2 if ("POLYGON" in g or "SURFACE" in g) else None)
    return dim, g.startswith("MULTI"), g.endswith(("Z", "ZM"))

#todo: ??
def _flatten(g):
    """Yield simple (non-multi, non-collection) geometries."""
    if g is None or g.is_empty:
        return
    if g.geom_type.startswith("Multi") or g.geom_type == "GeometryCollection":
        for part in g.geoms:
            yield from _flatten(part)
    else:
        yield g


def coerce_geometry(g, dim: int, multi: bool, z: bool) -> list:
    """Repair validity, keep parts matching the target dimension, set Z/2D.
    Returns a list: one multi geometry for a multi target, or one geometry per part for a single target
    (the caller explodes the list into separate features). Empty list = nothing usable."""
    if g is None or g.is_empty:
        return []
    if not g.is_valid:
        g = shapely.make_valid(g)
    parts = [p for p in _flatten(g) if _DIM.get(p.geom_type) == dim]
    if not parts:
        return []
    #todo:??
    out = [_MULTI_BUILDER[dim](parts)] if multi else parts
    return [shapely.force_3d(p) if z else shapely.force_2d(p) for p in out]

def check_geometry_compatibility(src: gpd.GeoDataFrame, tgt_geometry_type: str) -> None:
    """Raise ValueError if the source holds no geometry of the target's dimension."""
    dim, _, _ = geom_family(tgt_geometry_type)
    if dim is None:
        raise ValueError(f"unsupported target geometry type '{tgt_geometry_type}'")
    #todo: fix
    src_dims = {_DIM.get(p.geom_type) for g in src.geometry.dropna() for p in _flatten(g)}
    if dim not in src_dims:
        raise ValueError(f"source geometries ({sorted(set(src.geom_type.dropna()))}) are not compatible "
                         f"with target type '{tgt_geometry_type}'")


def check_crs_and_reproject(gdf: gpd.GeoDataFrame, tgt_crs_def, assume_crs: str | None,
                            tgt_name: str, report: Report) -> gpd.GeoDataFrame:
    """Make sure the source has a CRS and reproject to the template CRS when they differ."""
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
    """Repair invalid geometries, coerce to the target type, drop what cannot be converted."""
    dim, multi, z = geom_family(tgt_geometry_type)
    parts = pd.Series([coerce_geometry(g, dim, multi, z) for g in gdf.geometry], index=gdf.index)

    dropped = int((parts.str.len() == 0).sum())
    split = int((parts.str.len() > 1).sum())
    if dropped:
        report.warning(f"[{tgt_name}] dropped {dropped} feature(s): empty / wrong geometry type")
        report.dropped_features += dropped
    if split:
        report.warning(f"[{tgt_name}] split {split} multipart feature(s) into single parts "
                       f"(attributes copied to each part)")

    # One row per part (empty lists explode to NaN and are removed)
    # (done on a plain DataFrame, then rebuilt, so the geometry column always has the geometry dtype)
    rows = pd.DataFrame(gdf.drop(columns=gdf.geometry.name)).assign(_geom=parts).explode("_geom")
    rows = rows[rows["_geom"].notna()].reset_index(drop=True)
    return gpd.GeoDataFrame(rows.drop(columns="_geom"), geometry=list(rows["_geom"]), crs=gdf.crs)