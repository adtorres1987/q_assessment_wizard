# -*- coding: utf-8 -*-
"""
OperationRunner — executes spatial SQL operations against a SpatialRepository.
"""

from qgis.core import QgsVectorLayer, QgsProject

from ...domain.rules.naming import OVERLAY_COLUMNS, attribute_column
from .project_db.overlay_columns import ROLE_TARGET, ROLE_ASSESSMENT

# Columns of a migrated base-layer table that are not attributes.
_BASE_LAYER_COLUMNS = {'id', 'geom'}


class OperationRunner:
    """Executes spatial operations against a SpatialRepository."""

    def __init__(self, repository):
        self._repo = repository

    def cumulative_step(self, prev_table, assessment_table, output_table,
                        is_first_step=True):
        """Execute one cumulative overlay step.

        Source attributes are carried along (F-03): the first step copies the
        target layer's attributes, every step adds the assessment layer's.
        Columns are named ``{layer_table}_{field}`` (naming.attribute_column).

        Returns:
            dict: {'count': rows written to output_table,
                   'attributes': [{'column', 'role', 'layer', 'field'}] —
                   the attribute columns this step added (the target's on the
                   first step, then the assessment layer's), in table order}
        """
        carried, added, attributes = self._plan_attribute_columns(
            prev_table, assessment_table, is_first_step
        )
        query = self._build_cumulative_step_query(
            prev_table, assessment_table, output_table, is_first_step,
            carried=carried, added=added,
        )
        conn = self._repo.project_manager.connection

        if self._repo.table_exists(output_table):
            self._repo.drop_table(output_table)

        conn.execute(query)
        conn.commit()

        cursor = conn.cursor()
        cursor.execute(f"SELECT COUNT(*) FROM {output_table}")
        count = cursor.fetchone()[0]

        cursor.execute(
            "SELECT srid FROM geometry_columns "
            "WHERE f_table_name=? AND f_geometry_column='geom'",
            (prev_table,)
        )
        row = cursor.fetchone()
        srid = row[0] if row else 4326
        cursor.close()

        # RecoverGeometryColumn() reports failure by returning 0 (it does not
        # raise), so check its result before falling back to the next type.
        registered = False
        for try_type in ['MULTIPOLYGON', 'POLYGON', 'GEOMETRY']:
            try:
                ok = conn.execute(
                    f"SELECT RecoverGeometryColumn("
                    f"'{output_table}', 'geom', {srid}, '{try_type}', 'XY')"
                ).fetchone()[0]
                conn.commit()
            except Exception:
                continue
            if ok == 1:
                registered = True
                break
        if not registered:
            raise RuntimeError(
                f"Could not register geometry for cumulative step '{output_table}'"
            )
        return {'count': count, 'attributes': attributes}

    def _columns_of(self, table):
        rows = self._repo.project_manager.connection.execute(
            f'PRAGMA table_info("{table}")').fetchall()
        return [r[1] for r in rows]

    def _plan_attribute_columns(self, prev_table, assessment_table, is_first_step):
        """Decide which attribute columns a step reads and how it names them.

        Returns:
            (carried, added, attributes):
              carried    [(source column in prev_table, output name)]
              added      [(source column in assessment_table, output name)]
              attributes registry rows for the columns new in this step
        """
        fixed = {c.lower() for c in OVERLAY_COLUMNS}
        carried, attributes = [], []
        if is_first_step:
            taken = set()
            for field in self._columns_of(prev_table):
                if field.lower() in _BASE_LAYER_COLUMNS:
                    continue
                name = attribute_column(prev_table, field, taken)
                carried.append((field, name))
                attributes.append({'column': name, 'role': ROLE_TARGET,
                                   'layer': prev_table, 'field': field})
        else:
            # Previous step output: its attribute columns keep their names.
            carried = [(c, c) for c in self._columns_of(prev_table) if c.lower() not in fixed]
            taken = {c.lower() for _, c in carried}

        added = []
        for field in self._columns_of(assessment_table):
            if field.lower() in _BASE_LAYER_COLUMNS:
                continue
            name = attribute_column(assessment_table, field, taken)
            added.append((field, name))
            attributes.append({'column': name, 'role': ROLE_ASSESSMENT,
                               'layer': assessment_table, 'field': field})
        return carried, added, attributes

    def create_qgis_layer(self, table_name, layer_name, group_name=None):
        """Load a SpatiaLite table as a QGIS vector layer and add it to the map."""
        if not layer_name:
            layer_name = table_name

        uri = (f"dbname='{self._repo.project_manager.db_path}' "
               f"table='{table_name}' (geom)")
        layer = QgsVectorLayer(uri, layer_name, "spatialite")

        if not layer.isValid():
            raise Exception(f"Failed to create QGIS layer from table '{table_name}'")

        if group_name:
            group = self._resolve_group(group_name)
            QgsProject.instance().addMapLayer(layer, False)
            group.addLayer(layer)
        else:
            QgsProject.instance().addMapLayer(layer)

        return layer

    def _resolve_group(self, group_path):
        root = QgsProject.instance().layerTreeRoot()
        parent = root
        for part in group_path.split('/'):
            parent = self._find_or_create_group(parent, part)
        return parent

    @staticmethod
    def _find_or_create_group(parent, name):
        group = parent.findGroup(name)
        if not group:
            group = parent.addGroup(name)
        return group

    @staticmethod
    def _build_cumulative_step_query(prev_table, assessment_table, output_table,
                                      is_first_step=True, carried=(), added=()):
        """SQL for one cumulative overlay step.

        Rows: one 'intersect' fragment per (a, b) pair with a positive-area
        polygonal intersection, plus one 'no_overlap' row (the whole of *a*)
        for every *a* that has none. The two branches share the same
        ``_OVERLAPS`` condition, so every input row lands in exactly one of
        them — including features that only touch an assessment polygon
        along an edge.

        The non-intersected remainder is not stored as geometry; instead every
        row carries ``source_area``, the area of the ORIGINAL target feature
        (computed in the first step, carried over in later steps), from which
        the results queries derive coverage (see result_queries.py).

        *carried* / *added* are ``(source column, output name)`` pairs: the
        attributes read from *a* (prev_table) and from *b* (assessment_table).
        'no_overlap' rows have no *b*, so its attributes are NULL there.
        """
        if is_first_step:
            intersect_id = "a.id AS input_id"
            noop_id      = "a.id AS input_id, NULL AS identity_id"
            source_area  = "Area(a.geom) AS source_area"
        else:
            intersect_id = "a.input_id"
            noop_id      = "a.input_id, a.identity_id"
            source_area  = "a.source_area"

        overlaps = OperationRunner._OVERLAPS
        q = OperationRunner._quote
        a_cols = "".join(f",\n            a.{q(src)} AS {q(out)}" for src, out in carried)
        b_cols = "".join(f",\n            b.{q(src)} AS {q(out)}" for src, out in added)
        b_null = "".join(f",\n            NULL AS {q(out)}" for _, out in added)
        return f"""
        CREATE TABLE {output_table} AS
        SELECT
            {intersect_id},
            b.rowid AS identity_id,
            CastToMultiPolygon(Intersection(a.geom, b.geom)) AS geom,
            'intersect' AS split_type,
            Area(Intersection(a.geom, b.geom))      AS shape_area,
            Perimeter(Intersection(a.geom, b.geom)) AS shape_length,
            {source_area}{a_cols}{b_cols}
        FROM {prev_table} a
        JOIN {assessment_table} b ON {overlaps}

        UNION ALL

        SELECT
            {noop_id},
            CastToMultiPolygon(a.geom) AS geom,
            'no_overlap' AS split_type,
            Area(a.geom)      AS shape_area,
            Perimeter(a.geom) AS shape_length,
            {source_area}{a_cols}{b_null}
        FROM {prev_table} a
        WHERE NOT EXISTS (
            SELECT 1 FROM {assessment_table} b WHERE {overlaps}
        )
        """

    @staticmethod
    def _quote(name):
        return '"' + name.replace('"', '""') + '"'

    # a and b share a positive-area polygonal intersection.
    _OVERLAPS = """Intersects(a.geom, b.geom)
          AND IsValid(a.geom)
          AND IsValid(b.geom)
          AND GeometryType(Intersection(a.geom, b.geom)) IN ('POLYGON','MULTIPOLYGON')
          AND Area(Intersection(a.geom, b.geom)) > 0"""
