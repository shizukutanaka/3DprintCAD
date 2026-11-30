"""Tests for 3D support generation, auto-orientation, and mesh repair status."""

from __future__ import annotations

import io

import numpy as np
import pytest
import trimesh

from src.core.analysis.mesh_repair import repair_mesh
from src.core.analysis.support_generator import (
    SupportGenerator,
    SupportSettings,
    SupportType,
    auto_orient_mesh,
)
from src.web.app import create_app


def _make_t_overhang_mesh() -> trimesh.Trimesh:
    """Create a watertight T-shaped mesh with cantilevered arms above z=15."""
    # Single closed extruded T-profile in X-Z plane, extruded along Y in [0, 10]
    # Stem: x in [-5, 5], z in [0, 15]
    # Top bar: x in [-15, 15], z in [15, 20]
    from src.core.ai_text_to_3d import TextTo3DGenerator

    t_profile = np.array(
        [
            [-5.0, 0.0],
            [5.0, 0.0],
            [5.0, 15.0],
            [15.0, 15.0],
            [15.0, 20.0],
            [-15.0, 20.0],
            [-15.0, 15.0],
            [-5.0, 15.0],
        ],
        dtype=np.float64,
    )
    # Extrude in XY then rotate +90 deg around X so profile Y becomes Z (height)
    mesh = TextTo3DGenerator._extrude_2d_solid(t_profile, height=10.0)
    mesh.apply_transform(trimesh.transformations.rotation_matrix(np.pi / 2, [1, 0, 0]))
    min_z = float(mesh.bounds[0][2])
    mesh.apply_translation([0.0, 0.0, -min_z])
    assert mesh.is_watertight
    return mesh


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


def test_flat_cube_needs_no_supports_with_strict_overhang_check():
    cube = trimesh.creation.box(extents=[20.0, 20.0, 10.0])
    settings = SupportSettings(
        support_type=SupportType.ADAPTIVE,
        support_angle=45.0,
        exclude_bed_and_vertical=True,
    )
    result = SupportGenerator(settings).generate_supports(cube)
    assert result.success is True
    assert result.support_mesh is None
    assert result.overhang_area == 0.0
    assert result.support_volume == 0.0


def test_t_overhang_generates_watertight_supports_only_under_arms():
    t_mesh = _make_t_overhang_mesh()
    settings = SupportSettings(
        support_type=SupportType.TREE,
        support_angle=45.0,
        support_thickness=1.2,
        exclude_bed_and_vertical=True,
    )
    result = SupportGenerator(settings).generate_supports(t_mesh)
    assert result.success is True
    assert result.support_mesh is not None
    assert result.support_mesh.is_watertight is True
    assert result.support_volume > 0.0
    # Two 10x10 mm cantilevered undersides => 200 mm^2 overhang area
    assert abs(result.overhang_area - 200.0) < 1.0
    # Pillars start on build plate z=0 and stop below top arm underside (z=15)
    assert result.support_mesh.bounds[0][2] >= -1e-6
    assert result.support_mesh.bounds[1][2] <= 15.1


def test_auto_orient_flips_t_overhang_to_zero_overhangs():
    t_mesh = _make_t_overhang_mesh()
    res = auto_orient_mesh(t_mesh, support_angle=45.0)
    assert res.improved is True
    assert abs(res.before_overhang_area - 200.0) < 1.0
    assert res.after_overhang_area == 0.0
    assert res.overhang_reduction_pct == 100.0
    assert res.after_bed_contact_area > res.before_bed_contact_area
    assert abs(float(res.oriented_mesh.bounds[0][2])) < 1e-6


def test_auto_orient_keeps_flat_cube_original():
    cube = trimesh.creation.box(extents=[20.0, 20.0, 10.0])
    res = auto_orient_mesh(cube, support_angle=45.0)
    assert res.improved is False
    assert res.orientation_name == "Original"
    assert res.after_overhang_area == 0.0


def test_repair_mesh_without_validation_result_reports_success():
    cube = trimesh.creation.box(extents=[10.0, 10.0, 10.0])
    broken = trimesh.Trimesh(vertices=cube.vertices.copy(), faces=cube.faces[:-2].copy())
    assert not broken.is_watertight

    repaired, summary = repair_mesh(broken)
    assert repaired.is_watertight is True
    assert repaired.is_volume is True
    assert summary.repair_success is True
    assert len(summary.issues_fixed) >= 1
    assert len(summary.remaining_issues) == 0


def test_web_api_supports_and_auto_orient_end_to_end(web_client):
    t_mesh = _make_t_overhang_mesh()
    stl_bytes = t_mesh.export(file_type="stl")

    up_resp = web_client.post(
        "/api/upload",
        data={"file": (io.BytesIO(stl_bytes), "t_overhang.stl")},
        content_type="multipart/form-data",
    )
    assert up_resp.status_code == 200
    file_id = up_resp.get_json()["file_id"]

    # 1. Generate supports on original T-overhang
    sup_resp = web_client.post(
        f"/api/supports/{file_id}",
        json={"support_type": "tree", "support_angle": 45, "support_thickness": 1.2},
    )
    assert sup_resp.status_code == 200
    sup_data = sup_resp.get_json()
    assert sup_data["success"] is True
    assert sup_data["needs_supports"] is True
    assert sup_data["support_watertight"] is True
    assert sup_data["overhang_area_mm2"] >= 199.0
    assert sup_data["support_volume_mm3"] > 0.0
    assert sup_data["supports_stl_url"].startswith("/results/")
    assert sup_data["combined_stl_url"].startswith("/results/")

    # Download both STL artifacts and verify valid trimesh loading
    dl_sup = web_client.get(sup_data["supports_stl_url"])
    assert dl_sup.status_code == 200
    loaded_sup = trimesh.load(io.BytesIO(dl_sup.data), file_type="stl")
    assert loaded_sup.is_watertight is True

    dl_comb = web_client.get(sup_data["combined_stl_url"])
    assert dl_comb.status_code == 200
    loaded_comb = trimesh.load(io.BytesIO(dl_comb.data), file_type="stl")
    assert len(loaded_comb.faces) > len(t_mesh.faces)

    # 2. Auto-orient the T-overhang -> 100% overhang reduction
    orient_resp = web_client.post(
        f"/api/orient/{file_id}",
        json={"support_angle": 45},
    )
    assert orient_resp.status_code == 200
    orient_data = orient_resp.get_json()
    assert orient_data["success"] is True
    assert orient_data["improved"] is True
    assert orient_data["after_overhang_area_mm2"] == 0.0
    assert orient_data["overhang_reduction_pct"] == 100.0
    oriented_id = orient_data["oriented_file_id"]

    # 3. Supports on oriented mesh => no supports needed
    sup_after = web_client.post(f"/api/supports/{oriented_id}", json={"support_angle": 45})
    assert sup_after.status_code == 200
    assert sup_after.get_json()["needs_supports"] is False

    # 4. Slicing the oriented mesh works cleanly
    slice_resp = web_client.post(
        f"/api/slice/{oriented_id}",
        json={"layer_height": 0.4, "infill_density": 20},
    )
    assert slice_resp.status_code == 200
    assert slice_resp.get_json()["total_layers"] > 0


def test_slicer_page_exposes_auto_orient_and_supports_controls(web_client):
    resp = web_client.get("/slicer")
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert 'id="autoOrientBtn"' in html
    assert 'id="generateSupportsBtn"' in html
    assert 'id="support-type"' in html
    assert 'id="toggleSupportsBtn"' in html
