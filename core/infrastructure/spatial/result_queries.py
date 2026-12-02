# -*- coding: utf-8 -*-
"""
Read-only queries over cumulative-overlay output tables.

An overlay table (``{project}__{assessment}__v{n}``) holds one row per
fragment, with ``input_id`` (feature of the target layer), ``split_type``
('intersect' | 'no_overlap') and ``shape_area``. These helpers aggregate it
per target feature for the results grid and the comparison histogram.

Coverage per target feature (tables with ``source_area``, written since F-02):

    total_area      = source_area (area of the original target feature)
    intersect_area  = area of the UNION of its 'intersect' fragments, capped at
                      total_area (overlapping assessment polygons are not
                      double counted)
    no_overlap_area = total_area - intersect_area
    coverage_pct    = intersect_area * 100 / total_area

Older tables (no ``source_area`` column) only stored the intersection, so they
keep the previous sum-of-fragments formulas, whose coverage is 0 % or 100 %.

Since F-03 the grid also lists the target layer's attributes (one value per
target feature), taken from the project's ``overlay_columns`` registry.

All functions take an open sqlite3 connection to the project SpatiaLite DB.

Raises:
    LookupError: the table does not exist.
    ValueError:  the table is not an overlay output (missing columns) or an
                 unknown field was requested.
"""

from ...domain.rules import coverage

_GEOMETRY_COLUMNS = {"geom", "geometry"}
_REQUIRED_COLUMNS = {"input_id", "split_type", "shape_area"}

_SUM_INTERSECT = "SUM(CASE WHEN split_type='intersect' THEN shape_area ELSE 0 END)"
_SUM_NO_OVERLAP = "SUM(CASE WHEN split_type='no_overlap' THEN shape_area ELSE 0 END)"


def _area_expressions(has_source_area):
    """(total, intersect, no_overlap) SQL aggregates per target feature."""
    if not has_source_area:                     # tables written before F-02
        return "SUM(shape_area)", _SUM_INTERSECT, _SUM_NO_OVERLAP
    total = "MAX(source_area)"
    covered = ("COALESCE(Area(GUnion(CASE WHEN split_type='intersect' "
               "THEN geom END)), 0)")
    intersect = f"MIN({covered}, {total})"
    return total, intersect, f"MAX({total} - {intersect}, 0)"


def _field_expressions(has_source_area):
    """Per-target-feature aggregates available to the histogram."""
    total, intersect, no_overlap = _area_expressions(has_source_area)
    return {
        "coverage_pct":    f"{intersect} * 100.0 / NULLIF({total}, 0)",
        "total_area":      total,
        "intersect_area":  intersect,
        "no_overlap_area": no_overlap,
        "fragments":       "COUNT(*)",
    }


FIELD_EXPRESSIONS = _field_expressions(True)
NUMERIC_FIELDS = list(FIELD_EXPRESSIONS)


def _quote(name):
    return '"' + name.replace('"', '""') + '"'


def table_columns(conn, table):
    """Return the table's non-geometry column names, in table order."""
    rows = conn.execute(f"PRAGMA table_info({_quote(table)})").fetchall()
    if not rows:
        raise LookupError(f"Table '{table}' not found in the project database.")
    return [r[1] for r in rows if r[1].lower() not in _GEOMETRY_COLUMNS]


def _require_overlay(conn, table):
    columns = table_columns(conn, table)
    missing = _REQUIRED_COLUMNS - {c.lower() for c in columns}
    if missing:
        raise ValueError(
            f"Table '{table}' is not an overlay result "
            f"(missing columns: {', '.join(sorted(missing))})."
        )
    return columns


def _has_source_area(columns):
    return "source_area" in {c.lower() for c in columns}


def target_attribute_columns(conn, table):
    """Columns of *table* that hold target-layer attributes (registry order).

    Empty for tables written before F-03 or DBs without the registry.
    """
    has_registry = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='overlay_columns'"
    ).fetchone()
    if not has_registry:
        return []
    present = {c.lower() for c in table_columns(conn, table)}
    rows = conn.execute(
        "SELECT column_name FROM overlay_columns "
        "WHERE table_name = ? AND role = 'target' ORDER BY position", (table,)
    ).fetchall()
    return [r[0] for r in rows if r[0].lower() in present]


def coverage_summary(conn, table):
    """Aggregate an overlay table per target feature.

    Columns: input_id, fragments, total_area, intersect_area, no_overlap_area,
    coverage_pct, coverage_class — plus mcda_score (sum of the fragment
    scores) when the table has been scored with MCDA, then the target layer's
    attributes (F-03), constant per target feature.

    Returns:
        tuple: (columns: list[str], rows: list[tuple]) sorted by coverage desc.
    """
    columns = _require_overlay(conn, table)
    score_col = next((c for c in columns if c.lower() == "mcda_score"), None)

    total, intersect, no_overlap = _area_expressions(_has_source_area(columns))
    pct = f"{intersect} * 100.0 / NULLIF({total}, 0)"
    select = [
        "input_id",
        "COUNT(*) AS fragments",
        f"ROUND({total}, 2) AS total_area",
        f"ROUND({intersect}, 2) AS intersect_area",
        f"ROUND({no_overlap}, 2) AS no_overlap_area",
        f"ROUND({pct}, 1) AS coverage_pct",
        # Same thresholds/labels as core.domain.rules.coverage.coverage_class
        f"""CASE
                WHEN {total} = 0 OR {total} IS NULL THEN '{coverage.CLASS_NO_DATA}'
                WHEN {pct} >= {coverage.HIGH_MIN_PCT} THEN '{coverage.CLASS_HIGH}'
                WHEN {pct} >= {coverage.MEDIUM_MIN_PCT} THEN '{coverage.CLASS_MEDIUM}'
                WHEN {intersect} > 0 THEN '{coverage.CLASS_LOW}'
                ELSE '{coverage.CLASS_NONE}'
            END AS coverage_class""",
    ]
    out_columns = ["input_id", "fragments", "total_area", "intersect_area",
                   "no_overlap_area", "coverage_pct", "coverage_class"]
    if score_col:
        select.append(f"ROUND(SUM({_quote(score_col)}), 6) AS mcda_score")
        out_columns.append("mcda_score")
    for col in target_attribute_columns(conn, table):
        select.append(f"MAX({_quote(col)}) AS {_quote(col)}")
        out_columns.append(col)

    rows = conn.execute(
        f"SELECT {', '.join(select)} FROM {_quote(table)} "
        f"GROUP BY input_id ORDER BY coverage_pct DESC"
    ).fetchall()
    return out_columns, [tuple(r) for r in rows]


def coverage_values(conn, table, field):
    """Return one aggregated value per target feature for *field*."""
    if field not in FIELD_EXPRESSIONS:
        raise ValueError(
            f"Unknown field '{field}'. Available: {', '.join(NUMERIC_FIELDS)}"
        )
    expression = _field_expressions(_has_source_area(_require_overlay(conn, table)))[field]
    rows = conn.execute(
        f"SELECT {expression} FROM {_quote(table)} GROUP BY input_id"
    ).fetchall()
    return [r[0] for r in rows if r[0] is not None]
