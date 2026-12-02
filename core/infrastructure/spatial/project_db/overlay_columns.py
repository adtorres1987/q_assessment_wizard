# -*- coding: utf-8 -*-
"""Registry of the source-layer attributes carried into overlay tables.

Each overlay output table copies the attributes of the target layer and of
every assessment layer, renamed ``{layer_table}_{field}`` (see
``naming.attribute_column``). The ``overlay_columns`` table records, per
output table and column, which layer and original field it came from and
whether that layer was the target or an assessment layer. Readers use it
instead of guessing from the prefix (a layer may be called ``t`` or share a
prefix with another one).
"""

ROLE_TARGET = 'target'
ROLE_ASSESSMENT = 'assessment'

CREATE_OVERLAY_COLUMNS = """
    CREATE TABLE IF NOT EXISTS overlay_columns (
        table_name  TEXT NOT NULL,
        column_name TEXT NOT NULL,
        position    INTEGER NOT NULL,
        role        TEXT NOT NULL,      -- 'target' | 'assessment'
        layer_name  TEXT NOT NULL,      -- source SpatiaLite table
        field_name  TEXT NOT NULL,      -- original (migrated) field name
        PRIMARY KEY (table_name, column_name)
    )
"""


class OverlayColumnsMixin:
    """Read/write the overlay attribute registry of the project database."""

    def register_overlay_columns(self, table_name, columns):
        """Replace the registry rows of *table_name*.

        Args:
            columns: [{'column', 'role', 'layer', 'field'}] in table order.
        """
        cursor = self.connection.cursor()
        cursor.execute("DELETE FROM overlay_columns WHERE table_name = ?", (table_name,))
        cursor.executemany(
            "INSERT INTO overlay_columns "
            "(table_name, column_name, position, role, layer_name, field_name) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [(table_name, c['column'], i, c['role'], c['layer'], c['field'])
             for i, c in enumerate(columns)],
        )
        self.connection.commit()
        cursor.close()

    def get_overlay_columns(self, table_name, role=None):
        """Registry rows of *table_name* (optionally one role), in table order."""
        sql = ("SELECT column_name, role, layer_name, field_name FROM overlay_columns "
               "WHERE table_name = ?")
        params = [table_name]
        if role:
            sql += " AND role = ?"
            params.append(role)
        rows = self.connection.execute(sql + " ORDER BY position", params).fetchall()
        return [{'column': r[0], 'role': r[1], 'layer': r[2], 'field': r[3]} for r in rows]

    def _forget_overlay_columns(self, table_name):
        """Drop the registry rows of a table that is being dropped."""
        self.connection.execute("DELETE FROM overlay_columns WHERE table_name = ?", (table_name,))
