"""Tests for 3D printability heatmap, mesh transforms, watertight hollowing, and translations."""

from __future__ import annotations

import io
import numpy as np
import pytest
import trimesh

from src.core.analysis.mesh_geometry_ops import (
    analyze_printability_heatmap,
    hollow_mesh,
    transform_mesh,
)
from src.web.app import create_app


@pytest.fixture
def web_client(tmp_path):
    app = create_app()
    app.config.update(
        {
            "TESTING": True,
            "WTF_CSRF_ENABLED": False,
            "UPLOAD_FOLDER": tmp_path / "uploads",
            "RESULTS_FOLDER": tmp_path / "results",
        }
    )
    (tmp_path / "uploads").mkdir(parents=True, exist_ok=True)
    (tmp_path / "results").mkdir(parents=True, exist_ok=True)
    return app.test_client()


def _make_t_overhang_mesh() -> trimesh.Trimesh:
    """Create a watertight T-shaped mesh with real elevated 90-deg overhangs."""
    stem = trimesh.creation.box(extents=[8.0, 8.0, 12.0])
    stem.apply_translation([0.0, 0.0, 6.0])
    top = trimesh.creation.box(extents=[24.0, 8.0, 4.0])
    top.apply_translation([0.0, 0.0, 14.0])
    return trimesh.util.concatenate([stem, top])


def test_printability_heatmap_detects_overhangs_and_wall_thickness():
    t_mesh = _make_t_overhang_mesh()
    hm = analyze_printability_heatmap(t_mesh, overhang_threshold_deg=45.0, min_wall_mm=1.2)
    assert hm.face_count == len(t_mesh.faces)
    assert hm.overhang_face_count > 0
    assert hm.overhang_area_mm2 > 0
    assert hm.max_overhang_angle_deg >= 85.0
    assert 0.0 <= hm.printability_score <= 100.0

    # Solid 10x10x10 cube has min wall thickness ~10 mm
    cube = trimesh.creation.box(extents=[10.0, 10.0, 10.0])
    cube.apply_translation([0.0, 0.0, 5.0])
    hm_cube = analyze_printability_heatmap(cube, overhang_threshold_deg=45.0, min_wall_mm=1.2)
    assert hm_cube.overhang_face_count == 0
    assert hm_cube.min_wall_thickness_mm is not None
    assert abs(hm_cube.min_wall_thickness_mm - 10.0) < 0.5
    assert hm_cube.printability_score >= 99.0


def test_transform_mesh_scale_mirror_and_bed_placement():
    cube = trimesh.creation.box(extents=[10.0, 20.0, 10.0])
    out = transform_mesh(
        cube,
        scale_xyz=(2.0, 2.0, 2.0),
        rotate_deg_xyz=(0.0, 0.0, 90.0),
        mirror_axis="x",
        center_on_bed=True,
    )
    assert out.is_watertight
    assert out.is_volume
    assert abs(float(out.bounds[0][2])) < 1e-5
    assert abs(float(out.volume) - 16000.0) < 1.0


def test_hollow_mesh_produces_watertight_shell_with_material_savings():
    cube = trimesh.creation.box(extents=[24.0, 24.0, 24.0])
    cube.apply_translation([0.0, 0.0, 12.0])

    hollowed, summary = hollow_mesh(cube, wall_thickness_mm=2.5, drain_hole_radius_mm=3.0)
    assert hollowed.is_watertight
    assert hollowed.is_volume
    assert summary.is_watertight is True
    assert summary.hollow_volume_mm3 < summary.original_volume_mm3
    assert summary.material_saved_pct > 20.0
    assert abs(float(hollowed.bounds[0][2])) < 1e-5


def test_api_heatmap_transform_hollow_and_translations(web_client):
    # Translations endpoint returns 200 (fixes browser console 404)
    t_resp = web_client.get("/api/translations/en")
    assert t_resp.status_code == 200
    assert t_resp.get_json()["language"] == "en"

    # Upload a 24x24x24 mm cube
    cube = trimesh.creation.box(extents=[24.0, 24.0, 24.0])
    cube.apply_translation([0.0, 0.0, 12.0])
    stl_bytes = cube.export(file_type="stl")

    up_resp = web_client.post(
        "/api/upload",
        data={"file": (io.BytesIO(stl_bytes), "cube24.stl")},
        content_type="multipart/form-data",
    )
    assert up_resp.status_code == 200
    file_id = up_resp.get_json()["file_id"]

    # Heatmap
    hm_resp = web_client.post(f"/api/heatmap/{file_id}", json={"overhang_angle": 45, "min_wall_mm": 1.2})
    assert hm_resp.status_code == 200
    hm = hm_resp.get_json()["heatmap"]
    assert hm["printability_score"] >= 99.0
    assert hm["min_wall_thickness_mm"] > 20.0

    # Transform (1.5x scale + mirror X)
    tr_resp = web_client.post(
        f"/api/transform/{file_id}",
        json={"scale": 1.5, "mirror_axis": "x"},
    )
    assert tr_resp.status_code == 200
    tr = tr_resp.get_json()
    assert tr["is_watertight"] is True
    assert abs(tr["dimensions_mm"][0] - 36.0) < 0.2
    assert web_client.get(tr["stl_url"]).status_code == 200

    # Hollow (2.5 mm wall + 3 mm drain hole)
    hl_resp = web_client.post(
        f"/api/hollow/{file_id}",
        json={"wall_thickness_mm": 2.5, "drain_hole_radius_mm": 3.0},
    )
    assert hl_resp.status_code == 200
    hl = hl_resp.get_json()
    assert hl["hollow"]["is_watertight"] is True
    assert hl["hollow"]["material_saved_pct"] > 20.0
    dl = web_client.get(hl["stl_url"])
    assert dl.status_code == 200
    loaded = trimesh.load(io.BytesIO(dl.data), file_type="stl")
    assert loaded.is_watertight
