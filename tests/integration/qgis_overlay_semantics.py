# -*- coding: utf-8 -*-
"""Integration test (needs QGIS 4 Python): per-feature coverage of overlay outputs.

F-02 semantics: an overlay table stores only the intersection fragments (plus a
``no_overlap`` row for features with no positive-area intersection), and every
row carries ``source_area`` — the area of the original target feature. The
results grid derives from it:

    total_area      = source_area of the target feature
    intersect_area  = area of the UNION of its intersect fragments
                      (overlapping assessment polygons are not double counted)
    no_overlap_area = total_area - intersect_area
    coverage_pct    = intersect_area / total_area

Tables written before F-02 (no ``source_area`` column) keep the old formulas.

Run through tools/run_tests.sh (it sets PLUGROOT and SP to scratch dirs).
"""
import os, sys, traceback, sqlite3
SP = os.environ["SP"]
from qgis.PyQt.QtCore import QSettings, QCoreApplication
QSettings.setDefaultFormat(QSettings.Format.IniFormat)
QSettings.setPath(QSettings.Format.IniFormat, QSettings.Scope.UserScope, os.path.join(SP, "settings"))
QCoreApplication.setOrganizationName("qaw-test"); QCoreApplication.setApplicationName("qaw-test")

from qgis.core import QgsApplication, QgsProject, QgsVectorLayer, QgsFeature, QgsGeometry
app = QgsApplication([], True); app.initQgis()
sys.path.insert(0, os.environ["PLUGROOT"])
from qgis.PyQt.QtWidgets import QMessageBox
for n in ("information", "warning", "critical"):
    setattr(QMessageBox, n, staticmethod(lambda *a, **k: QMessageBox.StandardButton.Ok))
QMessageBox.question = staticmethod(lambda *a, **k: QMessageBox.StandardButton.Yes)

FAILS = []
def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name + (f"  [{detail}]" if detail else ""))
    if not cond: FAILS.append(name)
def step(name, fn):
    try:
        return fn()
    except Exception:
        print("FAIL (exception) " + name); traceback.print_exc(file=sys.stdout); FAILS.append(name)

def mk(name, polys):
    l = QgsVectorLayer("Polygon?crs=EPSG:4326&field=nombre:string", name, "memory")
    feats = []
    for i, wkt in enumerate(polys):
        f = QgsFeature(l.fields()); f.setGeometry(QgsGeometry.fromWkt(wkt)); f.setAttributes([f"{name}{i}"]); feats.append(f)
    l.dataProvider().addFeatures(feats); QgsProject.instance().addMapLayer(l); return l

def box(x0, y0, x1, y1):
    return f"POLYGON(({x0} {y0},{x1} {y0},{x1} {y1},{x0} {y1},{x0} {y0}))"

# Target features (input_id = insertion order):
#   1 A  4x4 (16)  covered by two OVERLAPPING zones → union 3x4 = 12 → 75 %
#   2 C  2x2 (4)   only shares an edge with a zone (zero-area contact) → 0 %
#   3 D  2x2 (4)   isolated → 0 %
#   4 E  2x2 (4)   half covered → 50 %
target = mk("lotes", [box(0, 0, 4, 4), box(10, 0, 12, 2), box(20, 0, 22, 2), box(30, 0, 32, 2)])
zones = mk("zonas", [box(0, 0, 2, 4), box(1, 0, 3, 4), box(12, 0, 14, 2), box(31, 0, 33, 2)])
strip = mk("franja", [box(-1, 0, 40, 1)])

from q_assessment_wizard.core.infrastructure.persistence.admin_manager import AdminManager
from q_assessment_wizard.ui.assessment_executor import AssessmentExecutor
am = AdminManager(os.path.join(os.environ["PLUGROOT"], "q_assessment_wizard")); am.connect()
pid = am.create_project("cov", "t")
ex = AssessmentExecutor("cov", am, pid)

def grid_rows(table):
    g = ex.get_results_grid(table)
    return {r[0]: dict(zip(g['columns'], r)) for r in g['rows']}

def near(a, b, tol=0.01):
    return a is not None and abs(a - b) < tol

