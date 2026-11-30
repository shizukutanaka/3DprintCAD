"""Regression tests for watertight 3D SDF CSG Booleans and 3D Mesh Deviation Diff."""

import io
import math
import numpy as np
import pytest
import trimesh

from src.core.analysis.mesh_boolean_and_diff import (
    csg_boolean_primitive,
    compute_mesh_deviation,
)


def _seated_cube(size: float = 20.0) -> trimesh.Trimesh:
    m = trimesh.creation.box(extents=[size, size, size])
    m.apply_translation([0.0, 0.0, -float(m.bounds[0][2])])
    return m


def test_csg_subtract_cylinder_watertight_and_analytical_volume():
    """Subtracting an 8 mm cylinder through a 20 mm cube must be watertight and match V = 8000 - pi*4^2*20."""
    cube = _seated_cube(20.0)
    out, summary = csg_boolean_primitive(
        cube,
        operation="subtract",
        primitive="cylinder",
        size_mm=(8.0, 8.0, 40.0),
        offset_mm=(0.0, 0.0, 0.0),
        resolution=44,
    )
    assert out.is_watertight, "SDF marching-tetrahedra output must be watertight"
    assert out.is_volume, "Output must enclose a valid positive volume"
    assert summary["is_watertight"] is True
    assert float(out.bounds[0][2]) == pytest.approx(0.0, abs=1e-3)

    expected_vol = 20.0**3 - math.pi * (4.0**2) * 20.0  # ~6994.69 mm^3
    assert abs(abs(float(out.volume)) - expected_vol) / expected_vol < 0.08
    assert summary["volume_delta_pct"] < -5.0


def test_csg_union_and_intersect_watertight():
    """Union increases volume and intersect reduces volume; both remain watertight."""
    cube = _seated_cube(20.0)

    union_mesh, union_info = csg_boolean_primitive(
        cube,
        operation="union",
        primitive="sphere",
        size_mm=(16.0, 16.0, 16.0),
        offset_mm=(8.0, 0.0, 0.0),
        resolution=36,
    )
    assert union_mesh.is_watertight
    assert union_info["volume_after_mm3"] > union_info["volume_before_mm3"] * 1.05

    inter_mesh, inter_info = csg_boolean_primitive(
        cube,
        operation="intersect",
        primitive="box",
        size_mm=(12.0, 12.0, 12.0),
        offset_mm=(0.0, 0.0, 0.0),
        resolution=36,
    )
    assert inter_mesh.is_watertight
    expected_box_vol = 12.0**3  # 1728 mm^3
    assert abs(inter_info["volume_after_mm3"] - expected_box_vol) / expected_box_vol < 0.12


def test_csg_rejects_invalid_inputs():
    cube = _seated_cube(20.0)
    with pytest.raises(ValueError):
        csg_boolean_primitive(cube, operation="xor", primitive="cylinder")
    with pytest.raises(ValueError):
        csg_boolean_primitive(cube, operation="subtract", primitive="torus")


def test_mesh_deviation_identical_and_shifted():
    """Identical meshes have 0 mm deviation (PASS); shifted mesh reports exact shift Hausdorff distance."""
    ref = trimesh.creation.icosphere(subdivisions=2, radius=10.0)

    same = compute_mesh_deviation(ref, ref.copy(), tolerance_mm=0.20)
    assert same["hausdorff_mm"] < 1e-3
    assert same["rms_deviation_mm"] < 1e-3
    assert same["within_tolerance_pct"] == 100.0
    assert same["verdict"] == "PASS"
    assert len(same["face_deviations_mm"]) == len(ref.faces)

    shifted = ref.copy()
    shifted.apply_translation([1.5, 0.0, 0.0])
    diff = compute_mesh_deviation(ref, shifted, tolerance_mm=0.20)
    assert abs(diff["hausdorff_mm"] - 1.5) < 0.15
    assert diff["verdict"] == "HIGH_DEVIATION"
    assert diff["rms_deviation_mm"] > 0.5


def test_web_api_boolean_and_compare_endpoints():
    """POST /api/mesh/boolean/<id> and POST /api/mesh/compare/<id> work end-to-end with real STLs."""
    from src.web.app import create_app

    app = create_app()
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False
    client = app.test_client()

    cube = _seated_cube(20.0)
    buf = io.BytesIO()
    cube.export(buf, file_type="stl")
    buf.seek(0)

    up = client.post(
        "/api/upload",
        data={"file": (buf, "cube20.stl")},
        content_type="multipart/form-data",
    )
    assert up.status_code == 200
    orig_id = up.get_json()["file_id"]

    # 1. CSG Boolean subtract cylinder
    breq = client.post(
        f"/api/mesh/boolean/{orig_id}",
        json={"operation": "subtract", "primitive": "cylinder", "diameter_mm": 8.0, "resolution": 34},
    )
    assert breq.status_code == 200, breq.get_data(as_text=True)
    bdata = breq.get_json()
    assert bdata["success"] is True
    assert bdata["boolean"]["is_watertight"] is True
    assert bdata["boolean"]["volume_delta_pct"] < -5.0
    new_id = bdata["file_id"]

    # Download exported STL and verify watertightness via trimesh
    dl = client.get(bdata["stl_url"])
    assert dl.status_code == 200
    reloaded = trimesh.load(io.BytesIO(dl.data), file_type="stl")
    assert reloaded.is_watertight
    assert reloaded.is_volume

    # 2. Compare boolean result against original cube
    creq = client.post(
        f"/api/mesh/compare/{new_id}",
        json={"reference_file_id": orig_id, "tolerance_mm": 0.25},
    )
    assert creq.status_code == 200, creq.get_data(as_text=True)
    cdata = creq.get_json()
    assert cdata["success"] is True
    dev = cdata["deviation"]
    assert dev["hausdorff_mm"] > 3.0  # Bore wall is ~6 mm inside the cube
    assert dev["volume_delta_pct"] < -5.0
    assert len(dev["face_deviations_mm"]) == len(reloaded.faces)
