"""Tests for 3D ray-cast wall-thickness analysis, QEM decimation, and /viewer endpoints."""

from __future__ import annotations

import io
import pytest
import trimesh

from src.core.analysis.wall_thickness_and_decimation import (
    analyze_wall_thickness,
    decimate_mesh_qem,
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


def test_wall_thickness_detects_thick_and_thin_geometry():
    thick_cube = trimesh.creation.box(extents=[20.0, 20.0, 20.0])
    res_thick = analyze_wall_thickness(thick_cube, min_wall_mm=0.8)
    assert res_thick.min_thickness_mm == pytest.approx(20.0, abs=0.2)
    assert res_thick.median_thickness_mm == pytest.approx(20.0, abs=0.2)
    assert res_thick.passes_min_wall is True
    assert res_thick.thin_wall_face_count == 0
    assert len(res_thick.face_bins) == len(thick_cube.faces)
    assert all(b == 7 for b in res_thick.face_bins)

    thin_plate = trimesh.creation.box(extents=[20.0, 20.0, 0.5])
    res_thin = analyze_wall_thickness(thin_plate, min_wall_mm=0.8)
    assert res_thin.min_thickness_mm == pytest.approx(0.5, abs=0.05)
    assert res_thin.passes_min_wall is False
    assert res_thin.thin_wall_face_count >= 4
    assert any(b in (0, 1) for b in res_thin.face_bins)


def test_qem_decimation_reduces_faces_and_preserves_watertightness():
    sphere = trimesh.creation.icosphere(subdivisions=3, radius=10.0)
    assert sphere.is_watertight
    assert len(sphere.faces) == 1280

    dec = decimate_mesh_qem(sphere, target_ratio=0.5)
    assert dec.original_faces == 1280
    assert dec.final_faces <= 650
    assert dec.reduction_pct >= 45.0
    assert dec.is_watertight is True
    assert dec.mesh.is_watertight is True
    assert dec.mesh.is_volume is True
    assert abs(dec.volume_change_pct) < 2.5
    assert dec.mean_deviation_mm < 0.25


def test_wall_thickness_and_decimate_api_endpoints_end_to_end(web_client):
    page = web_client.get("/viewer")
    assert page.status_code == 200
    html = page.data.decode("utf-8")
    for elem_id in (
        "wallThicknessMinInput",
        "applyWallThicknessBtn",
        "decimateRatioSelect",
        "applyDecimateBtn",
        "measureToggleBtn",
        "measureClearBtn",
    ):
        assert elem_id in html

    sphere = trimesh.creation.icosphere(subdivisions=3, radius=10.0)
    up = web_client.post(
        "/api/upload",
        data={"file": (io.BytesIO(sphere.export(file_type="stl")), "sphere20.stl")},
        content_type="multipart/form-data",
    )
    assert up.status_code == 200
    file_id = up.get_json()["file_id"]

    wt_resp = web_client.post(
        f"/api/mesh/wall-thickness/{file_id}",
        json={"min_wall_mm": 0.8},
    )
    assert wt_resp.status_code == 200
    wt_data = wt_resp.get_json()
    assert wt_data["success"] is True
    wt = wt_data["wall_thickness"]
    assert wt["passes_min_wall"] is True
    assert wt["median_thickness_mm"] == pytest.approx(20.0, abs=0.5)
    assert len(wt["face_bins"]) == 1280

    dec_resp = web_client.post(
        f"/api/mesh/decimate/{file_id}",
        json={"target_ratio": 0.5},
    )
    assert dec_resp.status_code == 200
    dec_data = dec_resp.get_json()
    assert dec_data["success"] is True
    dec = dec_data["decimation"]
    assert dec["original_faces"] == 1280
    assert dec["final_faces"] <= 650
    assert dec["is_watertight"] is True

    dl = web_client.get(dec_data["stl_url"])
    assert dl.status_code == 200
    reloaded = trimesh.load(io.BytesIO(dl.data), file_type="stl")
    assert reloaded.is_watertight is True
    assert len(reloaded.faces) == dec["final_faces"]