# ── 1. one assessment layer ─────────────────────────────────────────────────
r1 = step("overlay with one layer", lambda: ex.execute_spatial_assessment("uno", target, [zones], "d"))
t1 = r1['output_tables'][0] if r1 else None
rows = step("grid (one layer)", lambda: grid_rows(t1)) or {}
check("every target feature has a row (incl. edge-only contact)", sorted(rows) == [1, 2, 3, 4], str(sorted(rows)))
expect = {1: (16, 12, 4, 75.0, 'High (>=75%)'),
          2: (4, 0, 4, 0.0, 'None (0%)'),
          3: (4, 0, 4, 0.0, 'None (0%)'),
          4: (4, 2, 2, 50.0, 'Medium (25-74%)')}
for fid, (total, inter, rest, pct, cls) in expect.items():
    r = rows.get(fid, {})
    ok = (near(r.get('total_area'), total) and near(r.get('intersect_area'), inter)
          and near(r.get('no_overlap_area'), rest) and near(r.get('coverage_pct'), pct)
          and r.get('coverage_class') == cls)
    check(f"feature {fid}: total {total}, covered {inter}, rest {rest}, {pct}% {cls}", ok, str(r))

series = step("histogram series", lambda: ex.get_comparison_series({"a": t1, "b": t1}, "coverage_pct"))
if series:
    check("histogram coverage_pct uses the same formula", sorted(round(v, 1) for v in series["a"]) == [0.0, 0.0, 50.0, 75.0], str(series["a"]))
series = step("histogram total_area", lambda: ex.get_comparison_series({"a": t1, "b": t1}, "total_area"))
if series:
    check("histogram total_area = original feature areas", sorted(round(v, 1) for v in series["a"]) == [4.0, 4.0, 4.0, 16.0], str(series["a"]))

# ── 2. two assessment layers (cumulative steps carry source_area) ─────────
r2 = step("overlay with two layers", lambda: ex.execute_spatial_assessment("dos", target, [zones, strip], "d"))
t2 = r2['output_tables'][0] if r2 else None
rows2 = step("grid (two layers)", lambda: grid_rows(t2)) or {}
check("two layers: every target feature has a row", sorted(rows2) == [1, 2, 3, 4], str(sorted(rows2)))
check("two layers: total_area is the original feature area",
      all(near(rows2.get(f, {}).get('total_area'), a) for f, a in {1: 16, 2: 4, 3: 4, 4: 4}.items()), str(rows2))
check("two layers: covered + rest = total, coverage within 0–100 %",
      all(near(r['intersect_area'] + r['no_overlap_area'], r['total_area']) and 0 <= r['coverage_pct'] <= 100
          for r in rows2.values()) and rows2, str(rows2))
check("two layers: A covered by zones ∩ strip = 3x1 → 18.75 %",
      near(rows2.get(1, {}).get('intersect_area'), 3) and near(rows2.get(1, {}).get('coverage_pct'), 18.8, 0.06), str(rows2.get(1)))

# ── 3. tables written before F-02 keep the old formulas ─────────────────────
db = am.get_project_db_path(pid)
def make_legacy():
    c = sqlite3.connect(db)
    c.execute(f'CREATE TABLE legacy_v1 AS SELECT input_id, identity_id, geom, split_type, shape_area, shape_length FROM "{t1}"')
    c.commit(); c.close()
step("legacy table (no source_area)", make_legacy)
legacy = step("grid (legacy table)", lambda: grid_rows("legacy_v1")) or {}
check("legacy: total = sum of stored fragments (16), 100 %",
      near(legacy.get(1, {}).get('total_area'), 16) and near(legacy.get(1, {}).get('coverage_pct'), 100.0), str(legacy.get(1)))

check("legacy: no attribute columns (no registry rows)",
      not any(k.startswith("lotes_") for k in legacy.get(1, {})), str(legacy.get(1)))

# ── 4. F-03: source attributes carried into the overlay tables ─────────────
def fragments(table, cols):
    c = sqlite3.connect(db)
    rows = c.execute(f'SELECT input_id, split_type, {", ".join(cols)} FROM "{table}" ORDER BY input_id, identity_id').fetchall()
    c.close(); return rows

