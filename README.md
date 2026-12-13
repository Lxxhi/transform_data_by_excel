# Purpose
Converts GIS source data (shapefile / GeoPackage / GeoJSON / FlatGeobuf / .gdb) into the structure of a template
File Geodatabase. Layers and fields are matched **only** from the Excel matching table - no names in the code.

## Run
    pip install geopandas pyogrio shapely pyproj pandas openpyxl pyyaml fiona
    python main.py                      # uses config/config.yaml
    python main.py path/to/other.yaml   # or any other config
Exit code: 0 = ok, 1 = finished with errors, 2 = config error. A log (`<output>.log`) is written next to the output.

## Project layout
    main.py                      entry point
    config/config.yaml           ALL inputs + options (see the comments inside)
    config/handle_config.py      loads and validates the YAML
    process/match_and_convert.py the conversion flow
    process/validations.py       value, geometry, CRS and output checks
    process/logger.py            logging + run report

## What is checked
- Every source is reprojected to `options.target_crs` (default EPSG:2039) and must fall inside the Israel extent.
- Geometries are repaired, forced to the target family / Z / multi-part type; multipart -> single parts are split.
- Values are cast to the template field types one by one; values that do not fit become NULL and are counted.
- Text longer than the template field is truncated; required fields, domains and subtypes are checked (warnings).
- The output is built in `<output>_tmp.gdb`, verified (geometry type, CRS, fields, validity) and only then replaces
  the real output.
- Reported: unmapped source fields, Excel rows that cannot be used, Excel source layers found in no file.