def registry(table):
    c = sqlite3.connect(db)
    rows = c.execute("SELECT column_name, role, layer_name, field_name FROM overlay_columns "
                     "WHERE table_name = ? ORDER BY position", (table,)).fetchall()
    c.close(); return rows

cols1 = step("result columns (one layer)", lambda: ex.get_result_columns(t1)) or []
check("attributes: target and assessment columns present", {"lotes_nombre", "zonas_nombre"} <= set(cols1), str(cols1))
fr = step("read fragments", lambda: fragments(t1, ["lotes_nombre", "zonas_nombre"])) or []
check("attributes: A's two fragments keep A's name and each zone's name",
      [r for r in fr if r[0] == 1] == [(1, 'intersect', 'lotes0', 'zonas0'), (1, 'intersect', 'lotes0', 'zonas1')], str(fr))
check("attributes: no_overlap row keeps the target's, NULL for the assessment layer",
      [r for r in fr if r[0] == 2] == [(2, 'no_overlap', 'lotes1', None)], str(fr))
check("registry (one layer): target then assessment, with origin",
      registry(t1) == [("lotes_nombre", "target", "lotes", "nombre"), ("zonas_nombre", "assessment", "zonas", "nombre")],
      str(registry(t1)))
check("grid: target attribute listed per feature, assessment attributes not",
      {f: r.get("lotes_nombre") for f, r in rows.items()} == {1: 'lotes0', 2: 'lotes1', 3: 'lotes2', 4: 'lotes3'}
      and all("zonas_nombre" not in r for r in rows.values()), str(rows.get(1)))

check("registry (two layers): carried through the steps, in table order",
      registry(t2) == [("lotes_nombre", "target", "lotes", "nombre"), ("zonas_nombre", "assessment", "zonas", "nombre"),
                       ("franja_nombre", "assessment", "franja", "nombre")], str(registry(t2)))
fr2 = step("read fragments (two layers)", lambda: fragments(t2, ["lotes_nombre", "zonas_nombre", "franja_nombre"])) or []
check("two layers: A's fragments carry all three layers' attributes",
      {r[2:] for r in fr2 if r[0] == 1} == {('lotes0', 'zonas0', 'franja0'), ('lotes0', 'zonas1', 'franja0')}, str(fr2))
def no_temp_registry():
    c = sqlite3.connect(db)
    n = c.execute("SELECT COUNT(*) FROM overlay_columns WHERE table_name LIKE '%step%tmp'").fetchone()[0]
    c.close(); return n
check("registry: no rows left for the dropped step tables", no_temp_registry() == 0)

# An assessment layer "shape" with a field "area" would collide with shape_area.
shape = QgsVectorLayer("Polygon?crs=EPSG:4326&field=area:double", "shape", "memory")
f = QgsFeature(shape.fields()); f.setGeometry(QgsGeometry.fromWkt(box(31, 0, 33, 2))); f.setAttributes([99.0])
shape.dataProvider().addFeatures([f]); QgsProject.instance().addMapLayer(shape)
r3 = step("overlay with a colliding field name", lambda: ex.execute_spatial_assessment("tres", target, [shape], "d"))
t3 = r3['output_tables'][0] if r3 else None
fr3 = step("read fragments (collision)", lambda: fragments(t3, ["shape_area", "shape_area_2"])) or []
check("collision: attribute renamed shape_area_2, shape_area stays the fragment area",
      [r for r in fr3 if r[0] == 4] == [(4, 'intersect', 2.0, 99.0)], str(fr3))
g3 = step("grid (collision)", lambda: grid_rows(t3)) or {}
check("collision: coverage unaffected (E is 50 %)", near(g3.get(4, {}).get('coverage_pct'), 50.0), str(g3.get(4)))

print("\nRESULT:", "ALL PASS" if not FAILS else f"{len(FAILS)} FAIL: {FAILS}")
sys.stdout.flush(); sys.stderr.flush()
os._exit(1 if FAILS else 0)
